"""Keeps Claude Desktop Remote running on this PC (no admin needed).

  pythonw supervisor.py          # started at logon and every 5 min by the scheduled task
                                 # (install.ps1); a second copy exits at once

1. claude_remote.py: probed every 15 s on its local port, restarted only after 4 failed probes in a
   row (a busy PC answers late; restarting early used to pile up copies). Before a restart any old
   listener on its ports is killed.
2. Optional public tunnel (config.json "relay"): `ssh -N -R 127.0.0.1:<remote_port> ->
   127.0.0.1:<public port>`. The relay's Caddy serves HTTPS and proxies to that loopback port. The
   PC only dials out; nothing listens on a public interface here.

config.json (next to this file):
  {"relay": {"host": "my-relay", "remote_port": 18787},   # ssh alias from ~/.ssh/config, or null
   "port": 8787, "public_port": 8788}
"""
import datetime
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

D = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(D, "supervisor.log")
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
T0 = time.time()


def log(msg):
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1 << 20:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%F %T} {msg}\n")
    except OSError:
        pass


def load_cfg():
    try:
        with open(os.path.join(D, "config.json"), encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    c.setdefault("port", 8787)
    c.setdefault("public_port", 8788)
    return c


def single_instance():
    """Hold an exclusive loopback port for our lifetime: a second supervisor cannot bind it."""
    s = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", 8799))
        s.listen(1)
    except OSError:
        sys.exit(0)
    return s


def alive(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=8) as s:
            s.settimeout(8)
            s.sendall(b"HEAD /login HTTP/1.0\r\n\r\n")
            return s.recv(12).startswith(b"HTTP/")
    except OSError:
        return False


def clear_ports(ports):
    """Kill python processes still listening on our loopback ports."""
    run = lambda a: subprocess.run(a, capture_output=True, creationflags=NOWIN, timeout=30).stdout.decode("mbcs", "replace")
    try:
        lines = run(["netstat", "-ano", "-p", "TCP"]).splitlines()
        pids = {p[4] for p in (ln.split() for ln in lines)
                if len(p) == 5 and p[3] == "LISTENING" and p[1] in {f"127.0.0.1:{x}" for x in ports}}
        for pid in pids:
            if "python" in run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]).lower():
                run(["taskkill", "/F", "/PID", pid])
                log(f"killed old listener pid={pid}")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"clear_ports: {e}")


def supervise_server(cfg):
    env = dict(os.environ, CLAUDE_REMOTE_PORT=str(cfg["port"]), CLAUDE_REMOTE_PUBLIC_PORT=str(cfg["public_port"]))
    exe = sys.executable          # pythonw.exe when started by the task: no console window
    bad, starts = 0, []
    while True:
        bad = 0 if alive(cfg["port"]) else bad + 1
        if (bad == 1 and time.time() - T0 < 60) or bad >= 4:
            bad = 0
            clear_ports([cfg["port"], cfg["public_port"]])
            now = time.time()
            starts = [t for t in starts if now - t < 86400] + [now]
            log(f"claude_remote down -> start (restarts in 24h: {len(starts)})")
            subprocess.Popen([exe, os.path.join(D, "claude_remote.py")], cwd=D, env=env, creationflags=NOWIN,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(20)
        time.sleep(15)


def tunnel(host, rport, lport):
    ssh = shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
    argv = [ssh, "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=10",
            "-R", f"127.0.0.1:{rport}:127.0.0.1:{lport}", host]
    while True:
        t0 = time.time()
        log(f"tunnel {host}:{rport} -> local {lport}: connect")
        try:
            p = subprocess.run(argv, creationflags=NOWIN, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            err = p.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            log(f"tunnel exit {p.returncode} after {time.time() - t0:.0f}s {err[0][:200]}")
        except OSError as e:
            log(f"tunnel start failed: {e}")
        # the relay may hold the port ~60 s after a network blip (ExitOnForwardFailure)
        time.sleep(5 if time.time() - t0 > 60 else 15)


def main():
    lock = single_instance()  # noqa: F841  (kept open for the process lifetime)
    cfg = load_cfg()
    log(f"supervisor start pid={os.getpid()} cfg={json.dumps(cfg)}")
    relay = cfg.get("relay") or {}
    if relay.get("host") and cfg["public_port"]:
        threading.Thread(target=tunnel, args=(relay["host"], int(relay.get("remote_port") or 18787),
                                              cfg["public_port"]), daemon=True).start()
    supervise_server(cfg)


if __name__ == "__main__":
    main()
