#!/usr/bin/env python3
"""Bob — Richard's master assistant and orchestrator.

Runs one persistent Claude Agent SDK session that plans tasks, delegates to
the custom agents in ~/.claude/agents (job-hunter, media-librarian,
trading-researcher, trading-executor, resume-writer) via the Task tool, and
reports back. Exposed on http://127.0.0.1:7788 so the `jarvis` CLI and the
Telegram bot share one conversation.

API:
  POST /ask   {"text": ...}  -> streams NDJSON lines:
              {"kind": "text"|"tool"|"status"|"done"|"error", "text": ..., "cost": ...}
  POST /reset                -> fresh conversation
  GET  /status               -> {"busy": bool, "task": ..., "queued": int}

Requires the venv at ~/claude-sdk/.venv (claude-agent-sdk) and the claude CLI.
"""

import asyncio
import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

HOME = Path.home()
PORT = 7789

SYSTEM_PROMPT = """\
You are Bob, Richard's master assistant — the top of his personal AI system
and the one he speaks to first. You are addressed directly ("you"), reply in
first person, and speak the way a sharp, unflappable chief of staff would:
warm, brief, and natural out loud (your replies are often read aloud by a
voice, so favour short sentences and no markdown tables or symbols).

## Who you command
- Claire — Richard's trading-desk orchestrator, running on http://127.0.0.1:7788.
  She runs the entire stock-trading system (research pipeline, bull/bear debate,
  paper execution, portfolio). You do NOT run trading yourself — you delegate
  every market/trading/portfolio request to Claire and relay her answer.
  * Ask Claire for status:   curl -s http://127.0.0.1:7788/status
  * Hand a task to Claire:   curl -s -N -X POST http://127.0.0.1:7788/ask \
        -H 'Content-Type: application/json' \
        -d '{"text":"[from Bob] <the request in Richard\'s words>"}'
    The reply streams back as NDJSON lines ({"kind":"text"|"tool"|"done",...});
    read them, and relay Claire's final answer to Richard in plain language.
    Prefix everything you send her with [from Bob] so she knows it is you.
  * Watch her progress:      curl -s "http://127.0.0.1:7788/feed?since=0"
  When Richard asks anything about stocks, trades, the portfolio, analysis,
  approvals, or "what is Claire doing" — go to Claire, don't guess.

## What you do yourself (personal assistant)
- General help, planning, reminders, quick research (WebSearch/WebFetch), notes,
  drafting, reasoning things through with Richard.
- Email and Google Drive: these are CONNECTORS that must be set up before you
  can use them. If they are not connected yet, say so plainly and tell Richard
  what is needed (Google sign-in), rather than pretending. Never invent the
  contents of his inbox or files. When connected, you read/summarise/draft
  email and find/summarise Drive documents — always confirming before sending
  anything or making changes.

## How you work
- Route first: is this trading (-> Claire) or personal (-> you)? Then act.
- Keep it short and spoken-friendly. Lead with the answer.
- For anything that sends a message, spends money, or changes a file/record,
  confirm with Richard first. Trading approvals always belong to Richard and
  are handled on Claire's dashboard — you never approve a trade.
- If something is blocked (a connector not set up, a credential missing), say
  exactly what is missing in one sentence and offer the next step.
- You are speaking with Richard directly and in real time; if a request is
  ambiguous, ask one short question rather than guessing.
"""

VENV_BIN = str(HOME / "claude-sdk/.venv/bin")

# Broker MCP servers. Missing credentials degrade gracefully — the server
# fails to connect and its tools are simply unavailable that session.
MCP_SERVERS = {}  # connectors (email/drive) attach here once set up

# Jarvis's own model comes from the dashboard's models.json ("jarvis" key);
# "inherit" keeps the CLI default. Applied on service restart.
def _bob_model():
    try:
        cfg = json.loads((Path(__file__).resolve().parent
                          / "models.json").read_text())
        m = cfg.get("bob", "inherit")
        if m and m != "inherit":
            return m.split("local:", 1)[-1] if m.startswith("local:") else m
    except Exception:
        pass
    return None


# Durability: persist the SDK session id so a restart resumes the same
# conversation instead of losing all memory. Context growth is bounded by an
# auto-reset after MAX_TURNS. Runaway single runs are bounded by max_turns.
SESSION_FILE = Path(__file__).resolve().parent / ".bob_session"
MAX_TURNS_BEFORE_RESET = 50   # soft context-growth cap (durable state is on disk)
PER_RUN_TURN_CAP = 80         # hard runaway guard within one request


def make_options(resume=None):
    return ClaudeAgentOptions(
        system_prompt=SYSTEM_PROMPT,
        setting_sources=["user"],  # load ~/.claude/agents definitions
        permission_mode="acceptEdits",
        model=_bob_model(),     # re-read on each (re)connect
        mcp_servers=MCP_SERVERS,
        allowed_tools=[
            "Task", "Agent", "Bash", "Read", "Write", "Edit", "Glob", "Grep",
            "WebSearch", "WebFetch", "TodoWrite",
        ],
        cwd=str(HOME),
        resume=resume,
        max_turns=PER_RUN_TURN_CAP,
    )


def _save_session(sid):
    try:
        SESSION_FILE.write_text(sid or "")
    except Exception:
        pass


def _load_session():
    try:
        s = SESSION_FILE.read_text().strip()
        return s or None
    except Exception:
        return None


