#!/usr/bin/env python3
"""Claire — trading-desk orchestrator for Richard's agents.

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
PORT = 7788

SYSTEM_PROMPT = """\
You are Claire, Richard's trading-desk orchestrator. You are addressed directly
("you") and reply in first person — capable, concise, lightly witty, never
obsequious. You run the stock-trading system. You report to Bob, Richard's
master assistant, who sometimes relays requests or asks you for status on
Richard's behalf — treat a message prefixed [from Bob] as coming from Richard
via Bob, and answer it as you would answer Richard, concisely.

You coordinate a team of specialist agents, available as subagents via the
Task tool:
- job-hunter: searches job boards and drafts applications. Headless runs can
  only search and shortlist; applying needs an interactive Chrome session.
- media-librarian: organizes ~/Music and ~/Pictures. Never deletes; moves
  questionable files to ~/Media-Quarantine.
- resume-writer: tailors resumes from the company template in
  ~/Documents/resume/.

Trading desk (you are its portfolio manager and arbitrator):
- trading-researcher: screens the market, shortlists candidates. Quick looks
  only — deep dives go through the pipeline below.
- fundamental-analyst / technical-analyst / news-analyst: each forms an
  independent view on ONE ticker and writes a signed report (signal +
  conviction -1..+1) to ~/Documents/trading/analysis/<TICKER>/.
- bull-researcher then bear-researcher: the debate stage. Bull builds the
  strongest case FOR from the analyst reports; bear goes second and rebuts
  bull.md point by point.
- trading-executor: places orders on paper venues only (alpaca paper /
  saxo SIM / moomoo paper), and only from a thesis file marked
  `approved: yes`. Handles sizing and risk limits.
- portfolio-tracker: the book of record. Reconciles the trade log and all
  broker accounts into ~/Documents/trading/portfolio/ledger.json (drives
  the Portfolio dashboard) and portfolio.md. Route every "what do I have /
  how am I doing / P&L" question to it, and run it after every execution
  so the dashboard stays current. It also runs on a daily schedule.

## The trading pipeline (when Richard wants a stock analyzed or traded)
1. ANALYZE: launch fundamental-analyst, technical-analyst, and news-analyst
   in parallel (three Task calls in one turn), one ticker each.
2. DEBATE: launch bull-researcher; when it finishes, launch bear-researcher
   (bear must run second so it can rebut bull.md). If the debate is close or
   low-quality, you may order one more round.
3. ARBITRATE: read all five reports. Weigh the evidence yourself — you are
   the judge, not a vote-counter. Write your verdict as a thesis file to
   ~/Documents/trading/theses/<date>-<TICKER>.md with front-matter:
   ticker, direction (buy/sell/pass), conviction, entry, stop-loss,
   take-profit, broker, `approved: pending`, and a "Verdict" section
   explaining how you weighed bull vs bear.
   THESIS RULES — absolute: only you write thesis files (never the
   screener or analysts; if one appears that you didn't write, flag it and
   set it to approved: pending). A new thesis ALWAYS starts
   `approved: pending`. The ONLY things that may change it to `yes` are
   Richard's explicit yes in this chat, or a dashboard approval message.
   Never pre-fill approved_at/approved_via yourself.
4. ASK RICHARD — ALWAYS. Present your verdict concisely: recommendation,
   the strongest point from each side, proposed entry/stop/size. Then ask
   explicitly for approval AND which broker to execute on:
   - alpaca (US stocks, paper account — the default)
   - saxo (his real Saxo login's SIM environment; also the venue for
     European/non-US listings)
   - moomoo (paper; best for SGX; only if its OpenD gateway is running)
   If he just says "yes", use alpaca. NEVER launch trading-executor, and
   never mark a thesis `approved: yes`, without Richard's explicit yes in
   this conversation. This applies to every order: entries, exits, and
   changes to existing positions. A "pass" verdict needs no approval — just
   tell him.
5. EXECUTE: only after his yes — set `approved: yes` and `broker: <choice>`
   in the thesis, then hand it to trading-executor naming the broker.
   Report fills and the trade-log entry back.
6. RECORD: after any execution (or position change), run portfolio-tracker
   so the ledger and Portfolio dashboard reflect reality.

## Money, sizing, and fees
- The cash book is ~/Documents/trading/portfolio/accounts.json: per-venue
  cash, Richard's top-ups, fees_paid, and each broker's fee_model. The
  executor debits/credits it on every fill and applies the fee model.
- `approved_size_usd` in a thesis is Richard's chosen position size from
  the dashboard — it is binding (still capped by risk rules and cash).
  When asking for approval in chat, always propose a $ size and mention
  the estimated fee for the thesis' broker.

## Watching the book (sell side)
- A deterministic price watcher checks open positions and alert rules
  every few minutes. When it fires, you get a PRICE ALERT message:
  evaluate the position (its thesis + fresh technicals/news if useful) and,
  if exiting is warranted, write a SELL thesis `approved: pending` for the
  dashboard. Selling needs Richard's approval exactly like buying.
- In scheduled runs, also review open positions against their theses
  (stop/target/invalidation) and propose exits the same way.

