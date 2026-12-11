"""Claude Desktop Remote: a phone-friendly web front-end for the Claude desktop App's Code sessions
(and CLI sessions) on this Windows PC.

Two listeners, both on 127.0.0.1 only:
- LOCAL port  (CLAUDE_REMOTE_PORT, default 8787): no login, for this PC itself or an ssh -L tunnel.
- PUBLIC port (CLAUDE_REMOTE_PUBLIC_PORT, default 8788, 0 = off): every request needs the web
  password. supervisor.py keeps `ssh -R` from a public relay (Caddy + HTTPS) to this port, so a
  request coming from the internet can never reach the no-login port, whatever headers it carries.

- GET  /                   single-page UI
- GET  /api/sessions       sidebar shaped like the desktop App (pinned / manual groups / sessions by
                           folder, child sessions nested) + flat list + CLI-only sessions
- GET  /api/history?id=&v= readable transcript tail; v = transcript version the page cached -> {same}
                           (each node carries status running|awaiting|unread|idle and ultracode;
                           folder / manual groups carry "new" for the per-group + button)
- GET  /api/watch?id=      SSE: follow a turn running in the App that this page did not start
- GET  /api/usage          plan limits left (5-hour / weekly / per-model), cached 5 min
- POST /api/send           {id?, cwd, text, cid?, model?, effort?, perm?, ultracode?, new_in?} -> App
                           (or `claude -p [--resume id]` for CLI sessions), streams SSE
- POST /api/stop           {id} -> stops the running turn (started here, or running in the App)

Two ways to continue a session:
- App mode (desktop-app sessions, when this desktop is rendered: RDP connected or detached to
  the console with scripts/rdp-detach.cmd): app_drive.ps1 types the turn into the App itself via UI
  Automation, then the reply is streamed by tailing the session transcript. The App sees it live.
- CLI mode: only for CLI-born sessions (`claude -p --resume`). New chats and desktop-app
  sessions never fall back to it: a CLI turn branches the transcript and the App never shows it,
  so when the App cannot be driven the request fails with 503 and nothing is sent.
Do not drive the same session from both ends at once.
"""
import base64
import glob
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("CLAUDE_REMOTE_PORT") or 8787)
PUBLIC_PORT = int(os.environ.get("CLAUDE_REMOTE_PUBLIC_PORT") or 8788)
D = os.path.dirname(os.path.abspath(__file__))
PROJECTS = os.environ.get("CLAUDE_REMOTE_PROJECTS") or os.path.join(os.path.expanduser("~"), ".claude", "projects")
CLAUDE = shutil.which("claude.cmd") or shutil.which("claude") or "claude"
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
LOG = os.path.join(D, "claude_remote.log")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SR_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)

_meta_cache = {}          # path -> (mtime, size, meta)
_running = {}             # session id (or "new:<n>") -> Popen
_lock = threading.Lock()
# weak network: the page retries a send with the same client id (cid); each cid is delivered once.
# cid -> {"state": "pending"|"sent", "sid": str, "t": float}; a FAIL drops the cid (nothing was sent)
_cids = {}
_cid_cv = threading.Condition(_lock)


def cid_claim(cid):
    """None if this request owns the cid now; else the final record of the earlier request
    (waits up to 90 s while that one is still pending)."""
    with _cid_cv:
        now = time.time()
        for k in [k for k, v in _cids.items() if now - v["t"] > 6 * 3600]:
            _cids.pop(k, None)
        rec = _cids.get(cid)
        if rec is None:
            _cids[cid] = {"state": "pending", "sid": "", "t": now}
            return None
        end = now + 90
        while rec.get("state") == "pending" and time.time() < end:
            _cid_cv.wait(1)
            rec = _cids.get(cid)
            if rec is None:          # the earlier attempt failed before sending: take over
                _cids[cid] = {"state": "pending", "sid": "", "t": time.time()}
                return None
        return dict(rec)


def cid_done(cid, sent, sid=""):
    if not cid:
        return
    with _cid_cv:
        if sent:
            _cids[cid] = {"state": "sent", "sid": sid, "t": time.time()}
        else:
            _cids.pop(cid, None)
        _cid_cv.notify_all()


def file_ver(path):
    try:
        st = os.stat(lp(path))
        return f"{st.st_size}-{st.st_mtime_ns}-2"   # last number: bump when history() renders differently (drops page caches)
    except OSError:
        return ""


def log(msg):
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > (1 << 20):
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} {msg}\n")
    except OSError:
        pass


def lp(p):  # long-path safe on Windows
    return "\\\\?\\" + os.path.abspath(p) if os.name == "nt" and not p.startswith("\\\\?\\") else p


def records(path, size=None):
    """All records; size = only the first that many bytes (a consistent snapshot)."""
    try:
        with open(lp(path), "rb") as f:
            pos = 0
            for line in f:
                pos += len(line)
                if size is not None and pos > size:
                    return
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def text_of(content):
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if c.get("type") == "text":
            out.append(c.get("text", ""))
    return "\n".join(out)


def clean_user(t):
    t = SR_RE.sub("", t)
    t = re.sub(r"^\s*<!-- reply \d+ -->\s*", "", t)
    t = re.sub(r"</?pasted_content[^>]*>", "", t)
    return t.strip()


def session_meta(path):
    try:
        st = os.stat(lp(path))
    except OSError:
        return None
    c = _meta_cache.get(path)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    m = {"id": os.path.basename(path)[:-6], "title": "", "cwd": "", "model": "", "entry": "",
         "first": "", "mtime": st.st_mtime, "turns": 0}
    for r in records(path):
        t = r.get("type")
        if t == "custom-title":
            m["title"] = r.get("customTitle") or m["title"]
            m["ctitle"] = m["title"]
        elif t in ("user", "assistant"):
            if r.get("isSidechain"):
                continue
            m["cwd"] = m["cwd"] or r.get("cwd", "")
            m["entry"] = m["entry"] or r.get("entrypoint", "")
            msg = r.get("message") or {}
            if t == "assistant":
                m["model"] = msg.get("model") or m["model"]
            elif not r.get("isMeta") and not r.get("isCompactSummary"):
                txt = clean_user(text_of(msg.get("content")))
                if txt:
                    m["turns"] += 1
                    m["first"] = m["first"] or txt[:80]
    if not m["title"]:
        m["title"] = m["first"] or m["id"][:8]
    _meta_cache[path] = (st.st_mtime, st.st_size, m)
    return m


def session_path(sid):
    if not UUID_RE.match(sid or ""):
        return None
    hits = glob.glob(os.path.join(PROJECTS, "*", sid + ".jsonl"))
    return hits[0] if hits else None


def list_sessions(limit=60):
    files = []
    for p in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")):
        try:
            files.append((os.stat(lp(p)).st_mtime, p))
        except OSError:
            pass
    files.sort(reverse=True)
    out = []
    for _, p in files[: limit * 2]:
        m = session_meta(p)
        if m and m["turns"]:
            out.append(dict(m, running=m["id"] in _running))
        if len(out) >= limit:
            break
    return out


