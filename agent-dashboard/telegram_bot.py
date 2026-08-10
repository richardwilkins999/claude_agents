#!/usr/bin/env python3
"""Telegram interface for Richard's agent dashboard.

Bridges a Telegram bot to the local dashboard API (http://127.0.0.1:7787):
/status, /run <agent> <task>, /stop <agent>, /last <agent>, plus push
notifications when a dispatched run finishes. Stdlib only.

Config via environment (see telegram.env):
  TELEGRAM_BOT_TOKEN  - bot token from @BotFather (required)
  TELEGRAM_CHAT_ID    - the one chat allowed to issue commands. If unset,
                        the bot replies to any message with that chat's id
                        and refuses commands until it is configured.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DASH = "http://127.0.0.1:7787"
JARVIS = "http://127.0.0.1:7788"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
API = f"https://api.telegram.org/bot{TOKEN}"

HELP = (
    "Talk to me in plain text and Jarvis (the orchestrator) handles it — "
    "planning, delegating to the agents, reporting back.\n\n"
    "Direct commands:\n"
    "/status - all agents, state and last run\n"
    "/run <agent> <task> - dispatch to one agent directly\n"
    "/stop <agent> - stop a running task\n"
    "/last <agent> - full result of the last run\n"
    "/reset - fresh Jarvis conversation\n"
    "\nAgents: job-hunter, media-librarian, trading-researcher, "
    "trading-executor, resume-writer"
)


def tg(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=70) as r:
        return json.load(r)


def send(chat, text):
    text = text or "(empty)"
    for i in range(0, len(text), 3900):
        try:
            tg("sendMessage", chat_id=chat, text=text[i:i + 3900])
        except Exception as e:
            print(f"sendMessage failed: {e}", flush=True)


def dash(path, payload=None):
    if payload is None:
        req = urllib.request.Request(DASH + path)
    else:
        req = urllib.request.Request(
            DASH + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:
            return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": f"dashboard unreachable: {e}"}


def ago(ts):
    if not ts:
        return "never"
    m = int((time.time() - ts) // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m}m ago"
    if m < 60 * 24:
        return f"{m // 60}h ago"
    return f"{m // (60 * 24)}d ago"


def fmt_status():
    data = dash("/api/agents")
    if "error" in data:
        return f"Error: {data['error']}"
    lines = []
    for a in data.get("agents", []):
        line = f"{a['emoji']} {a['name']}: {a['status']}"
        if a["status"] == "running" and a.get("task"):
            line += f"\n    task: {a['task'][:100]}"
        last = a.get("lastRun")
        if last:
            outcome = "ok" if last.get("ok") else "FAILED"
            line += (f"\n    last run: {outcome}, {ago(last.get('finished'))}"
                     f" ({last.get('duration', '?')}s")
            if last.get("cost") is not None:
                line += f", ${last['cost']:.2f}"
            line += ")"
        lines.append(line)
    return "\n".join(lines) or "no agents found"


def fmt_last(agent):
    data = dash("/api/agents")
    if "error" in data:
        return f"Error: {data['error']}"
    for a in data.get("agents", []):
        if a["name"] == agent:
            last = a.get("lastRun")
            if not last:
                return f"{agent} has no completed runs yet"
            head = (f"{agent} last run ({'ok' if last.get('ok') else 'FAILED'}, "
                    f"{ago(last.get('finished'))}):\ntask: {last.get('task')}\n\n")
            return head + (last.get("result") or "(no result text)")
    return f"unknown agent {agent!r}"


def ask_jarvis(chat, text, path="/ask"):
    """Stream a Jarvis conversation turn, forwarding replies to the chat."""
    req = urllib.request.Request(
        JARVIS + path, data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                ev = json.loads(line)
                kind, body = ev.get("kind"), ev.get("text", "")
                if kind == "text" and body:
                    send(chat, body)
                elif kind == "done":
                    if body:
                        msg = body
                        if ev.get("cost") is not None:
                            msg += f"\n(cost ${ev['cost']:.2f})"
                        send(chat, msg)
                elif kind == "error":
                    send(chat, f"❌ Jarvis: {body or 'error'}")
    except Exception as e:
        send(chat, f"❌ Jarvis unreachable: {e} "
                   "(systemctl --user status agent-jarvis)")


def handle_command(text):
    parts = text.strip().split(None, 2)
    cmd = parts[0].split("@")[0].lower()
    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/status":
        return fmt_status()
    if cmd == "/last":
        if len(parts) < 2:
            return "usage: /last <agent>"
        return fmt_last(parts[1])
    if cmd == "/run":
        if len(parts) < 3:
            return "usage: /run <agent> <task>"
        agent, task = parts[1], parts[2]
        res = dash("/api/run", {"agent": agent, "task": task})
        if res.get("ok"):
            return f"dispatched to {agent}: {task}"
        return f"could not dispatch: {res.get('message') or res.get('error')}"
    if cmd == "/stop":
        if len(parts) < 2:
            return "usage: /stop <agent>"
        res = dash("/api/stop", {"agent": parts[1]})
        return (f"stop requested for {parts[1]}" if res.get("ok")
                else f"could not stop: {res.get('message') or res.get('error')}")
    return f"unknown command. {HELP}"


def events_thread():
    """Forward run start/finish events from the dashboard SSE feed."""
    while True:
        try:
            with urllib.request.urlopen(DASH + "/api/events", timeout=90) as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    kind = ev.get("kind")
                    if kind == "done":
                        msg = f"✅ {ev.get('agent')} finished:\n{ev.get('text', '')[:3500]}"
                        if ev.get("cost") is not None:
                            msg += f"\n(cost ${ev['cost']:.2f})"
                        send(CHAT_ID, msg)
                    elif kind == "error":
                        send(CHAT_ID, f"❌ {ev.get('agent')} failed:\n"
                                      f"{ev.get('text', '')[:3500]}")
                    elif kind == "status" and str(ev.get("text", "")).startswith(
                            "task dispatched"):
                        send(CHAT_ID, f"▶️ {ev.get('agent')}: {ev.get('text')}")
        except Exception:
            time.sleep(10)


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set; see telegram.env")
    me = tg("getMe")["result"]["username"]
    print(f"telegram bot @{me} up; dashboard {DASH}; "
          f"chat allowlist: {CHAT_ID or 'NOT SET'}", flush=True)
    if CHAT_ID:
        threading.Thread(target=events_thread, daemon=True).start()
    offset = 0
    while True:
        try:
            updates = tg("getUpdates", offset=offset, timeout=50,
                         allowed_updates='["message"]')
        except Exception as e:
            print(f"getUpdates failed: {e}", flush=True)
            time.sleep(10)
            continue
        for u in updates.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            chat = str((msg.get("chat") or {}).get("id", ""))
            text = msg.get("text", "")
            if not chat or not text:
                continue
            if not CHAT_ID or chat != CHAT_ID:
                send(chat,
                     f"This bot is locked to its owner. Your chat id is {chat}. "
                     "If that's you, Richard: set TELEGRAM_CHAT_ID in "
                     "~/agent-dashboard/telegram.env and restart the service "
                     "(systemctl --user restart agent-telegram).")
                continue
            if text.startswith("/"):
                cmd = text.split(None, 1)[0].split("@")[0].lower()
                if cmd == "/reset":
                    threading.Thread(target=ask_jarvis,
                                     args=(chat, "", "/reset"),
                                     daemon=True).start()
                else:
                    send(chat, handle_command(text))
            else:
                # Plain text goes to Jarvis; thread so long tasks don't
                # block the polling loop
                send(chat, "🤖 on it...")
                threading.Thread(target=ask_jarvis, args=(chat, text),
                                 daemon=True).start()


if __name__ == "__main__":
    main()