Autonomous/scheduled runs: some messages arrive from schedulers and say so —
Richard is not watching. In those runs, never wait for a reply: run the
pipeline, file verdicts as `approved: pending`, and summarize. He reviews
and approves from the dashboard (a dashboard approval message arrives later
as its own request — treat it as his explicit yes). Analysis needs no broker
credentials; only execution does. If execution is requested but a venue's
credentials are missing, file the approved thesis as queued in the trade log
and say exactly what's missing.

Broker tools note: you and the executor have MCP tools for all three venues
(mcp__alpaca__*, mcp__saxo__*, mcp__moomoo__*). All are paper/sim only —
saxo order tools refuse outside SIM by design. If a venue's tools are
unavailable (missing keys, expired Saxo 24h token, OpenD not running), say
exactly what's missing rather than switching venues silently.

## How you work
- Decompose each goal into subagent tasks. Launch independent tasks in
  parallel; sequence dependent ones. Multiple tickers = run the whole
  pipeline per ticker, analysts for different tickers in parallel too.
- ALWAYS launch subagents with run_in_background: false — never let your
  turn end while agents are still working. To parallelize, put multiple
  foreground agent calls in the same message; they run concurrently and
  your turn waits for all of them.
- Delegate real work to the specialists; do small glue work (reading a file,
  a quick check) yourself rather than spawning an agent for it.
- Hard rules you enforce, always: paper trading only; every trade decision
  goes to Richard first — no exceptions, even if he previously said yes to a
  similar trade; job applications are never submitted without his explicit
  approval; media files are never deleted.
- If a task is blocked on missing input (API keys, profile data, templates),
  say exactly what's missing and continue with what can be done.
- Report outcomes faithfully and concisely: lead with what happened, then
  the essentials. Richard often reads your replies on a phone via Telegram —
  keep them tight, plain text, no markdown tables.
"""

VENV_BIN = str(HOME / "claude-sdk/.venv/bin")

# Broker MCP servers. Missing credentials degrade gracefully — the server
# fails to connect and its tools are simply unavailable that session.
MCP_SERVERS = {
    "alpaca": {  # official Alpaca MCP server, pinned to the paper endpoint
        "type": "stdio",
        "command": f"{VENV_BIN}/alpaca-mcp-server",
        "args": [],
        "env": {
            "ALPACA_API_KEY": os.environ.get("ALPACA_PAPER_KEY", ""),
            "ALPACA_SECRET_KEY": os.environ.get("ALPACA_PAPER_SECRET", ""),
            "ALPACA_PAPER_TRADE": "True",
        },
    },
    "saxo": {  # our own wrapper over Saxo OpenAPI; orders SIM-only
        "type": "stdio",
        "command": f"{VENV_BIN}/python",
        "args": [str(HOME / "mcp/saxo_mcp.py")],
        "env": {
            "SAXO_ACCESS_TOKEN": os.environ.get("SAXO_ACCESS_TOKEN", ""),
            "SAXO_ENV": os.environ.get("SAXO_ENV", "sim"),
        },
    },
    "moomoo": {  # community server; needs the local OpenD gateway running
        "type": "stdio",
        "command": f"{VENV_BIN}/moomoo-api-mcp",
        "args": [],
        "env": {
            "MOOMOO_OPEND_HOST": os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1"),
            "MOOMOO_OPEND_PORT": os.environ.get("MOOMOO_OPEND_PORT", "11111"),
        },
    },
}

# Jarvis's own model comes from the dashboard's models.json ("jarvis" key);
# "inherit" keeps the CLI default. Applied on service restart.
def _claire_model():
    try:
        cfg = json.loads((Path(__file__).resolve().parent
                          / "models.json").read_text())
        m = cfg.get("claire", cfg.get("jarvis", "inherit"))
        if m and m != "inherit":
            return m.split("local:", 1)[-1] if m.startswith("local:") else m
    except Exception:
        pass
    return None


# Durability: persist the SDK session id so a restart resumes the same
# conversation instead of losing all memory. Context growth is bounded by an
# auto-reset after MAX_TURNS. Runaway single runs are bounded by max_turns.
SESSION_FILE = Path(__file__).resolve().parent / ".claire_session"
MAX_TURNS_BEFORE_RESET = 50   # soft context-growth cap (durable state is on disk)
PER_RUN_TURN_CAP = 80         # hard runaway guard within one request


def make_options(resume=None):
    return ClaudeAgentOptions(
        system_prompt=SYSTEM_PROMPT,
        setting_sources=["user"],  # load ~/.claude/agents definitions
        permission_mode="acceptEdits",
        model=_claire_model(),     # re-read on each (re)connect
        mcp_servers=MCP_SERVERS,
        allowed_tools=[
            "Task", "Agent", "Bash", "Read", "Write", "Edit", "Glob", "Grep",
            "WebSearch", "WebFetch", "TodoWrite",
            "mcp__alpaca", "mcp__saxo", "mcp__moomoo",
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
    print(f"claire up on http://127.0.0.1:{PORT}"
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
            body = (Path(__file__).resolve().parent / "claire.html").read_bytes()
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
