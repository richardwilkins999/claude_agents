#!/usr/bin/env python3
"""Local dashboard for Richard's Claude Code agents.

Serves a UI on http://127.0.0.1:7787 that shows each agent in
~/.claude/agents, streams live activity while a task runs, and lets the
user dispatch tasks (spawns `claude -p` headless runs) or stop them.
Binds to localhost only.
"""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOME = Path.home()
AGENT_DIR = HOME / ".claude" / "agents"
BASE_DIR = Path(__file__).resolve().parent
HISTORY_FILE = BASE_DIR / "history.json"
CLAUDE_BIN = shutil.which("claude") or str(HOME / ".local" / "bin" / "claude")
PORT = 7787

EMOJI = {
    "job-hunter": "\U0001F4BC",
    "media-librarian": "\U0001F39E️",
    "trading-researcher": "\U0001F4C8",
    "trading-executor": "\U0001F4B9",
    "resume-writer": "\U0001F4C4",
}

# Tools each headless run may use without prompting. Task/Agent lets the
# top-level session hand off to the named subagent.
ALLOWED_TOOLS = {
    "job-hunter": "Task,Agent,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "media-librarian": "Task,Agent,Bash,Read,Write,Glob,Grep",
    "trading-researcher": "Task,Agent,Bash,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "trading-executor": "Task,Agent,Bash,Read,Write,Glob,Grep,WebFetch",
    "resume-writer": "Task,Agent,Bash,Read,Write,Glob,Grep",
}
DEFAULT_TOOLS = "Task,Agent,Read,Glob,Grep"

# Data files/dirs surfaced per agent in the UI.
DATA_SOURCES = {
    "job-hunter": [
        ("Career profile", HOME / "Documents/job-search/profile.md", "file"),
        ("Application log", HOME / "Documents/job-search/applications.md", "file"),
    ],
    "media-librarian": [
        ("Quarantine", HOME / "Media-Quarantine", "dir"),
        ("Music library", HOME / "Music", "dir"),
        ("Photo library", HOME / "Pictures", "dir"),
    ],
    "trading-researcher": [
        ("Watchlist", HOME / "Documents/trading/watchlist.md", "file"),
        ("Trade theses", HOME / "Documents/trading/theses", "dir"),
    ],
    "trading-executor": [
        ("Trade log", HOME / "Documents/trading/trade-log.md", "file"),
    ],
    "resume-writer": [
        ("Company template", HOME / "Documents/resume", "dir"),
        ("Generated resumes", HOME / "Documents/resume/output", "dir"),
    ],
}

lock = threading.Lock()
runs = {}          # agent -> {proc, task, started, feed(deque), status}
history = {}       # agent -> last finished run summary
sse_clients = []   # list of queue.Queue


def load_history():
    global history
    try:
        history = json.loads(HISTORY_FILE.read_text())
    except Exception:
        history = {}


def save_history():
    try:
        HISTORY_FILE.write_text(json.dumps(history, indent=1))
    except Exception:
        pass


def broadcast(event):
    with lock:
        agent = event.get("agent")
        if agent and agent in runs:
            runs[agent]["feed"].append(event)
        clients = list(sse_clients)
    for q in clients:
        try:
            q.put_nowait(event)
        except Exception:
            pass


def parse_agents():
    agents = []
    if not AGENT_DIR.is_dir():
        return agents
    for f in sorted(AGENT_DIR.glob("*.md")):
        name, desc = f.stem, ""
        try:
            text = f.read_text()
            m = re.search(r"^---\n(.*?)\n---", text, re.S)
            if m:
                for line in m.group(1).splitlines():
                    if line.startswith("name:"):
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("description:"):
                        desc = line.split(":", 1)[1].strip()
        except Exception:
            pass
        agents.append({"name": name, "description": desc,
                       "emoji": EMOJI.get(name, "\U0001F916")})
    return agents


def agent_state():
    out = []
    with lock:
        for a in parse_agents():
            r = runs.get(a["name"])
            a["status"] = r["status"] if r else "idle"
            a["task"] = r["task"] if r else None
            a["started"] = r["started"] if r else None
            a["feed"] = list(r["feed"]) if r else []
            a["lastRun"] = history.get(a["name"])
            out.append(a)
    return out


def summarize_tool(name, inp):
    inp = inp or {}
    hint = (inp.get("command") or inp.get("file_path") or inp.get("query")
            or inp.get("url") or inp.get("prompt") or inp.get("description") or "")
    hint = str(hint).replace("\n", " ")
    if len(hint) > 120:
        hint = hint[:117] + "..."
    return f"{name}  {hint}".strip()


