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
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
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
    "portfolio-tracker": "\U0001F4D2",
    "fundamental-analyst": "\U0001F4CA",
    "technical-analyst": "\U0001F4C9",
    "news-analyst": "\U0001F4F0",
    "bull-researcher": "\U0001F402",
    "bear-researcher": "\U0001F43B",
}

# Tools each headless run may use without prompting. Task/Agent lets the
# top-level session hand off to the named subagent.
ALLOWED_TOOLS = {
    "job-hunter": "Task,Agent,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "media-librarian": "Task,Agent,Bash,Read,Write,Glob,Grep",
    "trading-researcher": "Task,Agent,Bash,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "trading-executor": ("Task,Agent,Bash,Read,Write,Glob,Grep,WebFetch,"
                         "mcp__alpaca,mcp__saxo,mcp__moomoo"),
    "resume-writer": "Task,Agent,Bash,Read,Write,Glob,Grep",
    "portfolio-tracker": ("Task,Agent,Bash,Read,Write,Glob,Grep,"
                          "mcp__alpaca,mcp__saxo,mcp__moomoo"),
    # Pipeline analysts + debate — need web/bash to fetch data and Write to
    # save their per-ticker reports (matches each agent's own tools: line).
    "fundamental-analyst": "Task,Agent,Bash,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "technical-analyst": "Task,Agent,Bash,Read,Write,Glob,Grep,WebFetch",
    "news-analyst": "Task,Agent,Read,Write,Glob,Grep,WebSearch,WebFetch",
    "bull-researcher": "Task,Agent,Read,Write,Glob,Grep",
    "bear-researcher": "Task,Agent,Read,Write,Glob,Grep",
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
    "portfolio-tracker": [
        ("Ledger", HOME / "Documents/trading/portfolio/ledger.json", "file"),
        ("Portfolio report", HOME / "Documents/trading/portfolio/portfolio.md", "file"),
        ("Trade log", HOME / "Documents/trading/trade-log.md", "file"),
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


# Agents hidden from the dashboard (files kept; Jarvis can still use them)
HIDDEN_AGENTS = {"job-hunter", "resume-writer"}


def parse_agents():
    agents = []
    if not AGENT_DIR.is_dir():
        return agents
    for f in sorted(AGENT_DIR.glob("*.md")):
        if f.stem in HIDDEN_AGENTS:
            continue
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


# ---------------------------------------------------------------- trading --
ANALYSIS_DIR = HOME / "Documents/trading/analysis"
THESES_DIR = HOME / "Documents/trading/theses"
market_cache = {}  # url -> (ts, data)
VALID_SYMBOL = re.compile(r"^[A-Za-z0-9.^=-]{1,12}$")


def yahoo_chart(symbol, rng="6mo", interval="1d"):
    """Fetch OHLCV from Yahoo's keyless chart API, cached for 60s."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?range={rng}&interval={interval}")
    now = time.time()
    hit = market_cache.get(url)
    if hit and now - hit[0] < 60:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = json.load(r)
    res = raw["chart"]["result"][0]
    quote = res["indicators"]["quote"][0]
    ts = res.get("timestamp") or []
    data = {
        "meta": {k: res["meta"].get(k) for k in (
            "symbol", "shortName", "longName", "currency", "exchangeName",
            "regularMarketPrice", "previousClose", "chartPreviousClose",
            "fiftyTwoWeekHigh", "fiftyTwoWeekLow", "regularMarketVolume",
            "regularMarketTime")},
        "t": ts,
        "o": quote.get("open") or [],
        "h": quote.get("high") or [],
        "l": quote.get("low") or [],
        "c": quote.get("close") or [],
        "v": quote.get("volume") or [],
    }
    market_cache[url] = (now, data)
    return data


def parse_frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        body = text[m.end():]
    else:
        body = text
    return meta, body


# agents occasionally vary report filenames — normalize to canonical stems
STEM_ALIASES = {"technical": "technicals", "ta": "technicals",
                "news": "sentiment", "fundamental": "fundamentals"}


def read_analysis(ticker):
    d = ANALYSIS_DIR / ticker.upper()
    out = []
    if d.is_dir():
        order = ["fundamentals", "technicals", "sentiment", "bull", "bear"]
        for f in d.glob("*.md"):
            stem = STEM_ALIASES.get(f.stem, f.stem)
            meta, body = parse_frontmatter(f.read_text(errors="replace"))
            out.append({"file": stem, "meta": meta, "body": body[-15000:],
                        "mtime": f.stat().st_mtime})
        out.sort(key=lambda r: order.index(r["file"])
                 if r["file"] in order else 99)
    return out


def list_analysis_tickers():
    if not ANALYSIS_DIR.is_dir():
        return []
    out = []
    for d in ANALYSIS_DIR.iterdir():
        if d.is_dir():
            files = list(d.glob("*.md"))
            if files:
                out.append({"ticker": d.name,
                            "files": len(files),
                            "mtime": max(f.stat().st_mtime for f in files)})
    return sorted(out, key=lambda x: -x["mtime"])


def read_theses():
    out = []
    if THESES_DIR.is_dir():
        for f in sorted(THESES_DIR.glob("*.md"),
                        key=lambda p: -p.stat().st_mtime)[:30]:
            meta, body = parse_frontmatter(f.read_text(errors="replace"))
            out.append({"file": f.name, "meta": meta, "body": body[-15000:],
                        "mtime": f.stat().st_mtime})
    return out


STEM_BY_AGENT = {"fundamental-analyst": "fundamentals",
                 "technical-analyst": "technicals",
                 "news-analyst": "sentiment",
                 "bull-researcher": "bull", "bear-researcher": "bear"}

mcp_cache = {"ts": 0, "data": None}


def mcp_status():
    """Probe broker connectivity directly (credentials/gateways), cached 30s."""
    now = time.time()
    if mcp_cache["data"] and now - mcp_cache["ts"] < 30:
        return mcp_cache["data"]
    out = {}
    # alpaca: keys present -> probe the paper account endpoint
    key = os.environ.get("ALPACA_PAPER_KEY", "")
    sec = os.environ.get("ALPACA_PAPER_SECRET", "")
    if not key or not sec:
        out["alpaca"] = {"ok": False, "note": "keys not set"}
    else:
        try:
            req = urllib.request.Request(
                "https://paper-api.alpaca.markets/v2/account",
                headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec})
            with urllib.request.urlopen(req, timeout=6):
                out["alpaca"] = {"ok": True, "note": "paper account connected"}
        except Exception as e:
            out["alpaca"] = {"ok": False, "note": f"auth failed: {e}"}
    # saxo: token present -> probe users/me on the right env
    tok = os.environ.get("SAXO_ACCESS_TOKEN", "")
    env = os.environ.get("SAXO_ENV", "sim")
    if not tok:
        out["saxo"] = {"ok": False, "note": "token not set (24h token from developer.saxo)"}
    else:
        base = ("https://gateway.saxobank.com/sim/openapi" if env == "sim"
                else "https://gateway.saxobank.com/openapi")
        try:
            req = urllib.request.Request(base + "/port/v1/users/me",
                                         headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req, timeout=6):
                out["saxo"] = {"ok": True, "note": f"{env} connected"}
        except Exception:
            out["saxo"] = {"ok": False, "note": "token expired/invalid — refresh at developer.saxo"}
    # moomoo: is the OpenD gateway listening?
    import socket
    host = os.environ.get("MOOMOO_OPEND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOMOO_OPEND_PORT", "11111"))
    try:
        with socket.create_connection((host, port), timeout=1):
            out["moomoo"] = {"ok": True, "note": "OpenD gateway up"}
    except Exception:
        out["moomoo"] = {"ok": False, "note": "OpenD gateway not running"}
    mcp_cache.update(ts=now, data=out)
    return out


def agent_reports(agent):
    """All analysis reports written by one pipeline agent, newest first."""
    stem = STEM_BY_AGENT.get(agent)
    if not stem:
        return []
    out = []
    for t in list_analysis_tickers():
        for r in read_analysis(t["ticker"]):
            if r["file"] == stem:
                r["ticker"] = t["ticker"]
                out.append(r)
    return sorted(out, key=lambda r: -r["mtime"])


# --------------------------------------------------- approval ledger --
# The approval gate's integrity: an execution requires a server-minted,
# single-use token that ONLY this endpoint produces. A chat message alone
# ("Richard approved…") can no longer authorize a trade — the executor must
# verify the token against this ledger, and the reconciliation sweep flags
# any approval that never reaches "executed".
APPROVALS_FILE = HOME / "Documents/trading/portfolio/approvals.json"


def jarvis_up():
    try:
        with urllib.request.urlopen("http://127.0.0.1:7788/status", timeout=4):
            return True
    except Exception:
        return False


def ask_jarvis(text):
    """Dispatch a turn to Jarvis; return True if he was reachable to accept it.
    Does NOT block for the turn to finish — the worker runs it independently."""
    if not jarvis_up():
        return False
    ask_jarvis_async(text)
    return True


def load_approvals():
    with acct_lock:
        try:
            return json.loads(APPROVALS_FILE.read_text())
        except Exception:
            return {}


def save_approvals(d):
    with acct_lock:
        APPROVALS_FILE.parent.mkdir(parents=True, exist_ok=True)
        APPROVALS_FILE.write_text(json.dumps(d, indent=1))


def _fm_set(fm, key, value):
    if re.search(rf"^{key}:.*$", fm, re.M):
        return re.sub(rf"^{key}:.*$", f"{key}: {value}", fm, flags=re.M)
    return fm.rstrip() + f"\n{key}: {value}"


def thesis_action(fname, action, size_usd=None):
    """Approve (with a chosen position size) or reject a thesis. On approve,
    mint a single-use token, record it in the approvals ledger, and ask
    Jarvis to execute — the executor must verify the token before trading."""
    if action not in ("approve", "reject"):
        return {"error": "bad action"}, 400
    f = THESES_DIR / os.path.basename(fname)
    if not f.is_file():
        return {"error": "thesis not found"}, 404
    text = f.read_text(errors="replace")
    value = "yes" if action == "approve" else "no"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return {"error": "thesis has no front-matter"}, 500
    fm = m.group(1)
    fm = re.sub(r"^(approved_(at|via|size_usd)|approval_token):.*\n?", "",
                fm, flags=re.M).rstrip()
    fm = _fm_set(fm, "approved", value)
    fm += f"\napproved_at: {stamp}\napproved_via: dashboard"
    broker = "alpaca"
    bm = re.search(r"^broker:\s*(\S+)", fm, re.M)
    if bm:
        broker = bm.group(1).lower()
    size_note, token = "", None
    if action == "approve":
        if size_usd:
            try:
                size_usd = round(float(size_usd), 2)
                fm += f"\napproved_size_usd: {size_usd}"
                size_note = (f" Chosen position size: {size_usd:,.2f} "
                             f"(approved_size_usd; use it, capped by risk "
                             f"rules and cash).")
            except (TypeError, ValueError):
                size_usd = None
        token = secrets.token_hex(16)
        fm += f"\napproval_token: {token}"
        appr = load_approvals()
        appr[f.name] = {"token": token, "status": "approved", "broker": broker,
                        "size_usd": size_usd, "approved_at": stamp,
                        "dispatched": False}
        save_approvals(appr)
    f.write_text(text[:m.start(1)] + fm + text[m.end(1):])
    if action == "approve":
        ok = ask_jarvis(
            f"Richard clicked APPROVE on thesis {f.name} in the dashboard.{size_note} "
            f"To execute you MUST first verify the approval token: run "
            f"`curl -s -X POST http://127.0.0.1:7787/api/verify-approval "
            f"-H 'Content-Type: application/json' -d '{{\"file\":\"{f.name}\","
            f"\"token\":\"{token}\"}}'` — proceed to hand it to trading-executor "
            f"on broker {broker} ONLY if that returns ok:true. After the fill, "
            f"the executor records it via /api/execute-fill; then run "
            f"portfolio-tracker. If verification fails, STOP and tell Richard.")
        if not ok:
            appr = load_approvals()
            if f.name in appr:
                appr[f.name]["status"] = "dispatch_failed"
                save_approvals(appr)
            return {"ok": True, "approved": value, "file": f.name,
                    "executing": False,
                    "warning": "approval recorded, but Jarvis could not be "
                               "reached to execute — it will be retried by "
                               "the reconciliation sweep."}, 200
        appr = load_approvals()
        if f.name in appr:
            appr[f.name]["dispatched"] = True
            save_approvals(appr)
    else:
        appr = load_approvals()
        appr.pop(f.name, None)
        save_approvals(appr)
    return {"ok": True, "approved": value, "file": f.name,
            "size_usd": size_usd if action == "approve" else None,
            "executing": action == "approve"}, 200


def verify_approval(fname, token):
    """Executor calls this before trading. Confirms the token matches the
    server-minted one and the approval is live; marks it executing."""
    fname = os.path.basename(fname or "")
    appr = load_approvals()
    rec = appr.get(fname)
    if not rec:
        return {"ok": False, "error": "no approval on record for this thesis"}, 403
    if not token or not secrets.compare_digest(str(token), rec["token"]):
        return {"ok": False, "error": "approval token mismatch — refusing"}, 403
    if rec["status"] == "executed":
        return {"ok": False, "error": "already executed", "duplicate": True}, 409
    reverify = rec["status"] == "executing"
    rec["status"] = "executing"
    rec["verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_approvals(appr)
    out = {"ok": True, "broker": rec.get("broker"), "size_usd": rec.get("size_usd")}
    if reverify:
        out["note"] = ("already verified earlier — check for an existing open "
                       "order for this thesis before placing another")
    return out, 200


def reconcile_approvals():
    """Flag approvals that were granted but never reached 'executed'.
    Returns the list of stuck ones and re-nudges Jarvis once each."""
    appr = load_approvals()
    now = time.time()
    stuck = []
    changed = False
    for fname, rec in appr.items():
        if rec.get("status") in ("executed",):
            continue
        try:
            age = now - time.mktime(time.strptime(
                rec.get("verified_at") or rec["approved_at"],
                "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
        except Exception:
            age = 9999
        # approved/dispatch_failed and older than 8 min, or executing >30 min
        limit = 1800 if rec.get("status") == "executing" else 480
        if age > limit and not rec.get("flagged"):
            stuck.append({"file": fname, "status": rec.get("status"),
                          "age_min": round(age / 60), "broker": rec.get("broker")})
            rec["flagged"] = True
            changed = True
    if changed:
        save_approvals(appr)
        for s in stuck:
            ask_jarvis_async(
                f"RECONCILIATION (autonomous): thesis {s['file']} was approved "
                f"{s['age_min']} min ago but has not reached executed status "
                f"(current: {s['status']}). Check whether the order actually "
                f"placed on {s['broker']}: if not and the thesis is still "
                f"valid, re-verify its approval_token via "
                f"/api/verify-approval and place it; if it did place, record "
                f"it via /api/execute-fill. Report the outcome for Richard.")
    return stuck


# -------------------------------------------------------- world markets --
EXCHANGES = {
    "NASDAQ": {"name": "NASDAQ (US)", "cur": "USD", "symbols": [
        ("AAPL", "Apple"), ("MSFT", "Microsoft"), ("NVDA", "NVIDIA"),
        ("AMZN", "Amazon"), ("GOOGL", "Alphabet"), ("META", "Meta"),
        ("TSLA", "Tesla"), ("AVGO", "Broadcom"), ("COST", "Costco"),
        ("NFLX", "Netflix"), ("AMD", "AMD"), ("INTC", "Intel"),
        ("QCOM", "Qualcomm"), ("ADBE", "Adobe"), ("PEP", "PepsiCo"),
        ("CSCO", "Cisco"), ("AMAT", "Applied Materials"), ("PLTR", "Palantir"),
        ("MU", "Micron"), ("TMUS", "T-Mobile")]},
    "NYSE": {"name": "NYSE (US)", "cur": "USD", "symbols": [
        ("BRK-B", "Berkshire Hathaway"), ("JPM", "JPMorgan"), ("V", "Visa"),
        ("UNH", "UnitedHealth"), ("XOM", "Exxon Mobil"), ("WMT", "Walmart"),
        ("JNJ", "Johnson & Johnson"), ("PG", "Procter & Gamble"),
        ("MA", "Mastercard"), ("HD", "Home Depot"), ("CVX", "Chevron"),
        ("KO", "Coca-Cola"), ("BAC", "Bank of America"), ("LLY", "Eli Lilly"),
        ("ORCL", "Oracle"), ("CRM", "Salesforce"), ("DIS", "Disney"),
        ("MCD", "McDonald's"), ("CAT", "Caterpillar"), ("GE", "GE Aerospace")]},
    "LSE": {"name": "London (LSE)", "cur": "GBp", "symbols": [
        ("SHEL.L", "Shell"), ("AZN.L", "AstraZeneca"), ("HSBA.L", "HSBC"),
        ("ULVR.L", "Unilever"), ("BP.L", "BP"), ("GSK.L", "GSK"),
        ("RIO.L", "Rio Tinto"), ("LSEG.L", "LSE Group"), ("BARC.L", "Barclays"),
        ("VOD.L", "Vodafone"), ("TSCO.L", "Tesco"), ("PRU.L", "Prudential"),
        ("NG.L", "National Grid"), ("RR.L", "Rolls-Royce"), ("DGE.L", "Diageo"),
        ("BATS.L", "BAT"), ("LLOY.L", "Lloyds"), ("AAL.L", "Anglo American"),
        ("STAN.L", "Standard Chartered"), ("BT-A.L", "BT Group")]},
    "SGX": {"name": "Singapore (SGX)", "cur": "SGD", "symbols": [
        ("D05.SI", "DBS"), ("O39.SI", "OCBC"), ("U11.SI", "UOB"),
        ("Z74.SI", "Singtel"), ("C6L.SI", "Singapore Airlines"),
        ("S68.SI", "SGX"), ("A17U.SI", "CapLand Ascendas REIT"),
        ("C38U.SI", "CapLand Integrated Comm Trust"), ("G13.SI", "Genting SG"),
        ("F34.SI", "Wilmar"), ("BN4.SI", "Keppel"), ("S63.SI", "ST Engineering"),
        ("U96.SI", "Sembcorp"), ("9CI.SI", "CapitaLand Invest"),
        ("H78.SI", "Hongkong Land"), ("C07.SI", "Jardine C&C"),
        ("M44U.SI", "Mapletree Logistics"), ("N2IU.SI", "Mapletree PanAsia"),
        ("Y92.SI", "Thai Beverage"), ("S58.SI", "SATS")]},
    "HKEX": {"name": "Hong Kong (HKEX)", "cur": "HKD", "symbols": [
        ("0700.HK", "Tencent"), ("9988.HK", "Alibaba"), ("0005.HK", "HSBC"),
        ("1299.HK", "AIA"), ("0941.HK", "China Mobile"), ("3690.HK", "Meituan"),
        ("1810.HK", "Xiaomi"), ("2318.HK", "Ping An"), ("0388.HK", "HKEX"),
        ("0939.HK", "CCB"), ("1398.HK", "ICBC"), ("0883.HK", "CNOOC"),
        ("0016.HK", "SHK Properties"), ("0001.HK", "CK Hutchison"),
        ("1211.HK", "BYD"), ("2020.HK", "ANTA Sports"), ("9618.HK", "JD.com"),
        ("2331.HK", "Li Ning"), ("0027.HK", "Galaxy Ent"), ("0011.HK", "Hang Seng Bank")]},
    "TSE": {"name": "Tokyo (TSE)", "cur": "JPY", "symbols": [
        ("7203.T", "Toyota"), ("6758.T", "Sony"), ("9984.T", "SoftBank G"),
        ("8306.T", "MUFG"), ("6861.T", "Keyence"), ("9433.T", "KDDI"),
        ("9432.T", "NTT"), ("8035.T", "Tokyo Electron"), ("6501.T", "Hitachi"),
        ("7974.T", "Nintendo"), ("4063.T", "Shin-Etsu"), ("8058.T", "Mitsubishi Corp"),
        ("8001.T", "Itochu"), ("7267.T", "Honda"), ("6098.T", "Recruit"),
        ("4519.T", "Chugai Pharma"), ("6902.T", "Denso"), ("8766.T", "Tokio Marine"),
        ("9983.T", "Fast Retailing"), ("6367.T", "Daikin")]},
    "ASX": {"name": "Australia (ASX)", "cur": "AUD", "symbols": [
        ("BHP.AX", "BHP"), ("CBA.AX", "CommBank"), ("CSL.AX", "CSL"),
        ("NAB.AX", "NAB"), ("WBC.AX", "Westpac"), ("ANZ.AX", "ANZ"),
        ("WES.AX", "Wesfarmers"), ("MQG.AX", "Macquarie"), ("FMG.AX", "Fortescue"),
        ("RIO.AX", "Rio Tinto"), ("WDS.AX", "Woodside"), ("TLS.AX", "Telstra"),
        ("WOW.AX", "Woolworths"), ("GMG.AX", "Goodman"), ("TCL.AX", "Transurban"),
        ("STO.AX", "Santos"), ("QBE.AX", "QBE"), ("ALL.AX", "Aristocrat"),
        ("COL.AX", "Coles"), ("REA.AX", "REA Group")]},
    "XETRA": {"name": "Frankfurt (XETRA)", "cur": "EUR", "symbols": [
        ("SAP.DE", "SAP"), ("SIE.DE", "Siemens"), ("ALV.DE", "Allianz"),
        ("DTE.DE", "Deutsche Telekom"), ("AIR.DE", "Airbus"), ("MBG.DE", "Mercedes-Benz"),
        ("BMW.DE", "BMW"), ("BAS.DE", "BASF"), ("MUV2.DE", "Munich Re"),
        ("IFX.DE", "Infineon"), ("ADS.DE", "adidas"), ("DHL.DE", "DHL Group"),
        ("BAYN.DE", "Bayer"), ("VOW3.DE", "Volkswagen"), ("RWE.DE", "RWE"),
        ("DB1.DE", "Deutsche Boerse"), ("MRK.DE", "Merck KGaA"),
        ("HEN3.DE", "Henkel"), ("EOAN.DE", "E.ON"), ("CON.DE", "Continental")]},
    "PARIS": {"name": "Paris (Euronext)", "cur": "EUR", "symbols": [
        ("MC.PA", "LVMH"), ("OR.PA", "L'Oreal"), ("TTE.PA", "TotalEnergies"),
        ("SAN.PA", "Sanofi"), ("AIR.PA", "Airbus"), ("SU.PA", "Schneider"),
        ("AI.PA", "Air Liquide"), ("BNP.PA", "BNP Paribas"), ("KER.PA", "Kering"),
        ("RMS.PA", "Hermes"), ("CAP.PA", "Capgemini"), ("DG.PA", "Vinci"),
        ("BN.PA", "Danone"), ("ACA.PA", "Credit Agricole"), ("GLE.PA", "SocGen"),
        ("EL.PA", "EssilorLuxottica"), ("RI.PA", "Pernod Ricard"),
        ("SGO.PA", "Saint-Gobain"), ("STLAP.PA", "Stellantis"), ("VIE.PA", "Veolia")]},
    "NSE": {"name": "India (NSE)", "cur": "INR", "symbols": [
        ("RELIANCE.NS", "Reliance"), ("TCS.NS", "TCS"), ("HDFCBANK.NS", "HDFC Bank"),
        ("INFY.NS", "Infosys"), ("ICICIBANK.NS", "ICICI Bank"),
        ("HINDUNILVR.NS", "Hindustan Unilever"), ("ITC.NS", "ITC"),
        ("SBIN.NS", "SBI"), ("BHARTIARTL.NS", "Bharti Airtel"), ("LT.NS", "L&T"),
        ("KOTAKBANK.NS", "Kotak Bank"), ("AXISBANK.NS", "Axis Bank"),
        ("ASIANPAINT.NS", "Asian Paints"), ("MARUTI.NS", "Maruti Suzuki"),
        ("BAJFINANCE.NS", "Bajaj Finance"), ("WIPRO.NS", "Wipro"),
        ("HCLTECH.NS", "HCL Tech"), ("SUNPHARMA.NS", "Sun Pharma"),
        ("TITAN.NS", "Titan"), ("NTPC.NS", "NTPC")]},
}


# Yahoo screener exchange codes for the full-listing feature
SCREENER_CODE = {"NASDAQ": "NMS", "NYSE": "NYQ", "LSE": "LSE", "SGX": "SES",
                 "HKEX": "HKG", "TSE": "JPX", "ASX": "ASX", "XETRA": "GER",
                 "PARIS": "PAR", "NSE": "NSI"}
_crumb = {"cookie": None, "crumb": None, "ts": 0}


def _yahoo_crumb():
    """Fetch (and cache ~20 min) the cookie + crumb the screener API needs."""
    now = time.time()
    if _crumb["crumb"] and now - _crumb["ts"] < 1200:
        return _crumb["cookie"], _crumb["crumb"]
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    try:
        opener.open("https://fc.yahoo.com/", timeout=10)
    except Exception:
        pass
    cookie = "; ".join(f"{c.name}={c.value}" for c in cj)
    req = urllib.request.Request(
        "https://query2.finance.yahoo.com/v1/test/getcrumb",
        headers={"User-Agent": "Mozilla/5.0", "Cookie": cookie})
    with urllib.request.urlopen(req, timeout=10) as r:
        crumb = r.read().decode()
    _crumb.update(cookie=cookie, crumb=crumb, ts=now)
    return cookie, crumb


def screener_page(code, sort="marketcap", direction="desc", offset=0, size=100):
    """A page of an exchange's full listing via the Yahoo screener API,
    server-side sorted so 'sort by price' spans the whole exchange. Cached 60s."""
    scr = SCREENER_CODE.get(code)
    if not scr:
        return {"error": "unknown exchange"}
    size = max(1, min(int(size), 250))
    field = "intradayprice" if sort == "price" else "intradaymarketcap"
    stype = "ASC" if direction == "asc" else "DESC"
    ckey = f"scr:{scr}:{field}:{stype}:{offset}:{size}"
    now = time.time()
    hit = market_cache.get(ckey)
    if hit and now - hit[0] < 60:
        return hit[1]
    cookie, crumb = _yahoo_crumb()
    body = json.dumps({
        "size": size, "offset": int(offset), "sortField": field,
        "sortType": stype, "quoteType": "EQUITY",
        "query": {"operator": "AND",
                  "operands": [{"operator": "EQ", "operands": ["exchange", scr]}]},
    }).encode()
    req = urllib.request.Request(
        f"https://query1.finance.yahoo.com/v1/finance/screener?crumb={crumb}",
        data=body, headers={"User-Agent": "Mozilla/5.0", "Cookie": cookie,
                            "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.load(r)
    res = raw["finance"]["result"][0]
    out = {"total": res.get("total", 0), "offset": int(offset), "size": size,
           "sort": sort, "dir": direction,
           "rows": [{"symbol": q.get("symbol"),
                     "name": q.get("shortName") or q.get("longName"),
                     "price": q.get("regularMarketPrice"),
                     "change": q.get("regularMarketChangePercent"),
                     "cur": q.get("currency"),
                     "mktcap": q.get("marketCap")}
                    for q in res.get("quotes", [])]}
    market_cache[ckey] = (now, out)
    return out


def yahoo_spark(symbols):
    """Batch price + day sparkline for a list of symbols, cached 60s."""
    url = ("https://query1.finance.yahoo.com/v8/finance/spark?symbols="
           + ",".join(symbols) + "&range=1d&interval=15m")
    now = time.time()
    hit = market_cache.get(url)
    if hit and now - hit[0] < 60:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.load(r)
    rows = {}
    for sym, item in raw.items():
        if not isinstance(item, dict):
            continue
        closes = [c for c in (item.get("close") or []) if c is not None]
        prev = item.get("previousClose") or item.get("chartPreviousClose")
        rows[sym] = {
            # market closed => no intraday bars; show last known close
            "price": closes[-1] if closes else prev,
            "prev": prev,
            "closes": closes[-40:],
        }
    market_cache[url] = (now, rows)
    return rows


# ticker suffix -> trading currency (Yahoo convention; .L is pence not GBP)
SUFFIX_CUR = {".SI": "SGD", ".HK": "HKD", ".T": "JPY", ".L": "GBp",
              ".AX": "AUD", ".DE": "EUR", ".PA": "EUR", ".NS": "INR",
              ".F": "EUR"}


def ticker_currency(symbol):
    for suf, cur in SUFFIX_CUR.items():
        if symbol.upper().endswith(suf):
            return cur
    return "USD"


def fx_rate(frm, to):
    """FX rate frm->to via Yahoo, cached 5 min. Handles GBp (pence): a price
    quoted in GBp is 1/100 of GBP, so GBp->USD = (GBP->USD)/100."""
    to = to.upper()
    pence = (frm == "GBp")
    frm = "GBP" if pence else frm.upper()
    if frm == to and not pence:
        return 1.0
    key = f"fx:{frm}:{to}"
    now = time.time()
    hit = market_cache.get(key)
    if hit and now - hit[0] < 300:
        base = hit[1]
    else:
        base = 1.0 if frm == to else None
        try:
            url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
                   f"{frm}{to}=X?range=1d&interval=1d")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = json.load(r)
            base = raw["chart"]["result"][0]["meta"]["regularMarketPrice"]
        except Exception:
            pass
        market_cache[key] = (now, base)
    if base is None:
        return None
    return base / 100.0 if pence else base


def yahoo_search(q):
    from urllib.parse import quote as _q
    url = ("https://query1.finance.yahoo.com/v1/finance/search?q="
           + _q(q) + "&quotesCount=10&newsCount=0")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = json.load(r)
    return [{"symbol": x.get("symbol"), "name": x.get("shortname") or x.get("longname"),
             "exchange": x.get("exchDisp"), "type": x.get("quoteType")}
            for x in raw.get("quotes", []) if x.get("quoteType") == "EQUITY"]


# ------------------------------------------------------------- accounts --
PORTFOLIO_DIR = HOME / "Documents/trading/portfolio"
ACCOUNTS_FILE = PORTFOLIO_DIR / "accounts.json"
ALERTS_FILE = PORTFOLIO_DIR / "alerts.json"
acct_lock = threading.Lock()

DEFAULT_ACCOUNTS = {
    "alpaca": {"currency": "USD", "cash": 100000.0, "start": 100000.0,
               "deposits": [], "fees_paid": 0.0,
               "fee_model": {"type": "flat", "per_trade": 0.0,
                             "note": "commission-free (US stocks)"}},
    "saxo": {"currency": "USD", "cash": 100000.0, "start": 100000.0,
             "deposits": [], "fees_paid": 0.0,
             "fee_model": {"type": "pct", "pct": 0.0008, "min": 5.0,
                           "note": "0.08% min $5 — Saxo Classic, US stocks"}},
    "moomoo": {"currency": "USD", "cash": 100000.0, "start": 100000.0,
               "deposits": [], "fees_paid": 0.0,
               "fee_model": {"type": "flat", "per_trade": 0.99,
                             "note": "US$0.99 platform fee per trade"}},
}


def load_accounts():
    with acct_lock:
        if not ACCOUNTS_FILE.is_file():
            PORTFOLIO_DIR.mkdir(parents=True, exist_ok=True)
            ACCOUNTS_FILE.write_text(json.dumps(DEFAULT_ACCOUNTS, indent=1))
        try:
            return json.loads(ACCOUNTS_FILE.read_text())
        except ValueError:
            return DEFAULT_ACCOUNTS


def save_accounts(data):
    with acct_lock:
        ACCOUNTS_FILE.write_text(json.dumps(data, indent=1))


def estimate_fee(broker, notional):
    fm = load_accounts().get(broker, {}).get("fee_model", {})
    if fm.get("type") == "pct":
        return round(max(notional * fm.get("pct", 0), fm.get("min", 0)), 2)
    return round(fm.get("per_trade", 0.0), 2)


def account_action(broker, action, amount):
    accts = load_accounts()
    if broker not in accts:
        return {"error": f"unknown broker {broker!r}"}, 404
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"error": "bad amount"}, 400
    if amount <= 0:
        return {"error": "amount must be positive"}, 400
    if action == "withdraw":
        if amount > accts[broker]["cash"]:
            return {"error": "insufficient cash"}, 400
        amount = -amount
    elif action != "deposit":
        return {"error": "action must be deposit or withdraw"}, 400
    accts[broker]["cash"] = round(accts[broker]["cash"] + amount, 2)
    accts[broker]["deposits"].append(
        {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
         "amount": amount})
    save_accounts(accts)
    return {"ok": True, "broker": broker, "cash": accts[broker]["cash"]}, 200


def execute_fill(p):
    """Deterministic cash/fee update on a fill — the ONLY writer of account
    cash for trades (the executor calls this instead of hand-editing JSON).
    Converts foreign-currency trades to the account's base currency via live
    FX, applies the broker's fee model, guards cash, and closes the approval."""
    broker = (p.get("broker") or "").lower()
    ticker = (p.get("ticker") or "").upper()
    side = (p.get("side") or "").lower()
    try:
        qty = float(p.get("qty"))
        price = float(p.get("price"))
    except (TypeError, ValueError):
        return {"error": "qty and price required (numbers)"}, 400
    if side not in ("buy", "sell"):
        return {"error": "side must be buy or sell"}, 400
    accts = load_accounts()
    if broker not in accts:
        return {"error": f"unknown broker {broker!r}"}, 404
    base = accts[broker].get("currency", "USD")
    price_cur = p.get("price_currency") or ticker_currency(ticker)
    fx = fx_rate(price_cur, base)
    if fx is None:
        return {"error": f"no FX rate {price_cur}->{base}; fill not recorded"}, 502
    notional_base = qty * price * fx
    fee_base = p.get("fee")
    fee_base = round(float(fee_base), 2) if fee_base is not None \
        else estimate_fee(broker, notional_base)
    cash = accts[broker]["cash"]
    if side == "buy":
        total = notional_base + fee_base
        if total > cash + 1e-6:
            return {"error": f"insufficient cash: need {total:.2f} {base}, "
                             f"have {cash:.2f}"}, 400
        accts[broker]["cash"] = round(cash - total, 2)
    else:
        accts[broker]["cash"] = round(cash + notional_base - fee_base, 2)
    accts[broker]["fees_paid"] = round(accts[broker].get("fees_paid", 0) + fee_base, 2)
    fills = accts[broker].setdefault("fills", [])
    fills.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "ticker": ticker, "side": side, "qty": qty, "price": price,
                  "price_currency": price_cur, "fx": round(fx, 6),
                  "notional_base": round(notional_base, 2), "fee": fee_base,
                  "thesis": p.get("thesis")})
    accts[broker]["fills"] = fills[-200:]
    save_accounts(accts)
    # close the approval loop
    thesis = p.get("thesis")
    if thesis:
        appr = load_approvals()
        rec = appr.get(os.path.basename(thesis))
        if rec:
            rec["status"] = "executed"
            rec["executed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_approvals(appr)
    return {"ok": True, "broker": broker, "cash": accts[broker]["cash"],
            "fee": fee_base, "fx": round(fx, 6), "base": base,
            "notional_base": round(notional_base, 2)}, 200


# --------------------------------------------------------------- models --
MODELS_FILE = BASE_DIR / "models.json"
DEFAULT_MODELS = {
    "jarvis": "inherit",
    "agents": {},
    "local": {
        "enabled": False,
        "endpoint": "http://127.0.0.1:4000",
        "models": [],
        "note": ("To use a local LLM: run it (e.g. Ollama), put a "
                 "LiteLLM/OpenAI-compat proxy at `endpoint`, list its model "
                 "names in `models`, set enabled=true, and set "
                 "ANTHROPIC_BASE_URL to the endpoint in the service env. "
                 "Local model names then appear in every agent's selector."),
    },
}
ANTHROPIC_CHOICES = ["inherit", "opus", "sonnet", "haiku"]


def load_models():
    with acct_lock:
        if not MODELS_FILE.is_file():
            MODELS_FILE.write_text(json.dumps(DEFAULT_MODELS, indent=1))
        try:
            return json.loads(MODELS_FILE.read_text())
        except ValueError:
            return json.loads(json.dumps(DEFAULT_MODELS))


def save_models(d):
    with acct_lock:
        MODELS_FILE.write_text(json.dumps(d, indent=1))


def model_options():
    cfg = load_models()
    opts = list(ANTHROPIC_CHOICES)
    if cfg.get("local", {}).get("enabled"):
        opts += [f"local:{m}" for m in cfg["local"].get("models", [])]
    return opts


def set_agent_model(agent, model):
    if model not in model_options():
        return {"error": f"unknown model {model!r}",
                "options": model_options()}, 400
    cfg = load_models()
    if agent == "jarvis":
        cfg["jarvis"] = model
        save_models(cfg)
        return {"ok": True, "agent": "jarvis", "model": model,
                "note": "applies after: systemctl --user restart agent-jarvis "
                        "(ends his current conversation)"}, 200
    f = AGENT_DIR / f"{agent}.md"
    if not f.is_file():
        return {"error": f"unknown agent {agent!r}"}, 404
    text = f.read_text()
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return {"error": "agent file has no front-matter"}, 500
    fm = re.sub(r"^model:.*\n?", "", m.group(1), flags=re.M).rstrip()
    value = model.split("local:", 1)[-1] if model.startswith("local:") else model
    if model != "inherit":
        fm += f"\nmodel: {value}"
    f.write_text(text[:m.start(1)] + fm + text[m.end(1):])
    cfg.setdefault("agents", {})[agent] = model
    save_models(cfg)
    return {"ok": True, "agent": agent, "model": model,
            "note": "applies to the agent's next run"}, 200


# --------------------------------------------------------------- alerts --
DEFAULT_ALERTS = {
    "config": {"check_interval_min": 10, "default_stop_pct": 8.0,
               "re_alert_step_pct": 3.0, "max_alerts_per_ticker_per_day": 6,
               "stale_after_min": 25},
    "rules": [],       # {id,ticker,broker,type,value,note,enabled}
    "triggered": [],   # {ts,ticker,rule,price,why}
    "alert_state": {}, # ticker -> {date, count, last_alert_price}
}

# Live health of the price watcher — the safety net's own status light.
watcher_health = {"last_check": None, "last_ok": None, "checked": 0,
                  "degraded": [], "ok": True, "note": "not started"}


def load_alerts():
    with acct_lock:
        if not ALERTS_FILE.is_file():
            PORTFOLIO_DIR.mkdir(parents=True, exist_ok=True)
            ALERTS_FILE.write_text(json.dumps(DEFAULT_ALERTS, indent=1))
        try:
            return json.loads(ALERTS_FILE.read_text())
        except ValueError:
            return json.loads(json.dumps(DEFAULT_ALERTS))


def save_alerts(data):
    with acct_lock:
        ALERTS_FILE.write_text(json.dumps(data, indent=1))


def alerts_action(payload):
    data = load_alerts()
    act = payload.get("action")
    if act == "add":
        rule = {k: payload.get(k) for k in
                ("ticker", "broker", "type", "value", "note")}
        if not rule["ticker"] or rule["type"] not in \
                ("below_price", "above_price", "drop_pct_from_entry"):
            return {"error": "need ticker and a valid type "
                             "(below_price/above_price/drop_pct_from_entry)"}, 400
        try:
            rule["value"] = float(rule["value"])
        except (TypeError, ValueError):
            return {"error": "bad value"}, 400
        rule["ticker"] = rule["ticker"].upper()
        rule["id"] = f"r{int(time.time())}"
        rule["enabled"] = True
        data["rules"].append(rule)
    elif act == "delete":
        data["rules"] = [r for r in data["rules"]
                         if r.get("id") != payload.get("id")]
    elif act == "toggle":
        for r in data["rules"]:
            if r.get("id") == payload.get("id"):
                r["enabled"] = not r.get("enabled", True)
    else:
        return {"error": "action must be add/delete/toggle"}, 400
    save_alerts(data)
    return {"ok": True, "rules": data["rules"]}, 200


def ask_jarvis_async(text):
    # Fire-and-forget: Jarvis queues and runs the turn independently of this
    # connection (the worker survives the client disconnecting), so we don't
    # hold the socket for the whole run — a short timeout avoids thread pileup
    # when several alerts/approvals land while Jarvis is busy.
    def go():
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:7788/ask",
                data=json.dumps({"text": text}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read(1)  # confirm it was accepted, then let it run detached
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


def open_positions_from_ledger():
    f = PORTFOLIO_DIR / "ledger.json"
    out = []
    try:
        d = json.loads(f.read_text())
        for venue, v in d.get("venues", {}).items():
            if v.get("available"):
                for p in v.get("positions", []):
                    p = dict(p)
                    p["broker"] = venue
                    out.append(p)
    except Exception:
        pass
    return out


def watcher_loop():
    """Deterministic position watcher: quotes vs alert rules, no LLM cost.
    On a breach it records the trigger and asks Jarvis (throttled) to
    evaluate a sell — which lands as a pending-approval thesis.
    Also runs the approval reconciliation sweep each cycle."""
    while True:
        try:
            reconcile_approvals()
        except Exception:
            pass
        try:
            data = load_alerts()
            cfg = data.get("config", {})
            state = data.setdefault("alert_state", {})
            positions = open_positions_from_ledger()
            pos_by_ticker = {p["ticker"].upper(): p for p in positions}
            rules = list(data.get("rules", []))
            covered = {r["ticker"] for r in rules
                       if r.get("type") == "drop_pct_from_entry"}
            for t, p in pos_by_ticker.items():
                if t not in covered:
                    rules.append({"id": f"auto-{t}", "ticker": t,
                                  "broker": p.get("broker"),
                                  "type": "drop_pct_from_entry",
                                  "value": cfg.get("default_stop_pct", 8.0),
                                  "note": "auto default stop", "enabled": True})
            today = time.strftime("%Y-%m-%d", time.gmtime())
            step = cfg.get("re_alert_step_pct", 3.0)
            cap = cfg.get("max_alerts_per_ticker_per_day", 6)
            fired = False
            degraded = []  # positions whose stop we could NOT check this cycle
            checked = 0
            watched = {r["ticker"].upper() for r in rules if r.get("enabled", True)}
            for r in rules:
                if not r.get("enabled", True):
                    continue
                t = r["ticker"].upper()
                try:
                    chart = yahoo_chart(t, "5d", "1d")
                    price = chart["meta"].get("regularMarketPrice")
                except Exception:
                    price = None
                if price is None:
                    # a position we can't price = the safety net is blind for it
                    if t in pos_by_ticker:
                        degraded.append(t)
                    continue
                checked += 1
                hit, why = False, ""
                if r["type"] == "below_price" and price <= r["value"]:
                    hit, why = True, f"price {price} <= {r['value']}"
                elif r["type"] == "above_price" and price >= r["value"]:
                    hit, why = True, f"price {price} >= {r['value']} (target)"
                elif r["type"] == "drop_pct_from_entry":
                    p = pos_by_ticker.get(t)
                    if p and p.get("avg_entry"):
                        drop = (p["avg_entry"] - price) / p["avg_entry"] * 100
                        if drop >= r["value"]:
                            hit, why = True, (f"down {drop:.1f}% from entry "
                                              f"{p['avg_entry']} (limit {r['value']}%)")
                if not hit:
                    continue
                # escalating re-alert: fire on first breach, then again only
                # when price falls a further `step` % below the last alert —
                # so a worsening position keeps nudging, up to the daily cap.
                st = state.get(t)
                if not st or st.get("date") != today:
                    st = {"date": today, "count": 0, "last_alert_price": None}
                if st["count"] >= cap:
                    state[t] = st
                    continue
                last = st.get("last_alert_price")
                worsened = last is None or price <= last * (1 - step / 100)
                if not worsened:
                    state[t] = st
                    continue
                st["count"] += 1
                st["last_alert_price"] = price
                state[t] = st
                data["triggered"].append(
                    {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "ticker": t, "rule": f"{r['type']}={r['value']}",
                     "price": price, "why": why})
                data["triggered"] = data["triggered"][-100:]
                fired = True
                ask_jarvis_async(
                    f"PRICE ALERT (autonomous — Richard is not in this chat): "
                    f"{t} triggered {r['type']}={r['value']} ({why}); this is "
                    f"alert #{st['count']} today. Evaluate exit vs hold: read "
                    f"the position's thesis and current state (use "
                    f"technical-analyst / news-analyst if useful). If an exit "
                    f"is warranted, write a SELL thesis with approved: pending "
                    f"for Richard to decide on the dashboard. Do NOT execute.")
            if fired or state:
                save_alerts(data)
            # update the safety-net health light
            now = time.time()
            watcher_health.update(
                last_check=now, checked=checked, degraded=degraded,
                ok=(not degraded), positions=len(pos_by_ticker),
                note=("monitoring " + str(len(pos_by_ticker)) + " positions"
                      if not degraded else
                      "DEGRADED — cannot price: " + ", ".join(degraded)))
            if not degraded:
                watcher_health["last_ok"] = now
        except Exception as e:
            watcher_health.update(ok=False, note=f"watcher error: {e}",
                                  last_check=time.time())
        time.sleep(max(60, int(load_alerts().get("config", {})
                               .get("check_interval_min", 10)) * 60))


def alpaca_portfolio():
    key = os.environ.get("ALPACA_PAPER_KEY", "")
    secret = os.environ.get("ALPACA_PAPER_SECRET", "")
    if not key or not secret:
        return {"configured": False}
    hdrs = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    base = "https://paper-api.alpaca.markets/v2"
    try:
        def get(path):
            req = urllib.request.Request(base + path, headers=hdrs)
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        return {"configured": True, "account": get("/account"),
                "positions": get("/positions")}
    except Exception as e:
        return {"configured": True, "error": str(e)}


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

    def _html(self, filename):
        body = (BASE_DIR / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            self._html("home.html")
        elif url.path in ("/control", "/index.html"):
            self._html("index.html")
        elif url.path.startswith("/agent/"):
            name = url.path.split("/agent/", 1)[1].strip("/")
            known = {a["name"] for a in parse_agents()} | {"jarvis"}
            if name in known:
                self._html("agent.html")
            else:
                self._json({"error": f"unknown agent {name!r}"}, 404)
        elif url.path == "/api/mcp-status":
            self._json(mcp_status())
        elif url.path == "/markets":
            self._html("markets.html")
        elif url.path == "/api/exchanges":
            self._json({"exchanges": [{"code": c, "name": e["name"],
                                       "cur": e["cur"]}
                                      for c, e in EXCHANGES.items()]})
        elif url.path == "/api/exchange":
            code = parse_qs(url.query).get("code", [""])[0]
            e = EXCHANGES.get(code)
            if not e:
                return self._json({"error": "unknown exchange"}, 404)
            self._json({"code": code, "name": e["name"], "cur": e["cur"],
                        "symbols": [{"symbol": s, "name": n}
                                    for s, n in e["symbols"]]})
        elif url.path == "/api/exchange-full":
            q = parse_qs(url.query)
            try:
                self._json(screener_page(
                    q.get("code", [""])[0],
                    q.get("sort", ["marketcap"])[0],
                    q.get("dir", ["desc"])[0],
                    int(q.get("offset", ["0"])[0]),
                    int(q.get("size", ["100"])[0])))
            except Exception as e:
                self._json({"error": f"screener unavailable: {e}"}, 502)
        elif url.path == "/api/spark":
            syms = [s for s in parse_qs(url.query).get("symbols", [""])[0]
                    .split(",") if VALID_SYMBOL.match(s)][:40]
            if not syms:
                return self._json({"error": "no symbols"}, 400)
            try:
                self._json(yahoo_spark(syms))
            except Exception as e:
                self._json({"error": f"spark unavailable: {e}"}, 502)
        elif url.path == "/api/search":
            q = parse_qs(url.query).get("q", [""])[0].strip()
            if not q:
                return self._json({"results": []})
            try:
                self._json({"results": yahoo_search(q)})
            except Exception as e:
                self._json({"error": str(e)}, 502)
        elif url.path == "/api/models":
            self._json({"config": load_models(), "options": model_options()})
        elif url.path == "/api/fx":
            q = parse_qs(url.query)
            frm = q.get("from", ["USD"])[0]
            to = q.get("to", ["USD"])[0]
            self._json({"from": frm, "to": to, "rate": fx_rate(frm, to)})
        elif url.path == "/api/accounts":
            accts = load_accounts()
            q = parse_qs(url.query)
            notional = q.get("notional", [None])[0]
            if notional:
                try:
                    n = float(notional)
                    for b in accts:
                        accts[b]["est_fee"] = estimate_fee(b, n)
                except ValueError:
                    pass
            self._json(accts)
        elif url.path == "/api/alerts":
            self._json(load_alerts())
        elif url.path == "/api/watcher-health":
            h = dict(watcher_health)
            cfg = load_alerts().get("config", {})
            stale_after = cfg.get("stale_after_min", 25) * 60
            if h.get("last_check"):
                age = time.time() - h["last_check"]
                h["age_sec"] = round(age)
                h["stale"] = age > stale_after
                if h["stale"]:
                    h["ok"] = False
                    h["note"] = f"STALE — last checked {round(age/60)} min ago"
            else:
                h["stale"] = True
            self._json(h)
        elif url.path == "/api/approvals":
            self._json({"approvals": load_approvals(),
                        "stuck": [f for f, r in load_approvals().items()
                                  if r.get("flagged") and
                                  r.get("status") != "executed"]})
        elif url.path == "/api/agent-reports":
            agent = parse_qs(url.query).get("agent", [""])[0]
            self._json({"agent": agent, "reports": agent_reports(agent)})
        elif url.path == "/trading":
            body = (BASE_DIR / "trading.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/api/agents":
            self._json({"agents": agent_state(), "claude": CLAUDE_BIN})
        elif url.path == "/api/chart":
            q = parse_qs(url.query)
            symbol = q.get("symbol", [""])[0].strip()
            if not VALID_SYMBOL.match(symbol):
                return self._json({"error": "bad symbol"}, 400)
            try:
                self._json(yahoo_chart(
                    symbol.upper(),
                    q.get("range", ["6mo"])[0],
                    q.get("interval", ["1d"])[0]))
            except urllib.error.HTTPError as e:
                self._json({"error": f"symbol not found ({e.code})"}, 404)
            except Exception as e:
                self._json({"error": f"market data unavailable: {e}"}, 502)
        elif url.path == "/api/analysis":
            ticker = parse_qs(url.query).get("ticker", [""])[0].strip()
            if not VALID_SYMBOL.match(ticker):
                return self._json({"error": "bad ticker"}, 400)
            self._json({"ticker": ticker.upper(),
                        "reports": read_analysis(ticker)})
        elif url.path == "/api/analysis-tickers":
            self._json({"tickers": list_analysis_tickers()})
        elif url.path == "/api/theses":
            self._json({"theses": read_theses()})
        elif url.path == "/api/portfolio":
            self._json(alpaca_portfolio())
        elif url.path == "/api/ledger":
            f = HOME / "Documents/trading/portfolio/ledger.json"
            if f.is_file():
                try:
                    self._json(json.loads(f.read_text()))
                except ValueError:
                    self._json({"error": "ledger.json is not valid JSON"}, 500)
            else:
                self._json({"error": "no ledger yet",
                            "hint": "run the portfolio-tracker agent"}, 404)
        elif url.path == "/portfolio":
            body = (BASE_DIR / "portfolio.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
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
        if self.path == "/api/thesis-action":
            body, code = thesis_action(payload.get("file", ""),
                                       payload.get("action", ""),
                                       payload.get("size_usd"))
            return self._json(body, code)
        if self.path == "/api/account-action":
            body, code = account_action(payload.get("broker", ""),
                                        payload.get("action", ""),
                                        payload.get("amount"))
            return self._json(body, code)
        if self.path == "/api/execute-fill":
            body, code = execute_fill(payload)
            return self._json(body, code)
        if self.path == "/api/alerts-action":
            body, code = alerts_action(payload)
            return self._json(body, code)
        if self.path == "/api/verify-approval":
            body, code = verify_approval(payload.get("file", ""),
                                         payload.get("token", ""))
            return self._json(body, code)
        if self.path == "/api/agent-model":
            body, code = set_agent_model(payload.get("agent", ""),
                                         payload.get("model", ""))
            return self._json(body, code)
        if self.path == "/api/pipeline":
            sym = (payload.get("symbol") or "").strip().upper()
            name = payload.get("name") or sym
            if not VALID_SYMBOL.match(sym):
                return self._json({"error": "bad symbol"}, 400)
            ask_jarvis_async(
                f"Richard sent {sym} ({name}) from the Markets dashboard — "
                f"run the full analysis pipeline on it (analysts in parallel, "
                f"then bull, then bear, then your verdict thesis with "
                f"approved: pending; suggest saxo as broker for non-US "
                f"listings). Autonomous: he will review on the dashboard.")
            return self._json({"ok": True, "symbol": sym,
                               "note": "pipeline dispatched to Jarvis"})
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
    load_accounts()  # create the accounts book on first start
    threading.Thread(target=watcher_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Agent dashboard on http://127.0.0.1:{PORT}  (claude: {CLAUDE_BIN})")
    server.serve_forever()