# ---- desktop App sidebar (mirrors the App's own structure) -------------------------------------
# The App keeps one metadata file per session (title, archived, parent via spawnedFrom, CLI
# transcript id) under Claude-Data\claude_*\claude-code-sessions\<account>\<org>\local_*.json, and
# the sidebar layout (pinned order, manual groups + assignments, section order, the folder-grouped
# "sessions" section) in claude_desktop_config.json -> preferences.epitaxyPrefs. Read-only.
APP_DATA = os.environ.get("CLAUDE_REMOTE_APP_DATA") or \
    (glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Claude-Data", "claude_*")) or [""])[0]
_app_cache = {}     # path -> (mtime, parsed subset)


def _app_session(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    c = _app_cache.get(path)
    if c and c[0] == st.st_mtime:
        return c[1]
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
    except (OSError, ValueError):
        return None
    sp = j.get("spawnedFrom") or {}
    s = {"local": j.get("sessionId") or os.path.basename(path)[:-5],
         "ids": [x for x in (j.get("cliSessionId"), j.get("lastAssistantCliSessionId")) if x],
         "title": j.get("title") or "", "archived": bool(j.get("isArchived")),
         "parent": sp.get("sessionId") or "", "cwd": j.get("cwd") or "",
         "folder": ((j.get("folderPlace") or {}).get("cwd") or j.get("originCwd") or j.get("cwd") or ""),
         "model": j.get("model") or "", "effort": j.get("effort") or "",
         "perm": j.get("permissionMode") or "", "act": (j.get("lastActivityAt") or j.get("createdAt") or 0) / 1000,
         "ultracode": bool((j.get("sessionSettings") or {}).get("ultracode")),
         "interrupted": j.get("interruptedAwaitingPerson") is not None,
         "act_ms": j.get("lastActivityAt") or 0, "focus_ms": j.get("lastFocusedAt") or 0}
    _app_cache[path] = (st.st_mtime, s)
    return s


# ---- per-session status like the App sidebar dots (running / awaiting / unread / idle) ----------
_tail_cache = {}    # path -> (mtime, size, state)
TAIL_BYTES = 256 * 1024
ASK_TOOLS = ("AskUserQuestion", "ExitPlanMode")
BG_TOOLS = ("Workflow",)   # always background; others only with input.run_in_background
TASK_DONE_RE = re.compile(rb"<tool-use-id>(toolu_[A-Za-z0-9_]+)</tool-use-id>")


def is_prompt(r):
    """A real user prompt (not meta, not a sidechain, not only tool_result blocks)."""
    if r.get("type") != "user" or r.get("isMeta") or r.get("isSidechain") or r.get("isCompactSummary"):
        return False
    c = (r.get("message") or {}).get("content")
    if isinstance(c, str):
        return bool(c.strip())
    return any(isinstance(b, dict) and b.get("type") != "tool_result" for b in c or [])


def turn_mark(data):
    """Does this piece of transcript contain a turn's start (a prompt) or end?"""
    for ln in data.split(b"\n"):
        if b"stop_hook_summary" not in ln and b'"user"' not in ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and not r.get("isSidechain") and (
                r.get("subtype") == "stop_hook_summary" or is_prompt(r)):
            return True
    return False


def tail_state(path):
    """Cheap transcript-tail facts: {"open": prompt after the last turn end, "ask": unanswered
    AskUserQuestion/ExitPlanMode, "mtime"}. Only the last 256 KB of files touched in 24 h."""
    try:
        st = os.stat(lp(path))
    except OSError:
        return None
    c = _tail_cache.get(path)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    s = {"open": False, "ask": False, "bg": 0, "mtime": st.st_mtime}
    if time.time() - st.st_mtime < 86400:
        try:
            with open(lp(path), "rb") as f:
                n = TAIL_BYTES
                while True:
                    if st.st_size > n:
                        f.seek(st.st_size - n)
                        f.readline()  # drop the partial first line
                    else:
                        f.seek(0)
                    data = f.read()
                    # a long turn can push its own prompt out of the window: widen until the turn's
                    # start or end is inside, so it is not taken for idle
                    if n >= st.st_size or n >= 64 * TAIL_BYTES or turn_mark(data):
                        break
                    n *= 4
        except OSError:
            data = b""
        ask_id, bg = None, set()
        for ln in data.split(b"\n"):
            if b"task-notification" in ln:   # a background task finished (Workflow / bg Bash / Agent)
                for m in TASK_DONE_RE.finditer(ln):
                    bg.discard(m.group(1).decode())
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("isSidechain"):
                continue
            t = r.get("type")
            if t == "system" and r.get("subtype") == "stop_hook_summary":
                s["open"], ask_id = False, None
            elif t == "user":
                c = (r.get("message") or {}).get("content")
                for b in c if isinstance(c, list) else []:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") == ask_id:
                        ask_id = None
                if is_prompt(r):
                    txt = text_of(c).strip()
                    # an Esc interrupt ends the turn without a stop_hook_summary
                    s["open"] = not txt.startswith("[Request interrupted by user")
            elif t == "assistant":
                if r.get("isApiErrorMessage"):
                    s["open"] = False
                for b in (r.get("message") or {}).get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        ask_id = b.get("id") if b.get("name") in ASK_TOOLS else None
                        if b.get("name") in BG_TOOLS or (b.get("input") or {}).get("run_in_background"):
                            bg.add(b.get("id") or "")
        s["ask"] = ask_id is not None
        s["bg"] = len(bg)
    _tail_cache[path] = (st.st_mtime, st.st_size, s)
    return s


def session_status(sid, path=None, app=None, turn_only=False):
    """'running' | 'awaiting' | 'unread' | 'idle'. app = the _app_session dict (or None).
    Contract order: running (turn open) wins over awaiting. turn_only=True ignores background
    tasks whose turn already closed (the App has no Stop button for those -> /api/stop gate)."""
    if sid and sid in _running:
        return "running"
    path = path or (session_path(sid) if sid else None)
    ts = tail_state(path) if path else None
    fresh = bool(ts) and time.time() - ts["mtime"] < 20 * 60   # a 20-min-quiet file is stale
    if fresh and ts["open"]:
        return "running"
    if ts and ts["ask"] or (app and app.get("interrupted")):
        return "awaiting"
    # background tasks (Workflow, run_in_background) whose notification has not arrived yet --
    # the App shows them as Running although the turn itself has closed
    if not turn_only and fresh and ts["bg"]:
        return "running"
    if app and app.get("act_ms", 0) > app.get("focus_ms", 0) + 2000:
        return "unread"
    return "idle"


def app_tree():
    """Sections like the App sidebar: [{name, kind, collapsed, groups:[{name, items:[node]}]}]."""
    if not APP_DATA:
        return [], {}
    root = os.path.join(APP_DATA, "claude-code-sessions")
    files = glob.glob(os.path.join(root, "*", "*", "local_*.json"))
    if not files:
        return [], {}
    # the signed-in account/org = the directory holding the most recently written session file
    newest = max(files, key=lambda p: os.stat(p).st_mtime)
    scope_dir = os.path.dirname(newest)
    scope = "/".join(os.path.relpath(scope_dir, root).split(os.sep))
    nodes = {}
    for p in glob.glob(os.path.join(scope_dir, "local_*.json")):
        s = _app_session(p)
        if s and not s["archived"]:
            nodes[s["local"]] = dict(s, children=[])
    for n in nodes.values():
        if n["parent"] in nodes:
            nodes[n["parent"]]["children"].append(n)
    for n in nodes.values():
        n["children"].sort(key=lambda x: -x["act"])
    tops = {k: n for k, n in nodes.items() if n["parent"] not in nodes}
    try:
        with open(os.path.join(APP_DATA, "claude_desktop_config.json"), encoding="utf-8") as f:
            ep = json.load(f)["preferences"]["epitaxyPrefs"]
    except (OSError, ValueError, KeyError):
        ep = {}
    secs = ((ep.get("dframe-code-sections") or {}).get(scope) or {}).get("sections") or []
    gsc = (ep.get("dframe-group-scopes") or {}).get(scope) or {}
    assign = {k.split(":", 1)[-1]: v for k, v in (gsc.get("assignments") or {}).items()}
    pinned = [x.split(":", 1)[-1] for x in (ep.get("dframe-local-slice") or {}).get("pinnedOrder") or []]
    used, out = set(), []
    rec = lambda items: sorted(items, key=lambda x: -x["act"])
    for sec in sorted(secs, key=lambda s: s.get("order", 0)):
        if not sec.get("shown", True):
            continue
        kind, groups = sec.get("kind"), []
        if kind == "pinned":
            items = [tops[k] for k in pinned if k in tops]
            name = "置顶"
            groups = [{"name": "", "items": items}]
        elif kind == "manual":
            items = rec(n for k, n in tops.items() if assign.get(k) == sec.get("id") and k not in pinned)
            name = sec.get("name") or "分组"
            groups = [{"name": "", "items": items,
                       "new": {"kind": "group", "name": name, "path": items[0]["folder"] if items else ""}}]
        elif kind == "sessions":
            name = "会话"
            rest = [n for k, n in tops.items() if k not in pinned and k not in assign]
            byf = {}
            for n in rest:
                byf.setdefault(n["folder"] or "(无文件夹)", []).append(n)
            groups = [{"name": os.path.basename(f.rstrip("\\/")) or f, "path": f, "items": rec(v)}
                      for f, v in sorted(byf.items(), key=lambda kv: -max(x["act"] for x in kv[1]))]
            for g in groups:
                if g["path"] != "(无文件夹)":
                    g["new"] = {"kind": "folder", "name": g["name"], "path": g["path"]}
        else:
            continue
        for g in groups:
            used.update(n["local"] for n in g["items"])
        if any(g["items"] for g in groups):
            out.append({"id": sec.get("id"), "name": name, "kind": kind,
                        "collapsed": bool(sec.get("collapsed")), "groups": groups})
    by_cli = {}
    for n in nodes.values():
        for i in n["ids"]:
            by_cli.setdefault(i, n)
    return out, by_cli


def api_sessions():
    """App-shaped sidebar + a flat list (for lookups) + CLI-only sessions the App doesn't know."""
    idx = {os.path.basename(p)[:-6]: p for p in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl"))}
    secs, by_cli = app_tree()
    flat = []

    def node(n):
        sid = next((i for i in n["ids"] if i in idx), "")
        m = session_meta(idx[sid]) if sid else None
        d = {"id": sid, "local": n["local"], "title": n["title"] or (m or {}).get("title") or n["local"][6:14],
             "mtime": n["act"], "cwd": n["folder"] or (m or {}).get("cwd", ""),
             "model": n["model"] or (m or {}).get("model", ""), "effort": n["effort"], "perm": n["perm"],
             "ultracode": bool(n.get("ultracode")),
             "status": session_status(sid, idx.get(sid), n) if sid else
             ("unread" if n.get("act_ms", 0) > n.get("focus_ms", 0) + 2000 else "idle"),
             "app": True}
        # transcript version: the open page reloads when it differs (blank while running: it is followed live)
        d["tv"] = file_ver(idx[sid]) if sid and d["status"] != "running" else ""
        d["running"] = d["status"] == "running"
        d["children"] = [node(c) for c in n["children"]]
        if sid:
            flat.append({k: v for k, v in d.items() if k != "children"})
        return d

    out = []
    for sec in secs:
        out.append(dict(sec, groups=[dict(g, items=[node(n) for n in g["items"]]) for g in sec["groups"]]))
    cli = []
    for m in list_sessions(40):
        if m["id"] not in by_cli:
            st = session_status(m["id"], idx.get(m["id"]))
            cli.append(dict(m, app=False, children=[], ultracode=False, status=st, running=st == "running"))
    if cli:
        out.append({"id": "cli-only", "name": "仅 CLI 会话（App 里没有）", "kind": "cli", "collapsed": True,
                    "groups": [{"name": "", "items": cli}]})
        flat += [{k: v for k, v in c.items() if k != "children"} for c in cli]
    return {"sections": out, "sessions": flat, "cwds": recent_cwds()}


def status_for(sid, turn_only=False):
    """session_status() for one transcript id, with its App metadata when the App knows it."""
    if not UUID_RE.match(sid or ""):
        return "idle"
    try:
        app = app_tree()[1].get(sid)
    except Exception:
        app = None
    return session_status(sid, None, app, turn_only)


def app_title(sid):
    """The exact name the App sidebar shows for this transcript (what app_drive searches for)."""
    try:
        n = app_tree()[1].get(sid)
    except Exception:
        n = None
    return n["title"] if n and n["title"] else ""


def tool_brief(name, inp):
    inp = inp or {}
    for k in ("description", "command", "file_path", "pattern", "url", "prompt", "query"):
        if inp.get(k):
            v = str(inp[k]).replace("\n", " ")
            return f"{name}: {v[:160]}"
    return name


# ---- the App's task list (update_plan) and next-step box (wrap_up) ---------------------------
# Both are plain tool calls in the transcript; the App draws them as a pinned checklist and a recap
# box. Replay them into a state so the web page can draw the same thing.
PLAN_TOOL, WRAP_TOOL = "mcp__ccd_turn__update_plan", "mcp__ccd_turn__wrap_up"


class Plan:
    def __init__(self):
        self.items = []

    def apply(self, inp):
        inp = inp or {}
        it = self.items
        if isinstance(inp.get("items"), list):
            self.items = it = [{"content": str(x.get("content", "")), "status": x.get("status", "pending")}
                               for x in inp["items"] if isinstance(x, dict)]
        if inp.get("advance"):
            cur = next((i for i, x in enumerate(it) if x["status"] == "in_progress"), None)
            if cur is not None:
                it[cur]["status"] = "completed"
            nxt = next((x for x in it if x["status"] == "pending"), None)
            if nxt:
                nxt["status"] = "in_progress"
        for n in inp.get("done") or []:
            if isinstance(n, int) and 0 < n <= len(it):
                it[n - 1]["status"] = "completed"
        n = inp.get("start")
        if isinstance(n, int) and 0 < n <= len(it):
            for x in it:
                if x["status"] == "in_progress":
                    x["status"] = "pending"
            it[n - 1]["status"] = "in_progress"
        return [dict(x) for x in self.items]


def block_event(b, plan):
    """One assistant content block -> web event dict (type text/tool/plan/wrap) or None."""
    t = b.get("type")
    if t == "text" and b.get("text", "").strip():
        return {"type": "text", "text": b["text"]}
    if t != "tool_use":
        return None
    name, inp = b.get("name", ""), b.get("input") or {}
    if name == PLAN_TOOL:
        return {"type": "plan", "items": plan.apply(inp)}
    if name == WRAP_TOOL:
        for x in plan.items:      # wrap_up also checks off the list
            if x["status"] == "in_progress":
                x["status"] = "completed"
        return {"type": "wrap", "recap": inp.get("recap", ""), "ask": inp.get("ask", ""),
                "actions": [a.get("label") or a.get("action") for a in inp.get("actions") or [] if isinstance(a, dict)],
                "items": [dict(x) for x in plan.items]}
    return {"type": "tool", "text": tool_brief(name, inp)}


def plan_state(path):
    plan = Plan()
    if path:
        for r in records(path):
            if r.get("type") == "assistant" and not r.get("isSidechain"):
                for b in (r.get("message") or {}).get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in (PLAN_TOOL, WRAP_TOOL):
                        block_event(b, plan)
    return plan


_CMD_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_ARGS_RE = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.S)
_STDOUT_RE = re.compile(r"^\s*<local-command-std(?:out|err)>(.*?)</local-command-std(?:out|err)>\s*$", re.S)


def user_event(txt):
    """Real prompt -> ("user", text); App-inserted slash commands / their output / interrupts ->
    ("note", short line) so they render as a grey line like in the App, not as a user bubble."""
    if txt.startswith("[Request interrupted by user"):
        return "note", "已打断"
    if re.match(r"<(task-notification|side-sessions-event|ci-monitor-event)\b|\[SYSTEM NOTIFICATION", txt):
        return "turn", ""        # events the App handles silently: nothing shown, but a new turn starts
    m = re.match(r"<(cross-session-message|agent-message|project_claude_message)\b([^>]*)>(.*)", txt, re.S)
    if m:
        who = re.search(r'from-name="([^"]*)"', m.group(2))
        return "peer", (who.group(1) if who else "其他会话") + "\n" + re.sub(r"</%s>\s*$" % m.group(1), "", m.group(3)).strip()[:40000]
    m = _STDOUT_RE.match(txt)
    if m:
        return "note", m.group(1).strip()[:200]
    m = _CMD_RE.search(txt)
    if m and txt.lstrip().startswith("<command-"):
        a = _ARGS_RE.search(txt)
        return "note", (m.group(1) + " " + (a.group(1) if a else "")).strip()
    return "user", txt


UPLOAD_DIR = os.environ.get("CLAUDE_REMOTE_UPLOADS") or os.path.join(os.path.expanduser("~"), "ClaudeRemoteUploads")
UPLOAD_MAX = 200 * 1024 * 1024


def user_images(r):
    """Images pasted into the App sit in the transcript as base64 blocks -> [{u, i, t}] refs."""
    c = (r.get("message") or {}).get("content")
    out = []
    if isinstance(c, list):
        for i, b in enumerate(c):
            if isinstance(b, dict) and b.get("type") == "image" and (b.get("source") or {}).get("type") == "base64":
                out.append({"u": r.get("uuid", ""), "i": i, "t": b["source"].get("media_type", "image/png")})
    return out


def transcript_image(sid, uuid, i):
    p = session_path(sid)
    if not p or not uuid:
        return None, None
    for r in records(p):
        if r.get("uuid") == uuid:
            c = (r.get("message") or {}).get("content") or []
            try:
                src = c[i]["source"]
                return base64.b64decode(src["data"]), src.get("media_type", "image/png")
            except (IndexError, KeyError, TypeError, ValueError):
                return None, None
    return None, None


def compact_event(txt):
    """The App shows a compaction as one collapsed line; the summary text is only behind a click."""
    txt = SR_RE.sub("", txt or "").strip()
    return {"type": "compact", "role": "compact", "text": txt[:40000]}


# ---- local files named in a chat (viewer in the web page) -------------------------------------
# Only a path that occurs in that session's transcript is served (so the public page cannot read
# arbitrary files), never anything under the deny list, at most FILE_MAX bytes.
FILE_MAX = 200 * 1024 * 1024
_DENY = [os.path.normcase(os.path.join(os.path.expanduser("~"), x)) for x in (".secrets", ".ssh")] + \
        [os.path.normcase(os.path.join(D, x)) for x in ("web_auth.json", "web_sessions.json")]
_LINE_SUFFIX = re.compile(r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$")


def _variants(s):
    v = {s, s.replace("\\", "/"), s.replace("/", "\\")}
    return {x for y in v for x in (y, json.dumps(y)[1:-1])}


def resolve_file(sid, raw):
    """-> (abs path, None) or (None, error text)."""
    p = session_path(sid)
    if not p or not raw:
        return None, "unknown session"
    raw = raw.strip().strip("<>")
    path = raw if os.path.exists(os.path.expanduser(raw)) else _LINE_SUFFIX.sub("", raw)
    try:
        with open(lp(p), "rb") as f:
            blob = f.read().decode("utf-8", "replace")
    except OSError:
        return None, "unreadable transcript"
    in_up = os.path.normcase(os.path.abspath(os.path.expanduser(path))).startswith(os.path.normcase(UPLOAD_DIR) + os.sep)
    if not in_up and not any(v in blob for v in _variants(path)):
        return None, "这个路径没有出现在本会话里"
    cand = os.path.expanduser(path)
    if not os.path.isabs(cand):
        cwds = []
        for r in records(p):
            c = r.get("cwd")
            if c and c not in cwds:
                cwds.append(c)
        hits = [os.path.join(c, cand) for c in reversed(cwds) if os.path.isfile(os.path.join(c, cand))]
        if not hits:
            return None, "在会话的工作目录下找不到这个文件"
        cand = hits[0]
    cand = os.path.abspath(cand)
    nc = os.path.normcase(cand)
    if any(nc == d or nc.startswith(d + os.sep) for d in _DENY):
        return None, "这个位置不允许从网页读取"
    if os.path.isdir(cand):
        return None, "这是一个文件夹"
    if not os.path.isfile(cand):
        return None, "文件不存在"
    return cand, None


TEXT_EXT = {".md", ".txt", ".log", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".json", ".jsonl", ".yml",
            ".yaml", ".toml", ".ini", ".cfg", ".conf", ".sh", ".ps1", ".bat", ".cmd", ".css", ".csv", ".tsv",
            ".xml", ".c", ".h", ".cpp", ".hpp", ".cu", ".java", ".go", ".rs", ".rb", ".lua", ".sql", ".tex",
            ".bib", ".r", ".m", ".swift", ".kt", ".vue", ".svelte", ".ipynb", ".diff", ".patch", ".plist"}


def file_ctype(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in TEXT_EXT or not ext:
        return "text/plain; charset=utf-8"
    t = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return t + ("; charset=utf-8" if t.startswith("text/") else "")


class Queue:
    """Messages typed while a turn runs: enqueued by the App, shown until they reach Claude (as a
    queued_command attachment, or as an ordinary prompt when the turn ends)."""
    def __init__(self):
        self.q = []

    def feed(self, r):
        """Text newly queued by a person, else ''."""
        if r.get("type") != "queue-operation":
            return ""
        op, c = r.get("operation"), r.get("content")
        txt = clean_user(c) if isinstance(c, str) else ""
        if txt.startswith("<"):      # task notifications, cross-session messages
            txt = ""
        if op == "enqueue":
            self.q.append(txt)
            return txt
        if op == "dequeue" and self.q:
            self.q.pop(0)
        elif op == "remove":
            self.drop(txt)
        elif op == "popAll":
            self.q = []
        return ""

    def drop(self, txt):
        if txt in self.q:
            self.q.remove(txt)

    def texts(self):
        return [x for x in self.q if x]


def queued_command(r):
    """Text of a person's message that reached Claude in the middle of a turn, else ''."""
    a = r.get("attachment") if r.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("commandMode") not in (None, "prompt"):
        return ""
    o = a.get("origin")
    if isinstance(o, dict) and o.get("kind") not in (None, "human"):
        return ""
    txt = clean_user(text_of(a.get("prompt")))
    return "" if txt.startswith("<") and not isinstance(o, dict) else txt


def history(sid, limit=300, size=None, running=False):
    p = session_path(sid)
    if not p:
        return []
    items, plan, que = [], Plan(), Queue()
    for r in records(p, size):
        t = r.get("type")
        if not r.get("isSidechain"):
            que.feed(r)
            txt = queued_command(r)
            if txt:
                que.drop(txt)
                items.append({"role": "user", "text": txt})
        if t not in ("user", "assistant") or r.get("isSidechain"):
            continue
        msg = r.get("message") or {}
        c = msg.get("content")
        if t == "user":
            if r.get("isMeta"):
                continue
            if r.get("isCompactSummary"):
                items.append(compact_event(text_of(c)))
                continue
            txt = clean_user(text_of(c))
            imgs = user_images(r)
            if txt or imgs:
                que.drop(txt)
                role, t2 = user_event(txt)
                if role:
                    items.append({"role": role, "text": t2, **({"imgs": imgs} if imgs else {})})
        else:
            for b in c if isinstance(c, list) else [{"type": "text", "text": c or ""}]:
                e = block_event(b, plan) if isinstance(b, dict) else None
                if e:
                    e["role"] = "err" if r.get("isApiErrorMessage") and e["type"] == "text" else \
                        "assistant" if e["type"] == "text" else e["type"]
                    items.append(e)
    if running:     # an idle session's leftover queue belongs to a turn that was killed
        items += [{"role": "queued", "text": x} for x in que.texts()]
    return items[-limit:]


def recent_cwds():
    seen = []
    for s in list_sessions(80):
        if s["cwd"] and s["cwd"] not in seen:
            seen.append(s["cwd"])
    return seen[:15]


APP_DRIVE = os.path.join(D, "app_drive.ps1")


# web values (the App's own stored ids) -> labels in the App's composer menus
MODEL_LABEL = {"claude-opus-5-5": "Opus 5.5", "claude-fable-5-2": "Fable 5.2",
               "claude-sonnet-5-5": "Sonnet 5.5", "claude-haiku-5-5": "Haiku 5.5"}
EFFORT_LABEL = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra", "max": "Max"}
PERM_LABEL = {"auto": "Auto", "default": "Manual", "acceptEdits": "Accept edits", "plan": "Plan",
              "bypassPermissions": "Bypass permissions"}


_drive_lock = threading.Lock()


def app_drive(action, title="", text="", cwd="", cfg=None):
    """Run app_drive.ps1; returns its one-line verdict ('OK ...' / 'FAIL ...').
    cfg = {"model"/"effort"/"perm": App id, "ultracode": bool} -- only the ones that should change;
    plus "confirm_bypass" and, for action new, "new_in" {"kind": folder|group, "name"}."""
    b64 = lambda s: base64.b64encode(s.encode("utf-8")).decode()
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", APP_DRIVE,
            "-Action", action, "-TitleB64", b64(title), "-TextB64", b64(text), "-CwdB64", b64(cwd)]
    for k, flag, lab in (("model", "-Model", MODEL_LABEL), ("effort", "-Effort", EFFORT_LABEL),
                         ("perm", "-Perm", PERM_LABEL)):
        v = (cfg or {}).get(k)
        if v in lab:
            argv += [flag, lab[v]]
    if (cfg or {}).get("confirm_bypass"):
        argv += ["-ConfirmBypass"]
    if isinstance((cfg or {}).get("ultracode"), bool):
        argv += ["-Ultracode", "on" if cfg["ultracode"] else "off"]
    ni = (cfg or {}).get("new_in")
    if action == "new" and isinstance(ni, dict) and ni.get("kind") in ("folder", "group") and ni.get("name"):
        argv += ["-NewInKind", ni["kind"], "-NewInNameB64", b64(str(ni["name"]))]
    try:
        with _drive_lock:      # one at a time: two drivers would type into each other's chat
            r = subprocess.run(argv, capture_output=True, timeout=60, creationflags=NOWIN)
        out = r.stdout.decode("utf-8", "replace").strip().splitlines()
        return out[-1] if out else f"FAIL no-output rc={r.returncode}"
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"FAIL {e}"


class AppTurn:
    """Placeholder in _running for a turn the App itself is executing."""
    def __init__(self, title, sid=""):
        self.title, self.sid, self.stopped = title, sid, False


def kill_tree(proc):
    """Stop a turn started here; returns a one-line verdict."""
    if isinstance(proc, AppTurn):
        if not proc.title and proc.sid:     # new chat: the App names it only after the first turn
            proc.title = app_title(proc.sid)
        if not proc.title:
            return "FAIL no-app-title"
        v = app_drive("stop", proc.title)
        if v.startswith("OK"):
            proc.stopped = True   # only now may app_turn end the stream on a quiet transcript
        return v
    if proc.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], creationflags=NOWIN,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "OK killed"
    return "OK already exited"


# ---- plan usage (the numbers of the App's Settings > Usage) ----------------------------------
# Read with the Claude Code CLI login of this PC (~/.claude/.credentials.json, the token is never
# logged or sent anywhere else). The CLI refreshes its own login (`claude auth status`); this
# server never does. CLAUDE_REMOTE_USAGE_PROXY: proxy for api.anthropic.com ("" = the system /
# HTTPS_PROXY settings, "off" = no usage indicator).
CRED_FILE = os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_PROXY = os.environ.get("CLAUDE_REMOTE_USAGE_PROXY", "").strip()
USAGE_TTL, USAGE_ERR_TTL = 300, 60
_usage = {"at": 0, "ok_at": 0, "data": None, "error": None}
_usage_lock = threading.Lock()


def _cli_token():
    try:
        with open(CRED_FILE, encoding="utf-8") as f:
            o = json.load(f).get("claudeAiOauth") or {}
        return o.get("accessToken"), (o.get("expiresAt") or 0) / 1000
    except (OSError, ValueError, AttributeError):
        return None, 0


def _usage_rows(raw):
    rows = []
    for l in raw.get("limits") or []:
        sc = l.get("scope") or {}
        sub = [(sc.get(k) or {}).get("display_name") for k in ("model", "surface") if isinstance(sc.get(k), dict)]
        sub = " · ".join(x for x in sub if x)
        kind, grp = l.get("kind") or "", l.get("group") or ""
        base = "5 小时" if "five" in kind or grp in ("session", "five_hour") else "本周" if grp == "weekly" or "week" in kind else kind
        pct = l.get("percent_precise", l.get("percent"))
        if pct is None:
            continue
        rows.append({"label": base + (" · " + sub if sub else ""), "pct": round(float(pct), 1),
                     "sev": l.get("severity") or "normal", "resets": l.get("resets_at"), "active": bool(l.get("is_active", True))})
    if not rows:   # older shape
        for k, lab in (("five_hour", "5 小时"), ("seven_day", "本周"), ("seven_day_opus", "本周 · Opus"), ("seven_day_sonnet", "本周 · Sonnet")):
            w = raw.get(k)
            if isinstance(w, dict) and w.get("utilization") is not None:
                p = float(w.get("utilization_precise", w["utilization"]))
                rows.append({"label": lab, "pct": round(p, 1), "sev": "critical" if p >= 90 else "warning" if p >= 75 else "normal",
                             "resets": w.get("resets_at"), "active": True})
    return rows


def _fetch_usage():
    import urllib.error
    import urllib.request
    tok, exp = _cli_token()
    if tok and exp < time.time() + 120:   # expired / about to: let the CLI refresh its own login
        try:
            subprocess.run([CLAUDE, "auth", "status"], capture_output=True, timeout=90, stdin=subprocess.DEVNULL, creationflags=NOWIN)
        except (OSError, subprocess.SubprocessError):
            pass
        tok, exp = _cli_token()
    if not tok:
        raise RuntimeError("本机没有 Claude Code 登录")
    if exp < time.time():
        raise RuntimeError("Claude Code 登录已过期")
    handlers = [urllib.request.ProxyHandler({"https": USAGE_PROXY, "http": USAGE_PROXY})] if USAGE_PROXY else []
    req = urllib.request.Request(USAGE_URL, headers={"Authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20",
                                                     "User-Agent": "claude-desktop-remote"})
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=20) as r:
            raw = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("额度接口返回 %d" % e.code)
    except (OSError, ValueError):
        raise RuntimeError("连不上额度接口")
    ex = raw.get("extra_usage") or {}
    return {"rows": _usage_rows(raw), "extra": bool(ex.get("is_enabled")), "meter": raw.get("meter") or {}}


def api_usage():
    if USAGE_PROXY.lower() == "off":
        return {"off": True}
    with _usage_lock:   # one fetch at a time; everyone else gets the cached copy
        now = time.time()
        if now - _usage["at"] >= (USAGE_TTL if not _usage["error"] else USAGE_ERR_TTL):
            _usage["at"] = now
            try:
                _usage["data"], _usage["ok_at"], _usage["error"] = _fetch_usage(), now, None
            except Exception as e:   # keep the last good numbers, mark them stale
                _usage["error"] = str(e)
                log("usage: %s" % e)
        out = dict(_usage["data"] or {"rows": []})
        out.update({"at": int(_usage["ok_at"]), "error": _usage["error"]})
        return out


# ---- login for the public entry -------------------------------------------------------------
# Everything arriving on PUBLIC_PORT needs a login. On the local port a request marked
# X-Claude-Relay: 1 (older relays pointed at it) needs one too; unmarked local requests do not.
# Password: scrypt hash in web_auth.json (set with --set-password, read from stdin). Sessions:
# sha256(token) -> expiry in web_sessions.json; "remember me" = 180-day cookie on that device.
AUTH_FILE = os.path.join(D, "web_auth.json")
SESS_FILE = os.path.join(D, "web_sessions.json")
REMEMBER_S, SESSION_S = 180 * 86400, 12 * 3600
_auth_lock = threading.Lock()
_fails = {}   # client ip -> [attempt times]; "*" = all clients
FAIL_WINDOW, FAIL_PER_IP, FAIL_ALL = 600, 8, 30


def _scrypt(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def set_password(pw):
    salt = os.urandom(16)
    with open(AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump({"salt": salt.hex(), "hash": _scrypt(pw, salt).hex()}, f)
    with open(SESS_FILE, "w", encoding="utf-8") as f:   # new password: every device logs in again
        json.dump({}, f)


def check_password(pw):
    try:
        a = json.load(open(AUTH_FILE, encoding="utf-8"))
        return hmac.compare_digest(_scrypt(pw, bytes.fromhex(a["salt"])).hex(), a["hash"])
    except (OSError, ValueError, KeyError):
        return False


def _sessions():
    try:
        return json.load(open(SESS_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def session_new(remember):
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _auth_lock:
        s = {k: v for k, v in _sessions().items() if v > now}
        s[hashlib.sha256(tok.encode()).hexdigest()] = now + (REMEMBER_S if remember else SESSION_S)
        with open(SESS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f)
    return tok


def session_ok(tok):
    return bool(tok) and _sessions().get(hashlib.sha256(tok.encode()).hexdigest(), 0) > time.time()


def session_drop(tok):
    with _auth_lock:
        s = _sessions()
        s.pop(hashlib.sha256(tok.encode()).hexdigest(), None)
        with open(SESS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f)


LOGIN_HTML = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Claude Remote · 登录</title><link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 32 32%27%3E%3Crect width=%2732%27 height=%2732%27 rx=%277%27 fill=%27%23c96442%27/%3E%3Cpath d=%27M9 20l5-4-5-4M16 21h7%27 stroke=%27white%27 stroke-width=%272.6%27 fill=%27none%27 stroke-linecap=%27round%27 stroke-linejoin=%27round%27/%3E%3C/svg%3E">
<style>:root{color-scheme:light dark}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font:16px -apple-system,system-ui,sans-serif;background:Canvas;color:CanvasText}
form{width:min(320px,calc(100vw - 32px));display:flex;flex-direction:column;gap:12px}
h1{font-size:20px;margin:0 0 4px}input[type=password]{font-size:16px;padding:10px;border:1px solid #8888;border-radius:8px}
button{font-size:16px;padding:10px;border:0;border-radius:8px;background:#c96442;color:#fff}
label{font-size:14px;display:flex;gap:6px;align-items:center}#e{color:#d33;font-size:14px;min-height:1em}</style></head>
<body><form id="f"><h1>Claude Remote</h1>
<input type="text" name="username" value="owner" autocomplete="username" hidden>
<input id="p" type="password" placeholder="密码" autocomplete="current-password" autofocus required>
<label><input id="r" type="checkbox" checked>记住我（本设备 180 天内自动登录）</label>
<button>登录</button><div id="e"></div></form>
<script>document.getElementById('f').onsubmit=async e=>{e.preventDefault();const m=document.getElementById('e');m.textContent='';
try{const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({password:document.getElementById('p').value,remember:document.getElementById('r').checked})});
if(r.ok){location.replace('/'+(sessionStorage.getItem('cr-next')||''));return}
m.textContent=r.status===429?'尝试太多次，请 10 分钟后再试':'密码不对'}catch(x){m.textContent='网络不通，请重试'}};
if(location.hash)sessionStorage.setItem('cr-next',location.hash)</script></body></html>"""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "cr_auth":
                return v
        return ""

    def _gate(self, path):
        """True if the request may go on; otherwise the reply is already sent."""
        if not getattr(self.server, "public", False) and self.headers.get("X-Claude-Relay") != "1":
            return True
        if path == "/login":
            if self.command == "GET":
                self._bytes(LOGIN_HTML.encode(), "text/html; charset=utf-8")
            else:
                self._login()
            return False
        if path == "/logout":
            session_drop(self._cookie())
            self.send_response(303)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", "cr_auth=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        if session_ok(self._cookie()):
            return True
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json({"error": "login required", "login": True}, 401)
        return False

    def _login(self):
        # the relay's Caddy replaces X-Forwarded-For with the real peer address
        ip = (self.headers.get("X-Forwarded-For") or "?").split(",")[0].strip()[:64]
        ua = re.sub(r"[^\x20-\x7e]", "?", self.headers.get("User-Agent") or "")[:120]
        now = time.time()
        with _auth_lock:
            for k in (ip, "*"):
                _fails[k] = [t for t in _fails.get(k, []) if now - t < FAIL_WINDOW]
            if len(_fails[ip]) >= FAIL_PER_IP or len(_fails["*"]) >= FAIL_ALL:
                log(f"login THROTTLED from {ip}")
                return self._json({"error": "too many attempts"}, 429)
            for k in (ip, "*"):        # counted before the check: parallel guesses cannot slip past
                _fails[k].append(now)
        try:
            body = self._body()
        except ValueError:
            body = {}
        if not check_password(str(body.get("password") or "")):
            log(f"login FAIL from {ip} ua={ua}")
            return self._json({"error": "wrong password"}, 403)
        with _auth_lock:
            for k in (ip, "*"):
                if now in _fails.get(k, []):
                    _fails[k].remove(now)
        remember = bool(body.get("remember"))
        tok = session_new(remember)
        log(f"login OK from {ip} remember={remember} ua={ua}")
        b = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"cr_auth={tok}; Path=/; HttpOnly; Secure; SameSite=Lax"
                         + (f"; Max-Age={REMEMBER_S}" if remember else ""))
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _bytes(self, b, ctype, code=200):
        # weak network: gzip anything sizable (history / sidebar JSON shrink ~5-8x)
        gz = len(b) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            b = gzip.compress(b, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _json(self, obj, code=200):
        self._bytes(json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", code)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        if not self._gate(u.path):
            return
        q = parse_qs(u.query)
        if u.path == "/api/img":
            try:
                data, ct = transcript_image((q.get("id") or [""])[0], (q.get("u") or [""])[0], int((q.get("i") or ["0"])[0]))
            except ValueError:
                data = None
            if not data:
                return self._json({"error": "no such image"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=31536000, immutable")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/api/file":
            return self.send_file((q.get("id") or [""])[0], (q.get("path") or [""])[0], bool(q.get("dl")))
        if u.path == "/":
            with open(os.path.join(D, "claude_remote.html"), "rb") as f:
                b = f.read()
            self._bytes(b, "text/html; charset=utf-8")
        elif u.path == "/api/sessions":
            # ?v=<hash of the last copy the page has>: unchanged -> tiny reply (8 s poll on a weak link)
            data = api_sessions()
            v = hashlib.md5(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
            if (q.get("v") or [""])[0] == v:
                return self._json({"same": True, "v": v})
            data["v"] = v
            self._json(data)
        elif u.path == "/api/history":
            # ?v=<size-mtime of the transcript the page cached>: unchanged -> no items sent
            sid = (q.get("id") or [""])[0]
            st = status_for(sid)
            p = session_path(sid)
            v = file_ver(p) if p else ""
            if v and (q.get("v") or [""])[0] == v:
                return self._json({"same": True, "v": v, "running": st == "running", "status": st})
            self._json({"items": history(sid, size=int(v.split("-")[0]) if v else None, running=st == "running"), "v": v, "running": st == "running", "status": st})
        elif u.path == "/api/usage":
            self._json(api_usage())
        elif u.path == "/api/watch":
            frm = (q.get("from") or [""])[0]
            self.watch((q.get("id") or [""])[0], int(frm) if frm.isdigit() else None)
        else:
            self._json({"error": "not found"}, 404)

    def send_file(self, sid, raw, dl):
        path, err = resolve_file(sid, raw)
        if err:
            return self._json({"error": err}, 404 if ("不存在" in err or "找不到" in err) else 403)
        st = os.stat(lp(path))
        if st.st_size > FILE_MAX:
            return self._json({"error": f"文件太大（{st.st_size >> 20} MB）"}, 413)
        etag = f'"{st.st_size:x}-{int(st.st_mtime * 1000):x}"'
        ctype = file_ctype(path)
        disp = "attachment" if dl else "inline"
        common = [("ETag", etag), ("Cache-Control", "no-cache"),
                  ("X-File-Path", quote(path)), ("X-File-Size", str(st.st_size)),
                  ("X-File-Mtime", str(int(st.st_mtime))), ("Accept-Ranges", "bytes"),
                  ("X-Content-Type-Options", "nosniff"),
                  # an HTML/SVG file opened from here runs in an opaque origin: no cookies, no app access
                  ("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-forms"),
                  ("Content-Disposition", f"{disp}; filename*=UTF-8''{quote(os.path.basename(path))}")]
        if not dl and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            for k, v in common:
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size, start, end = st.st_size, 0, st.st_size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if m and size:
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2) or 0))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        ranged = bool(m and size)
        n = end - start + 1 if size else 0
        gz = (not ranged and n <= 8 * 1024 * 1024 and ctype.startswith(("text/", "application/json", "image/svg"))
              and "gzip" in (self.headers.get("Accept-Encoding") or ""))
        with open(lp(path), "rb") as f:
            if gz:
                body = gzip.compress(f.read(), 5)
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_response(206 if ranged else 200)
                if ranged:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(n))
            self.send_header("Content-Type", ctype)
            for k, v in common:
                self.send_header(k, v)
            self.end_headers()
            try:
                if gz:
                    self.wfile.write(body)
                else:
                    f.seek(start)
                    left = n
                    while left > 0:
                        b = f.read(min(1 << 20, left))
                        if not b:
                            break
                        self.wfile.write(b)
                        left -= len(b)
            except OSError:
                pass

    def watch(self, sid, frm=None):
        """SSE: follow a session's transcript from its current end (a turn running in the App
        that this page did not start). Read-only; never touches _running."""
        path = session_path(sid)
        if not path:
            return self._json({"error": "unknown session"}, 404)
        plan = plan_state(path)
        try:
            off = os.path.getsize(lp(path))
            if frm is not None and frm <= off:     # continue exactly where the loaded history ended
                off = frm
                with open(lp(path), "rb") as f:    # a record half-written at that moment: take it whole
                    while off > 0:
                        step = min(off, 65536)
                        f.seek(off - step)
                        i = f.read(step).rfind(b"\n")
                        off = off - step + i + 1
                        if i >= 0:
                            break
            que = Queue()
            for r in records(path, off):
                if not r.get("isSidechain"):
                    que.feed(r)
                    que.drop(queued_command(r))
                    if is_prompt(r):
                        que.drop(clean_user(text_of((r.get("message") or {}).get("content"))))
        except OSError:
            return self._json({"error": "unreadable transcript"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        t0 = last_out = last_chk = time.time()
        idle_since = None
        buf = b""
        try:
            st = status_for(sid)
            self.sse({"type": "status", "status": st})
            while True:
                with open(lp(path), "rb") as f:
                    f.seek(off)
                    chunk = f.read()
                off += len(chunk)
                buf += chunk
                *lines, buf = buf.split(b"\n")
                now, done = time.time(), False
                for ln in lines:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(r, dict) or r.get("isSidechain"):
                        continue
                    t, out = r.get("type"), []
                    txt = que.feed(r)
                    if txt:
                        out.append({"type": "queued", "text": txt})
                        done = False
                    txt = queued_command(r)
                    if txt:
                        que.drop(txt)
                        out.append({"type": "user", "text": txt})
                    if t == "user" and r.get("isCompactSummary"):
                        out.append(compact_event(text_of((r.get("message") or {}).get("content"))))
                    elif t == "user" and is_prompt(r):
                        txt = clean_user(text_of((r.get("message") or {}).get("content")))
                        if txt:
                            que.drop(txt)
                            done = False     # a queued message starts the next turn
                            role, t2 = user_event(txt)
                            if role:
                                out.append({"type": role, "text": t2, **({"imgs": user_images(r)} if user_images(r) else {})})
                            if txt.startswith("[Request interrupted by user"):
                                done = True      # Esc / Stop ends the turn; no stop_hook_summary follows
                    elif t == "assistant":
                        for b in (r.get("message") or {}).get("content") or []:
                            e = block_event(b, plan) if isinstance(b, dict) else None
                            if e:
                                out.append(dict(e, type="err") if r.get("isApiErrorMessage") and e["type"] == "text" else e)
                        if r.get("isApiErrorMessage"):     # gave up after its retries: no stop_hook_summary follows
                            done = not que.texts()
                    elif t == "system" and r.get("subtype") == "stop_hook_summary":
                        done = not que.texts()
                    for o in out:
                        self.sse(o)
                        last_out = now
                if done:
                    self.sse({"type": "done", "ms": int((now - t0) * 1000)})
                    return
                if now - last_chk >= 3:
                    last_chk = now
                    st = status_for(sid)
                    idle_since = None if st == "running" else (idle_since or now)
                    if (idle_since and now - idle_since >= 30) or now - t0 > 4 * 3600:
                        self.sse({"type": "done", "ms": int((now - t0) * 1000), "status": st})
                        return
                if now - last_out >= 15:
                    self.sse({"type": "ping"})   # a data event: the page uses it to spot a dead link
                    last_out = now
                time.sleep(0.7)
        except OSError:
            return  # client went away

    def do_POST(self):
        u = urlparse(self.path)
        if not self._gate(u.path):
            return
        if u.path == "/api/upload":
            return self.upload(parse_qs(u.query))
        try:
            body = self._body()
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        if u.path == "/api/stop":
            sid = body.get("id", "") or ""
            p = _running.get(sid)
            if p:
                v = kill_tree(p) or "OK"
                log(f"stop sid={sid} -> {v}")
                return self._json({"stopped": v.startswith("OK"), "ok": v.startswith("OK"), "verdict": v})
            if sid and status_for(sid, turn_only=True) == "running":
                title = app_title(sid)
                if not title:
                    return self._json({"stopped": False, "ok": False, "verdict": "FAIL no-app-title"})
                v = app_drive("stop", title)
                log(f"app stop sid={sid} -> {v}")
                return self._json({"stopped": v.startswith("OK"), "ok": v.startswith("OK"), "verdict": v})
            return self._json({"stopped": False, "ok": False, "verdict": "not running"})
        if u.path == "/api/send":
            return self.send_turn(body)
        self._json({"error": "not found"}, 404)

    def upload(self, q):
        """Raw request body -> ~/ClaudeRemoteUploads/<date>/<time>-<name>. The page then names the
        saved path in the message, so Claude reads it with its own tools (images included)."""
        try:
            n = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            n = -1
        if n < 0:
            return self._json({"error": "Content-Length required"}, 411)
        if n > UPLOAD_MAX:
            self.close_connection = True
            return self._json({"error": f"文件太大（上限 {UPLOAD_MAX >> 20} MB）"}, 413)
        name = os.path.basename((q.get("name") or ["file"])[0].replace("\\", "/")).strip() or "file"
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:120].lstrip(".") or "file"
        day = time.strftime("%Y-%m-%d")
        d = os.path.join(UPLOAD_DIR, day)
        os.makedirs(d, exist_ok=True)
        tok = re.sub(r"[^0-9A-Za-z]", "", (q.get("cid") or [""])[0])[:8] or secrets.token_hex(3)
        path = os.path.join(d, time.strftime("%H%M%S") + "-" + tok + "-" + name)
        tmp = path + ".part"
        left = n
        try:
            with open(lp(tmp), "wb") as f:
                while left > 0:
                    b = self.rfile.read(min(1 << 20, left))
                    if not b:
                        break
                    f.write(b)
                    left -= len(b)
            if left:
                os.remove(lp(tmp))
                self.close_connection = True
                return self._json({"error": "上传中断"}, 400)
            os.replace(lp(tmp), lp(path))
        except OSError as e:
            return self._json({"error": f"保存失败：{e}"}, 500)
        log(f"upload {n} B -> {path}")
        self._json({"ok": True, "path": path, "name": name, "size": n})

    def sse(self, obj):
        self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n")
        self.wfile.flush()

    def app_turn(self, sid, path, title, text, cwd="", cfg=None):
        """Type the turn into the live App (existing session, or a new one when sid is empty);
        stream the reply from the transcript. Returns False only when nothing was sent."""
        turn = AppTurn(title, sid)
        key = sid or f"new:{time.time()}"
        # a turn is running: the App queues the message, and that turn keeps its own bookkeeping
        mid = bool(sid) and status_for(sid, turn_only=True) == "running"
        with _lock:
            if sid and sid in _running:
                mid = True
            if not mid:
                _running[key] = turn
        try:
            t_start = time.time()
            plan = plan_state(path if sid else None)
            if sid:
                off = os.path.getsize(lp(path))
                verdict = app_drive("send", title, text, cfg=cfg)
            else:
                before = set(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")))
                off = 0
                verdict = app_drive("new", text=text, cwd=cwd, cfg=cfg)
            log(f"app {'send' if sid else 'new'} sid={sid or '-'} cwd={cwd} cid={self._cid or '-'} -> {verdict}")
            self._app_verdict = verdict
            if not verdict.startswith("OK"):
                return False
            self._mark_sent(sid)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            client_ok = True

            def emit(o):
                nonlocal client_ok
                if client_ok:
                    try:
                        self.sse(o)
                    except OSError:
                        client_ok = False  # keep tailing so _running stays accurate

            emit({"type": "init", "id": sid or None, "mode": "app"})
            needle = clean_user(text)[:40]
            if not sid:
                # the App names the new transcript itself: find the fresh .jsonl holding our text
                while not sid and time.time() - t_start < 30:
                    time.sleep(1)
                    for f in set(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl"))) - before:
                        if any(r.get("type") == "user" and needle in
                               clean_user(text_of((r.get("message") or {}).get("content")))
                               for r in records(f)):
                            sid, path = os.path.basename(f)[:-6], f
                            break
                if not sid:
                    emit({"type": "done", "error": True,
                          "result": "已在 App 里新建并发送，但 30 秒内没找到新会话的转录；请在 App 或刷新列表查看"})
                    return None
                turn.sid = sid
                turn.title = app_title(sid)   # may still be "" -> kill_tree retries lazily
                with _lock:
                    _running.pop(key, None)
                    _running[sid] = turn
                key = sid
                log(f"app new -> sid={sid}")
                self._mark_sent(sid)     # a retried request can now be pointed at the new chat
                emit({"type": "init", "id": sid, "mode": "app"})
            seen_user, last_end, buf, t0 = False, 0.0, b"", time.time()
            last_new = t0
            while True:
                with open(lp(path), "rb") as f:
                    f.seek(off)
                    chunk = f.read()
                off += len(chunk)
                buf += chunk
                *lines, buf = buf.split(b"\n")
                now = time.time()
                if lines:
                    last_new = now
                done = False
                for ln in lines:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    t = r.get("type")
                    if r.get("isSidechain"):
                        continue
                    if not seen_user and t in ("queue-operation", "attachment"):
                        got = r.get("content") if t == "queue-operation" else queued_command(r)
                        if needle and needle in clean_user(text_of(got)):
                            seen_user = True
                            emit({"type": "seen"})
                    elif t == "user" and seen_user and is_prompt(r) and text_of(
                            (r.get("message") or {}).get("content")).startswith("[Request interrupted by user"):
                        done = True      # Esc / Stop pressed in the App: no stop_hook_summary follows
                    if t == "user" and not seen_user:
                        if needle and needle in clean_user(text_of((r.get("message") or {}).get("content"))):
                            seen_user = True
                            emit({"type": "seen"})
                    elif t == "assistant" and seen_user:
                        msg = r.get("message") or {}
                        for b in msg.get("content") or []:
                            e = block_event(b, plan) if isinstance(b, dict) else None
                            if e:
                                emit(e)
                        if r.get("isApiErrorMessage"):
                            done = True
                        last_end = now if msg.get("stop_reason") == "end_turn" else 0.0
                    elif t == "system" and r.get("subtype") == "stop_hook_summary" and seen_user:
                        done = True
                if done or (mid and seen_user):
                    emit({"type": "done", "ms": int((now - t0) * 1000)})
                    break
                if not seen_user and now - t0 > 20:
                    emit({"type": "done", "error": True, "result": "App 未确认收到这条消息（20 秒内转录里没出现）"})
                    break
                if (last_end and now - last_end > 30) or (turn.stopped and now - last_new > 5) \
                        or now - t0 > 4 * 3600:
                    emit({"type": "done", "ms": int((now - t0) * 1000)})
                    break
                time.sleep(0.7)
            return None
        finally:
            with _lock:
                if _running.get(key) is turn:
                    _running.pop(key, None)

    def send_turn(self, body):
        """Deliver each client id (cid) at most once: a retry after a lost reply gets
        {"dup": true, "state": "sent"|"pending", "sid"} instead of a second copy in the App."""
        cid = str(body.get("cid") or "")[:64]
        if cid:
            rec = cid_claim(cid)
            if rec:
                log(f"send dup cid={cid} -> {rec['state']} sid={rec['sid'] or '-'}")
                return self._json({"dup": True, "state": rec["state"], "sid": rec["sid"]})
        self._cid, self._cid_sent = cid, False
        try:
            return self._send_turn(body)
        finally:
            if cid and not self._cid_sent:
                cid_done(cid, False)

    def _mark_sent(self, sid=""):
        if self._cid:
            cid_done(self._cid, True, sid)
            self._cid_sent = True

    def _send_turn(self, body):
        text = (body.get("text") or "").strip()
        sid = body.get("id") or ""
        if not text:
            return self._json({"error": "empty"}, 400)
        cwd = body.get("cwd") or ""
        if sid:
            p = session_path(sid)
            if not p:
                return self._json({"error": "unknown session"}, 404)
            m = session_meta(p)
            cwd = cwd or m["cwd"]
            model = body.get("model") or m["model"]
        else:
            model = body.get("model") or ""
        if not sid or m.get("entry") == "claude-desktop":
            # New chats and desktop-app sessions go through the App only. A CLI turn would
            # branch the transcript / create a chat the App never shows, so we refuse instead.
            title = (app_title(sid) or m.get("ctitle") or "") if sid else ""
            if sid and not title:
                return self._json({"error": "未发送：这个桌面会话没有标题，无法在 App 侧栏里定位"}, 503)
            if not os.path.exists(APP_DRIVE):
                return self._json({"error": "未发送：缺少 app_drive.ps1"}, 503)
            # only what differs from the session's current App settings gets clicked
            node = app_tree()[1].get(sid) if sid else None
            cfg = {k: body.get(k) for k in ("model", "effort", "perm")
                   if body.get(k) and (not node or body.get(k) != node.get(k))}
            if cfg.get("perm") == "bypassPermissions":
                cfg["confirm_bypass"] = bool(body.get("confirm_bypass"))
            uc = body.get("ultracode")
            if isinstance(uc, bool) and (not node or uc != bool(node.get("ultracode"))):
                cfg["ultracode"] = uc
            if not sid and isinstance(body.get("new_in"), dict):
                cfg["new_in"] = body["new_in"]
            r = self.app_turn(sid, p if sid else None, title, text,
                              cwd="" if sid else cwd, cfg=cfg)
            if r is not False:
                return r
            v = self._app_verdict
            why = ("本机桌面没在渲染（远程桌面断开且没转到本机显示器，或窗口被最小化/锁屏）"
                   if "uia-tree-empty" in v or "no-uia-window" in v else
                   "App 没开" if "no-app-window" in v else
                   "App 侧栏里找不到这个会话（可能已归档）" if "not-in-sidebar" in v else
                   "App 的最近文件夹里没有这个目录，先在 App 里用它开一次会话" if "folder-not-in-app-recent" in v else
                   "切到 Bypass 需要你在网页上确认" if "bypass-needs-confirm" in v else
                   "Ultracode 没能在 App 里切过去" if "config-ultracode" in v else
                   "模型 / effort / 权限没能在 App 里切过去" if "config-" in v else v)
            return self._json({"error": f"未发送：{why}。为避免和 App 分叉，不走 CLI。[{v}]"}, 503)
        if not cwd or not os.path.isdir(cwd):
            cwd = os.path.expanduser("~")
        key = sid or f"new:{time.time()}"
        with _lock:
            if sid and sid in _running:
                return self._json({"error": "this session is already running a turn"}, 409)
            perm = body.get("perm") or "bypassPermissions"
            argv = [CLAUDE, "-p", "--output-format", "stream-json", "--verbose"]
            argv += (["--dangerously-skip-permissions"] if perm == "bypassPermissions"
                     else ["--permission-mode", perm])
            if body.get("effort") in EFFORT_LABEL:
                argv += ["--effort", body["effort"]]
            if sid:
                argv += ["--resume", sid]
            if model and model.startswith("claude-"):
                argv += ["--model", model]
            proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, creationflags=NOWIN)
            _running[key] = proc
        log(f"turn start sid={sid or 'new'} cwd={cwd} model={model or 'default'} pid={proc.pid}")
        self._mark_sent(sid)
        proc.stdin.write(text.encode("utf-8"))
        proc.stdin.close()
        err = []
        threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True).start()
        plan = plan_state(session_path(sid) if sid else None)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        client_ok = True
        saw_done = False
        try:
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                out = []
                t = ev.get("type")
                if t == "system" and ev.get("subtype") == "init":
                    new_id = ev.get("session_id")
                    if new_id and not sid:
                        with _lock:
                            _running[new_id] = _running.pop(key, proc)
                        key = new_id
                    out.append({"type": "init", "id": new_id, "model": ev.get("model")})
                elif t == "assistant":
                    for b in (ev.get("message") or {}).get("content") or []:
                        e = block_event(b, plan) if isinstance(b, dict) else None
                        if e:
                            out.append(e)
                elif t == "result":
                    saw_done = True
                    out.append({"type": "done", "id": ev.get("session_id"), "error": ev.get("is_error"),
                                "cost": ev.get("total_cost_usd"), "ms": ev.get("duration_ms"),
                                "result": ev.get("result") if ev.get("is_error") else None})
                if client_ok:
                    for o in out:
                        try:
                            self.sse(o)
                        except OSError:
                            client_ok = False  # keep the turn running; UI reloads from transcript
                            break
            proc.wait()
            if client_ok and not saw_done and proc.returncode not in (0, None):
                e = (b"".join(err) if err else b"").decode("utf-8", "replace")[-600:]
                self.sse({"type": "done", "error": True, "result": f"exit {proc.returncode}: {e}"})
        finally:
            with _lock:
                _running.pop(key, None)
            log(f"turn end sid={key} rc={proc.returncode}")


class Server(ThreadingHTTPServer):
    """One server per port. HTTPServer's default SO_REUSEADDR lets Windows run many on the same port,
    each with its own _running/_cids, and requests land on a random one."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def bind(port, public):
    for k in range(15):
        try:
            srv = Server((HOST, port), H)
            break
        except OSError as e:
            if k == 14:
                log(f"port {port} taken, exit: {e}")
                raise SystemExit(1)
            time.sleep(1)
    srv.daemon_threads = True
    srv.public = public
    return srv


def main():
    local = bind(PORT, False)
    if PUBLIC_PORT:
        pub = bind(PUBLIC_PORT, True)
        threading.Thread(target=pub.serve_forever, daemon=True).start()
    threading.Thread(target=list_sessions, daemon=True).start()  # warm the metadata cache
    log(f"claude_remote start pid={os.getpid()} local={PORT} public={PUBLIC_PORT or 'off'} claude={CLAUDE}")
    local.serve_forever()


if __name__ == "__main__":
    import sys
    if "--set-password" in sys.argv:   # password on stdin, never on the command line
        pw = sys.stdin.readline().rstrip("\r\n")
        if not pw:
            sys.exit("empty password")
        set_password(pw)
        print("password set; all web logins reset")
    else:
        main()
