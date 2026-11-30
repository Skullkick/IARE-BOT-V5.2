# IARE-BOT Setup, Deployment & Autonomous Operations Guide

This guide explains how to set up **IARE-BOT** from scratch after cloning the repository — including the Telegram bot, PostgreSQL, credential encryption, the decoupled MCP server, the autonomous triage monitor, and the `/autofix` emergency self-heal system.

---

## 1. Prerequisites

- **Python 3.10+** (recommended: [`uv`](https://docs.astral.sh/uv/) for dependency management)
- **PostgreSQL** database (local or hosted, e.g., Coolify PostgreSQL / Neon / Supabase)
- **Telegram Bot Credentials:**
  - `BOT_TOKEN` from `@BotFather`
  - `API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org)
- **Optional (for remote MCP & autonomous triage):**
  - A VPS/Docker host (e.g. Coolify)
  - Tailscale (or private HTTPS reverse proxy) between your workstation and server
  - Antigravity IDE (for scheduled triage sidecar & `/autofix` listener)

---

## 2. Clone & Environment Configuration

```bash
git clone https://github.com/Skullkick/IARE-BOT-V5.2.git
cd IARE-BOT-V5.2
```

Create a `.env` file in the project root:

```env
# Telegram Bot
BOT_TOKEN=your_telegram_bot_token
API_ID=12345678
API_HASH=your_telegram_api_hash

# PostgreSQL
DATABASE_URL=postgresql://user:password@host:5432/dbname

# Fernet Symmetric Encryption (generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
ENCRYPTION_KEY=your_base64_fernet_key

# MCP Server (SSE over HTTP)
ENABLE_MCP_SERVER=true
MCP_TRANSPORT=sse
MCP_HOST=0.0.0.0
MCP_PORT=3000
MCP_PASSWORD=choose_a_strong_password
```

> **Important:** Never commit `.env`, `BOT_TOKEN`, `DATABASE_URL`, or `ENCRYPTION_KEY` to Git. Keep `ENCRYPTION_KEY` backed up safely — losing it prevents decrypting stored student passwords.

---

## 3. Running Locally

Using `uv`:

```bash
uv run --with-requirements requirements.txt python main.py
```

Or with a standard virtual environment:

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

On startup, `main.py`:
1. Starts the async HTTP healthcheck server (on `PORT`, if set).
2. Initializes local SQLite tables and syncs data from PostgreSQL (`sync_databases`).
3. Starts the background scheduled-announcements loop (checks every 30s).
4. Launches `iare_mcp_server.py` as a subprocess if `ENABLE_MCP_SERVER=true`.

### Running Tests

```bash
pytest -q
```

---

## 4. Docker / Coolify Deployment

The included `Dockerfile` builds the bot + MCP server container:

1. Point Coolify to your repository and branch.
2. Set all `.env` variables in Coolify's Environment Variables panel (`PORT=3000`, `MCP_PORT=3000`, `ENABLE_MCP_SERVER=true`, `MCP_TRANSPORT=sse`, `MCP_PASSWORD=...`, `ENCRYPTION_KEY=...`, `DATABASE_URL=...`).
3. **Recommended Persistent Storage:** Mount a Coolify Persistent Volume (e.g., `/app/data`) so error logs (`bot_errors.log`) and local runtime files survive container redeploys.
4. Deploy. Healthcheck endpoints (`/`, `/health`, `/healthz`, `/ping`) return `200 OK`.

---

## 5. Connecting the Remote MCP Server (Antigravity / MCP Clients)

Because the MCP server runs inside the bot container over SSE (`http://<server-ip-or-domain>/sse`) with Bearer token auth (`MCP_PASSWORD`), connect local stdio MCP clients using an auto-reconnecting stdio-to-SSE bridge (`iare_mcp_bridge.py`).

1. Create a lightweight venv for the bridge:
   ```bash
   python -m venv ~/.gemini/config/.iare-mcp-venv
   ~/.gemini/config/.iare-mcp-venv/Scripts/pip install mcp anyio
   ```
2. Place `iare_mcp_bridge.py` in `~/.gemini/config/iare_mcp_bridge.py` (with `sse_read_timeout=86400.0` and auto-reconnect on SSE stream drops).
3. Register it in `mcp_config.json`:
   ```json
   {
     "mcpServers": {
       "iare-bot": {
         "command": "C:\\Users\\<you>\\.gemini\\config\\.iare-mcp-venv\\Scripts\\python.exe",
         "args": ["C:\\Users\\<you>\\.gemini\\config\\iare_mcp_bridge.py"],
         "env": {
           "IARE_MCP_URL": "http://<tailscale-or-server-ip>/sse",
           "IARE_MCP_HOST_HEADER": "<your-coolify-domain>",
           "IARE_MCP_PASSWORD": "<your-MCP_PASSWORD>"
         }
       }
     }
   }
   ```

---

## 6. Autonomous Triage & Emergency `/autofix` Setup

### A. Scheduled Triage Monitor (Every 15 Minutes)
Configure an Antigravity sidecar (`~/.gemini/config/sidecars/iare-bot-triage/sidecar.json`) using `"builtin": "schedule"` and `"*/15 * * * *"` that:
1. Reads `iare_triage_state.json` (`seen_report_ids`, `seen_errors`).
2. Calls `get_pending_reports`, `read_recent_errors`, and `check_portal_status` via `iare-bot` MCP.
3. Auto-replies via `send_reply` **only** to deterministic bot/portal questions, and escalates complex reports or new `bot_errors.log` tracebacks to `admins` via `broadcast_announcement`.

### B. Emergency `/autofix` Button & Poller
Admins can trigger an autonomous code-fix run directly from Telegram via `/autofix` or the **`EMERGENCY AUTO-FIX`** button in the Admin Dashboard:
1. The bot posts to `POST /autofix/trigger` on `iare_mcp_server.py` (authenticated with `MCP_PASSWORD`).
2. On your workstation, `iare_autofix_listener.py` (auto-started on logon) polls `GET /autofix/poll` over Tailscale every 5 seconds.
3. When a job is received, it spawns `agentapi.bat new-conversation` to diagnose `bot_errors.log`, patch the bug, run `pytest`, and **only if all tests pass**, commit, push, redeploy Coolify, and notify `admins` in Telegram.
