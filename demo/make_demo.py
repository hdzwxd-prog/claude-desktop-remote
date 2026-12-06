"""Write a fake Claude data folder for screenshots and UI work: no real sessions are read.

  python demo/make_demo.py            # -> demo/data (git-ignored)
  set CLAUDE_REMOTE_PROJECTS=demo\\data\\projects
  set CLAUDE_REMOTE_APP_DATA=demo\\data\\app
  python src/claude_remote.py         # http://127.0.0.1:8787
"""
import json
import os
import shutil
import time
import uuid

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
NOW = time.time()
PLAN, WRAP = "mcp__ccd_turn__update_plan", "mcp__ccd_turn__wrap_up"


def ts(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


class Chat:
    def __init__(self, cwd, title, t0):
        self.id, self.cwd, self.title, self.t, self.recs = str(uuid.uuid4()), cwd, title, t0, []

    def _r(self, typ, **kw):
        self.t += 7
        r = {"type": typ, "uuid": str(uuid.uuid4()), "timestamp": ts(self.t), "sessionId": self.id,
             "cwd": self.cwd, "entrypoint": "claude-desktop", **kw}
        self.recs.append(r)
        return r

    def user(self, text):
        self._r("user", message={"role": "user", "content": text})

    def say(self, *blocks):
        content = []
        for b in blocks:
            if isinstance(b, str):
                content.append({"type": "text", "text": b})
            else:
                name, inp = b
                content.append({"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:20], "name": name, "input": inp})
        self._r("assistant", message={"role": "assistant", "model": "claude-opus-5-5", "content": content})
        for b in content:
            if b["type"] == "tool_use":
                self._r("user", message={"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b["id"], "content": "ok"}]})

    def end(self):
        self._r("system", subtype="stop_hook_summary")

    def save(self):
        d = os.path.join(ROOT, "projects", self.cwd.replace(":", "-").replace("\\", "-").replace("/", "-"))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, self.id + ".jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "custom-title", "customTitle": self.title, "sessionId": self.id}) + "\n")
            for r in self.recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.utime(os.path.join(d, self.id + ".jsonl"), (self.t, self.t))
        return self


def main():
    shutil.rmtree(ROOT, ignore_errors=True)
    W = r"C:\Users\demo\code"
    chats = []

    c = Chat(W + r"\todo-app", "给待办应用加离线同步", NOW - 3600)
    c.user("给 todo-app 加离线同步：断网时改动先存本地，联网后自动合并，冲突以最后修改为准。")
    c.say((PLAN, {"items": [{"content": "读现有存储层", "status": "in_progress"},
                            {"content": "加本地变更队列", "status": "pending"},
                            {"content": "联网后合并与冲突处理", "status": "pending"},
                            {"content": "补测试并跑通", "status": "pending"}]}),
          ("Read", {"file_path": W + r"\todo-app\src\store.ts"}),
          ("Grep", {"pattern": "fetch\\(", "path": "src"}))
    c.say("存储层目前每次改动都直接 `fetch` 到服务端，没有本地缓存。我会加一个变更队列：\n\n"
          "| 场景 | 处理 |\n|---|---|\n| 在线 | 立即提交，失败则入队 |\n| 离线 | 写入 IndexedDB 队列 |\n"
          "| 恢复联网 | 按时间顺序重放，冲突取 `updatedAt` 较新者 |",
          (PLAN, {"advance": True}),
          ("Edit", {"file_path": W + r"\todo-app\src\sync\queue.ts"}),
          ("Edit", {"file_path": W + r"\todo-app\src\store.ts"}),
          (PLAN, {"advance": True}),
          ("Write", {"file_path": W + r"\todo-app\src\sync\merge.ts"}),
          (PLAN, {"advance": True}),
          ("Bash", {"command": "npm test -- sync", "description": "Run sync tests"}))
    c.say("```text\n PASS  src/sync/queue.test.ts (8 tests)\n PASS  src/sync/merge.test.ts (11 tests)\n```",
          (WRAP, {"recap": "离线队列与合并已完成，19 个同步测试全部通过；还没在真机上断网实测。",
                  "ask": "要我再加一个断网状态的提示条吗？",
                  "actions": [{"label": "加提示条"}, {"label": "先不用"}]}),
          "离线同步做好了：\n\n- 改动先写入本地队列，联网后按顺序重放\n- 冲突以 `updatedAt` 较新的一方为准\n"
          "- 新增 [queue.ts](src/sync/queue.ts) 和 [merge.ts](src/sync/merge.ts)，19 个测试通过\n\n"
          "还没在真机上断网测过。")
    c.end()
    chats.append(c.save())

    c = Chat(W + r"\todo-app", "修复登录页在 iOS 上的跳动", NOW - 5 * 3600)
    c.user("登录页在 iPhone 上点输入框时整页会跳一下，帮我看看。")
    c.say(("Read", {"file_path": W + r"\todo-app\src\pages\Login.tsx"}),
          "原因是输入框字号 14px，iOS Safari 会自动放大页面。改成 16px 并去掉 `100vh`，改用 `100dvh`。",
          ("Edit", {"file_path": W + r"\todo-app\src\pages\Login.css"}),
          "已修复，请在手机上刷新确认。")
    c.end()
    chats.append(c.save())

    c = Chat(W + r"\data-pipeline", "每日报表跑得太慢", NOW - 20)
    c.user("每日报表现在要跑 40 分钟，找找瓶颈。")
    c.say((PLAN, {"items": [{"content": "给各阶段计时", "status": "in_progress"},
                            {"content": "定位最慢的一步", "status": "pending"},
                            {"content": "优化并对比耗时", "status": "pending"}]}),
          ("Bash", {"command": "python -m cProfile -o prof.out report.py --date 2026-12-01",
                    "description": "Profile the daily report"}),
          "92% 的时间花在 `join_orders()`：它在循环里逐行查询数据库。改成一次批量查询后再在内存里关联。",
          (PLAN, {"advance": True}),
          ("Edit", {"file_path": W + r"\data-pipeline\report.py"}),
          (PLAN, {"advance": True}),
          ("Bash", {"command": "python report.py --date 2026-12-01", "description": "Rerun the report"}))
    chats.append(c.save())            # no stop summary: still running

    c = Chat(W + r"\notes", "整理本周会议纪要", NOW - 2 * 86400)
    c.user("把 meetings/ 下本周的纪要整理成一页摘要。")
    c.say(("Glob", {"pattern": "meetings/2026-11-*.md"}),
          "已整理到 [weekly-summary.md](weekly-summary.md)：3 个决定、5 个待办、2 个风险。")
    c.end()
    chats.append(c.save())

    # desktop App metadata: one file per session + sidebar layout
    scope = os.path.join(ROOT, "app", "claude-code-sessions", "acct", "org")
    os.makedirs(scope, exist_ok=True)
    pinned = []
    for i, c in enumerate(chats):
        local = "local_" + uuid.uuid4().hex[:12]
        if i == 0:
            pinned.append("x:" + local)
        with open(os.path.join(scope, local + ".json"), "w", encoding="utf-8") as f:
            json.dump({"sessionId": local, "cliSessionId": c.id, "title": c.title, "cwd": c.cwd,
                       "folderPlace": {"cwd": c.cwd}, "model": "claude-opus-5-5", "effort": "high",
                       "permissionMode": "acceptEdits", "lastActivityAt": int(c.t * 1000),
                       "createdAt": int(c.t * 1000) - 600000}, f, ensure_ascii=False)
    cfg = {"preferences": {"epitaxyPrefs": {
        "dframe-code-sections": {"acct/org": {"sections": [
            {"id": "p", "kind": "pinned", "order": 0, "shown": True},
            {"id": "s", "kind": "sessions", "order": 1, "shown": True}]}},
        "dframe-local-slice": {"pinnedOrder": pinned}}}}
    with open(os.path.join(ROOT, "app", "claude_desktop_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    print(ROOT)


if __name__ == "__main__":
    main()