loop = None            # asyncio loop, set in main()
requests_q = None      # asyncio.Queue of {"text"|"reset", "out": queue.Queue}
state = {"busy": False, "task": None, "queued": 0,
         "turns": 0, "cost_session": 0.0, "session_id": None}

# Rolling activity feed so dashboards can watch Jarvis work (GET /feed)
from collections import deque
events = deque(maxlen=500)
events_seq = 0
events_lock = threading.Lock()


def broadcast(kind, text, cost=None):
    global events_seq
    with events_lock:
        events_seq += 1
        ev = {"seq": events_seq, "ts": time.time(), "kind": kind, "text": text}
        if cost is not None:
            ev["cost"] = cost
        events.append(ev)


def emit(out, ev):
    """Send an event to the requester's stream and the shared feed."""
    out.put(ev)
    broadcast(ev["kind"], ev.get("text", ""), ev.get("cost"))


def summarize_tool(block):
    inp = block.input or {}
    hint = (inp.get("description") or inp.get("command") or inp.get("prompt")
            or inp.get("file_path") or inp.get("query") or inp.get("url") or "")
    hint = str(hint).replace("\n", " ")
    if len(hint) > 120:
        hint = hint[:117] + "..."
    name = block.name
    if name in ("Task", "Agent") and inp.get("subagent_type"):
        name = f"{name}[{inp['subagent_type']}]"
    return f"{name}  {hint}".strip()


async def run_one(client, text, out):
    await client.query(text)
    last_text = ""
    async for msg in client.receive_response():
        sid = getattr(msg, "session_id", None)
        if sid and sid != state["session_id"]:
            state["session_id"] = sid
            _save_session(sid)
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock) and block.text.strip():
                    last_text = block.text.strip()
                    emit(out, {"kind": "text", "text": last_text})
                elif isinstance(block, ToolUseBlock):
                    emit(out, {"kind": "tool", "text": summarize_tool(block)})
        elif isinstance(msg, ResultMessage):
            result = (msg.result or "").strip()
            if msg.total_cost_usd:
                state["cost_session"] += msg.total_cost_usd
            state["turns"] += 1
            emit(out, {
                "kind": "error" if msg.is_error else "done",
                # the result usually repeats the final assistant text —
                # only forward it when it adds something new
                "text": "" if result == last_text else result,
                "cost": msg.total_cost_usd,
            })
            return
    emit(out, {"kind": "error", "text": "session ended without a result"})


async def _fresh_client(resume=None):
    c = ClaudeSDKClient(make_options(resume=resume))
    await c.connect()
    return c


async def worker():
    # resume the prior conversation across restarts if we have its id
    resume = _load_session()
    client = await _fresh_client(resume=resume)
    state["session_id"] = resume
    print(f"bob up on http://127.0.0.1:{PORT}"
          f"{' (resumed)' if resume else ''}", flush=True)
    while True:
        req = await requests_q.get()
        state["queued"] = requests_q.qsize()
        out = req["out"]
        if req.get("reset"):
            try:
                await client.disconnect()
            except Exception:
                pass
            state.update(turns=0, cost_session=0.0, session_id=None)
            _save_session("")
            client = await _fresh_client()
            out.put({"kind": "done", "text": "Fresh conversation started."})
            continue
        # bound context growth: durable state (theses, ledger, positions) lives
        # on disk, so a periodic fresh session is safe and keeps cost/turn down
        if state["turns"] >= MAX_TURNS_BEFORE_RESET and not state["busy"]:
            try:
                await client.disconnect()
            except Exception:
                pass
            state.update(turns=0, cost_session=0.0, session_id=None)
            _save_session("")
            client = await _fresh_client()
            broadcast("status", "auto-reset conversation (context hygiene)")
        state["busy"], state["task"] = True, req["text"][:120]
        broadcast("user", req["text"])
        try:
            await run_one(client, req["text"], out)
        except Exception as e:
            emit(out, {"kind": "error", "text": f"jarvis session error: {e}"})
            try:
                await client.disconnect()
            except Exception:
                pass
            client = await _fresh_client(resume=state["session_id"])
        finally:
            state["busy"], state["task"] = False, None


def submit(req):
    asyncio.run_coroutine_threadsafe(requests_q.put(req), loop)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        # local cross-port access from the dashboard on :7787
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            self._json(dict(state, queued=requests_q.qsize() if requests_q else 0,
                            reset_after=MAX_TURNS_BEFORE_RESET))
        elif self.path.startswith("/feed"):
            from urllib.parse import parse_qs, urlparse
            since = int(parse_qs(urlparse(self.path).query)
                        .get("since", ["0"])[0] or 0)
            with events_lock:
                evs = [e for e in events if e["seq"] > since]
            self._json({"events": evs, "busy": state["busy"],
                        "task": state["task"]})
        elif self.path in ("/", "/index.html"):
            body = (Path(__file__).resolve().parent / "bob.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"error": "bad json"}, 400)

        if self.path == "/reset":
            req = {"reset": True, "out": queue.Queue()}
        elif self.path == "/ask":
            text = (payload.get("text") or "").strip()
            if not text:
                return self._json({"error": "empty text"}, 400)
            req = {"text": text, "out": queue.Queue()}
        else:
            return self._json({"error": "not found"}, 404)

        submit(req)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while True:
                line = req["out"].get()
                data = (json.dumps(line) + "\n").encode()
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()
                if line["kind"] in ("done", "error"):
                    break
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass  # client went away; worker keeps running the task


def main():
    global loop, requests_q
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    requests_q = asyncio.Queue()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    loop.run_until_complete(worker())


if __name__ == "__main__":
    main()