def reader_thread(agent, proc):
    result_text, cost = "", None
    for raw in proc.stdout:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            broadcast({"agent": agent, "kind": "status", "text": "session started"})
        elif t == "assistant":
            for block in (ev.get("message") or {}).get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    broadcast({"agent": agent, "kind": "text",
                               "text": block["text"].strip()})
                elif block.get("type") == "tool_use":
                    broadcast({"agent": agent, "kind": "tool",
                               "text": summarize_tool(block.get("name", "?"),
                                                      block.get("input"))})
        elif t == "result":
            result_text = ev.get("result") or ev.get("subtype", "")
            cost = ev.get("total_cost_usd")
    proc.wait()
    ok = proc.returncode == 0
    with lock:
        r = runs.get(agent)
        task = r["task"] if r else ""
        started = r["started"] if r else time.time()
        history[agent] = {
            "task": task,
            "finished": time.time(),
            "duration": round(time.time() - started),
            "ok": ok,
            "result": result_text[-4000:],
            "cost": cost,
        }
        runs.pop(agent, None)
        save_history()
    broadcast({"agent": agent, "kind": "done" if ok else "error",
               "text": result_text or ("finished" if ok else "run failed"),
               "cost": cost})


def start_run(agent, task):
    with lock:
        if agent in runs:
            return False, "agent already has a task running"
    prompt = (f"Use the {agent} subagent to handle this task, then report its "
              f"outcome:\n\n{task}")
    args = [CLAUDE_BIN, "-p", prompt,
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", "acceptEdits",
            "--allowedTools", ALLOWED_TOOLS.get(agent, DEFAULT_TOOLS)]
    try:
        proc = subprocess.Popen(
            args, cwd=str(HOME), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            start_new_session=True)
    except OSError as e:
        return False, f"failed to launch claude: {e}"
    with lock:
        runs[agent] = {"proc": proc, "task": task, "started": time.time(),
                       "feed": deque(maxlen=300), "status": "running"}
    broadcast({"agent": agent, "kind": "status", "text": f"task dispatched: {task}"})
    threading.Thread(target=reader_thread, args=(agent, proc), daemon=True).start()
    return True, "started"


def stop_run(agent):
    with lock:
        r = runs.get(agent)
    if not r:
        return False, "nothing running"
    try:
        r["proc"].terminate()
    except Exception:
        pass
    broadcast({"agent": agent, "kind": "status", "text": "stop requested"})
    return True, "stopping"


def read_data(agent):
    out = []
    for title, path, kind in DATA_SOURCES.get(agent, []):
        entry = {"title": title, "path": str(path)}
        if kind == "file":
            if path.is_file():
                text = path.read_text(errors="replace")
                entry["content"] = text[-20000:]
            else:
                entry["content"] = "(not created yet)"
        else:
            if path.is_dir():
                names = []
                for p in sorted(path.rglob("*")):
                    if p.is_file():
                        rel = p.relative_to(path)
                        names.append(f"{rel}  ({p.stat().st_size // 1024} KB)")
                    if len(names) >= 200:
                        names.append("... (truncated)")
                        break
                entry["content"] = "\n".join(names) or "(empty)"
            else:
                entry["content"] = "(folder does not exist yet)"
        out.append(entry)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            body = (BASE_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/api/agents":
            self._json({"agents": agent_state(), "claude": CLAUDE_BIN})
        elif url.path == "/api/data":
            agent = parse_qs(url.query).get("agent", [""])[0]
            self._json({"files": read_data(agent)})
        elif url.path == "/api/events":
            q = queue.Queue(maxsize=500)
            with lock:
                sse_clients.append(q)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                while True:
                    try:
                        ev = q.get(timeout=20)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with lock:
                    if q in sse_clients:
                        sse_clients.remove(q)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        agent = payload.get("agent", "")
        known = {a["name"] for a in parse_agents()}
        if agent not in known:
            return self._json({"error": f"unknown agent {agent!r}"}, 400)
        if self.path == "/api/run":
            task = (payload.get("task") or "").strip()
            if not task:
                return self._json({"error": "empty task"}, 400)
            ok, msg = start_run(agent, task)
            self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        elif self.path == "/api/stop":
            ok, msg = stop_run(agent)
            self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        else:
            self._json({"error": "not found"}, 404)


if __name__ == "__main__":
    load_history()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Agent dashboard on http://127.0.0.1:{PORT}  (claude: {CLAUDE_BIN})")
    server.serve_forever()
