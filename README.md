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
  portfolio-tracker (book of record). Plus job-hunter, media-librarian,
  resume-writer.
- `agent-dashboard/` — install to `~/agent-dashboard/`:
  - `jarvis.py` — orchestrator/arbitrator; persistent Claude Agent SDK session
    on http://127.0.0.1:7788 (chat UI, CLI, Telegram share one conversation).
  - `server.py` — dashboards + APIs on http://127.0.0.1:7787: Mission Control
    (`/`), Agent Control (`/control`), World Markets (`/markets`), Trading Desk
    (`/trading`), Portfolio (`/portfolio`), per-agent drill-down (`/agent/<name>`).
    Also market data, accounts book, price-alert watcher, approval gate.
  - `*.html` — the dashboard pages.
  - `*.env.example` — credential templates (copy to real `.env`, never commit).
- `mcp/saxo_mcp.py` — custom Saxo OpenAPI MCP server (SIM/paper only). Alpaca
  and moomoo MCP servers are installed from PyPI into `~/claude-sdk/.venv`.
- `systemd/` — user services + timers (install to `~/.config/systemd/user/`).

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
