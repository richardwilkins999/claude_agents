# claude_agents

Backup of Richard's Claude Code agent automation setup.

## Contents

- `agents/` — five custom agent definitions (install to `~/.claude/agents/`):
  - **job-hunter** — searches job boards in Chrome and drafts applications; always pauses for approval before submitting (needs an interactive session with the Claude in Chrome extension).
  - **media-librarian** — organizes `~/Music` and `~/Pictures`; never deletes, quarantines to `~/Media-Quarantine`.
  - **trading-researcher** — read-only market research; writes theses to `~/Documents/trading/theses/`.
  - **trading-executor** — places trades on the Alpaca **paper** account only (env vars `ALPACA_PAPER_KEY` / `ALPACA_PAPER_SECRET`, max 5% per position, bracket orders).
  - **resume-writer** — tailors resumes from the company template at `~/Documents/resume/`.
- `agent-dashboard/` — local monitoring/control dashboard (install to `~/agent-dashboard/`). Python 3.14 stdlib only, no Node. Serves http://127.0.0.1:7787 with per-agent status, live SSE activity feed, and headless task dispatch via `claude -p`.
- `systemd/agent-dashboard.service` — user service (install to `~/.config/systemd/user/`, then `systemctl --user enable --now agent-dashboard`).

## Not in this repo (by design)

Personal data stays local: job-search profile, application logs, trade logs and theses, run history, and resume files. See `.gitignore`.
