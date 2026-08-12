# claude_agents

Richard's personal agent system: a Jarvis orchestrator that runs a multi-agent
paper-trading desk (analyst pipeline → bull/bear debate → arbitrated verdict →
human approval → paper execution → portfolio tracking), plus a suite of local
dashboards. All trading is paper/simulation only; nothing executes without
Richard's explicit approval.

## Layout
- `agents/` — Claude Code subagent definitions (install to `~/.claude/agents/`).
  Trading desk: trading-researcher (screener), fundamental/technical/news
  analysts, bull/bear researchers (debate), trading-executor (paper venues),
  portfolio-tracker (book of record). Plus job-hunter, media-librarian.
- `agent-dashboard/` — install to `~/agent-dashboard/`:
  - `claire.py` — trading-desk orchestrator/arbitrator; persistent Claude
    Agent SDK session on http://127.0.0.1:7788.
  - `server.py` — dashboards + APIs on http://127.0.0.1:7787: Mission Control
    (`/`), Agent Control (`/control`), World Markets (`/markets`), Trading Desk
    (`/trading`), Portfolio (`/portfolio`), per-agent drill-down (`/agent/<name>`).
    Also market data, accounts book, price-alert watcher, approval gate.
  - `*.html` — the dashboard pages.
  - `*.env.example` — credential templates (copy to real `.env`, never commit).
- `mcp/saxo_mcp.py` — custom Saxo OpenAPI MCP server (SIM/paper only). Alpaca
  and moomoo MCP servers are installed from PyPI into `~/claude-sdk/.venv`.
- `systemd/` — user services + timers (install to `~/.config/systemd/user/`).

Bob (the personal master assistant), its Telegram bridge, and the local voice
daemon have moved to their own repo: [`bob`](https://github.com/richardwilkins999/bob).

## Not committed (see .gitignore)
Real credentials (`brokers.env`, `alpaca.env`, `telegram.env`), personal data
(theses, trade log, profile, resumes), and agent-generated runtime state
(ledger/accounts/alerts/models JSON). These live only on the machine.

## Restore
1. `cp agents/*.md ~/.claude/agents/`
2. `cp -r agent-dashboard ~/ && mkdir -p ~/mcp && cp mcp/*.py ~/mcp/`
3. `cp systemd/* ~/.config/systemd/user/ && systemctl --user daemon-reload`
4. Recreate the venv at `~/claude-sdk/.venv` with `claude-agent-sdk`,
   `alpaca-mcp-server`, `moomoo-api-mcp`.
5. Copy `*.env.example` to real `.env` files and fill in credentials.
6. `systemctl --user enable --now agent-dashboard agent-jarvis`

## Voice (local, hands-free)

`agent-dashboard/voiced.py` is a local voice daemon (systemd `agent-voice`):
mic → **Vosk** speech-to-text → wake-word routing → Bob/Claire → **Piper**
text-to-speech → speakers. Fully offline except the LLM calls. Say "Bob …" or
"Claire …"; the one you addressed stays the target until you name the other;
"stop" cuts off speech.

- Audio routes through **PipeWire** (ALSA `pipewire` device), so it follows
  whatever you set as the default speaker/mic. Connect a **Bluetooth** headset
  and it uses it automatically — `voice-bt scan` then `voice-bt <MAC>` pairs,
  sets it default, and restarts the daemon. Or pin a device in `voice.env`
  (`VOICE_MIC` / `VOICE_OUT`; e.g. `plughw:1,0` for the analog mic).
- STT model choice is **benchmarked, not assumed**: on telephone-quality
  (Bluetooth HFP/CVSD) audio, `medium.en` scored *worse* than `small.en` and was
  3x slower (4.7s vs 1.6s per utterance), so `small.en` is the default;
  `medium.en` is installed and one env var away (`VOICE_WHISPER=medium.en`).
  The residual errors are wake-word confusions ("Claire," heard as "There,"),
  which the fuzzy matcher handles: weak variants are honoured only in the
  leading position followed by a comma, so mid-sentence "there" never routes.
- STT is **faster-whisper** (`small.en`), far more accurate than the small Vosk
  model it replaced (Vosk heard "Claire" as "clear", breaking routing); Vosk
  remains as a fallback via `VOICE_STT=vosk`.
- The daemon buffers a **whole utterance** (dispatches after ~1.2 s of silence),
  **gates on wake words** (only speech addressed to Bob/Claire costs a turn,
  plus a 25 s follow-up window), **suppresses its own echo**, auto-calibrates the
  mic's noise floor, and **speaks replies sentence-by-sentence as they stream**.
- Models live in `~/voice/` (not in the repo, ~400MB): `whisper/`, `vosk-model/`,
  and `bob.onnx` / `claire.onnx` (Piper voices — en_GB alan / jenny). Reinstall
  with `pip install faster-whisper vosk piper-tts`; models re-download on first run.
- **Bluetooth speakerphone mic (e.g. JBL GO2):** Linux needs the HFP profile,
  which is off by default. `config/wireplumber/51-bluez-hfp.conf` (install to
  `~/.config/wireplumber/wireplumber.conf.d/`) enables the native HFP backend
  with **mSBC disabled** — mSBC's SCO transport fails on this adapter, CVSD
  works. Then `wpctl set-profile <device> headset-head-unit` exposes the mic.
  Note the Bluetooth trade-off: A2DP = great speaker, no mic; HFP = mic works
  but that speaker drops to telephone quality. The shipped `voice.env` therefore
  takes the **mic from the JBL** and sends **speech out to the monitor**.
- There's also a browser Voice Console at `/voice` (Web Speech API) for when
  you're at the screen — but the local daemon is the hands-free path.

## Testing

The suite lives in `agent-dashboard/tests/` and uses only the Python standard
library (`unittest`) — no pytest, no pip installs. Three layers:

| File | What it covers | Needs |
|---|---|---|
| `test_server.py` | Server logic in isolation: fee models, currency-aware `execute_fill` (FX conversion, cash debit/credit, insufficient-cash guard), the **approval-token gate** (mint → verify → duplicate-block → reject), account top-ups, price-alert CRUD, front-matter parsing, report stem-aliasing, model selection. | nothing — offline, network + Jarvis are stubbed, all file paths redirected to a temp dir (touches no real data) |
| `test_agents.py` | Every agent definition in `~/.claude/agents`: well-formed front-matter, correct model assignment, and **role safety invariants** — executor is paper-only + verifies the approval token + treats the stop-loss as primary + records fills via the server; screener may never write theses/approvals; analysts write signed reports to the right paths; bull reads analysts, bear rebuts bull; tracker is read-only with strict-JSON output; media-librarian never deletes. Also asserts the dashboard grants each pipeline agent the tools it needs (the bug that motivated the suite). | reads the real agent files |
| `test_live.py` | Smoke tests against the running services: every page route serves, API shapes are right, live FX is plausible, and the safety endpoints reject a spoofed approval and bad fills. Read-only — places no real trades. | auto-skips if the dashboard isn't running |

### Run

```sh
cd ~/agent-dashboard
./tests/run.sh          # all three layers (live auto-skips if services are down)
./tests/run.sh offline  # just the offline + agent tests
python3 -m unittest tests.test_server -v   # one layer, verbose
```

Run the suite after editing `server.py`, any agent definition, or before a
release. The offline layers need no services and finish in well under a second;
the safety-critical paths (money math and the approval gate) are covered there
so they can be checked anywhere, anytime.
