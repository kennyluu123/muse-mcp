# Muse MCP

## Overview

Talk to an MCP server over streamable HTTP with the official `mcp` Python
SDK — list tools, call tools, and keep a persistent session alive so repeat
calls stay fast.

**Core principle:** the session is the expensive part. Initializing a new
MCP session costs ~5 s (Python startup + initialize); a persistent daemon
holding one session open answers in ~0.7 s. Use the one-shot client for
ad-hoc checks and the daemon for repeated work.

**Project folder:** the repo root (contains `src/`, `scripts/`, `systemd/`).
Never edit the installed systemd unit by hand — change the template and
re-run `install`.

## When to Use

- The user asks to list tools or call a tool on an MCP server
- The user asks to keep an MCP session alive / make repeat calls fast
- The user asks to install, check, restart, or remove the MCP daemon service
- The user asks about an MCP server's tools, health, or reachability

**Do not use for:** a task that has its own connector or skill (Gmail,
Calendar, GitHub, etc. — use those), or a one-off web search.

## Configuration

Environment variables (also set by the systemd unit at install time):

- `MCP_SERVER_URL` — the MCP stream endpoint (required)
- `MCP_API_KEY` / `MCP_BEARER_TOKEN` — bearer token for the server
- `MCP_KEY_FILE` — file with one `MCP_API_KEY=...` line
  (default `~/.config/muse-mcp/.env`, must be `600` for direct use;
  the service install sets it to `640` group `muse-mcp`)
- `MCP_RUN_DIR` — socket + log location (default `<repo>/run`)
- `MCP_TUNNEL_PROXY` — tunnel proxy for Tailscale hosts on sandboxed VMs

The key file is only loaded for the configured server (`MCP_SERVER_URL`) —
pointing the client at any other URL never sends that key.

## Workflow — One-shot client

```bash
.venv/bin/python src/mcp_client.py list [url]
.venv/bin/python src/mcp_client.py call <tool> '<json args>' [url]
```

- `url` defaults to `MCP_SERVER_URL`; without either, the client errors out.
- Auth: `MCP_BEARER_TOKEN` / `MCP_API_KEY` env, or the key file.
- Prefer read-only tools for probing (health / status / list). Do not call
  tools that write, delete, send, or change state unless the user asked for
  that exact action.

## Workflow — Persistent daemon

Install once (needs root; the service starts at boot):

```bash
sudo scripts/muse-mcp-util.sh install "$MCP_SERVER_URL" [key-file] [tunnel-proxy]
```

Then use the daemon for every call:

```bash
scripts/muse-mcp-util.sh list
scripts/muse-mcp-util.sh call <tool> '<json args>'
scripts/muse-mcp-util.sh test        # timed smoke test via the daemon
scripts/muse-mcp-util.sh status      # service + daemon status
scripts/muse-mcp-util.sh logs [-f]
scripts/muse-mcp-util.sh restart
scripts/muse-mcp-util.sh doctor      # service + socket + daemon + endpoint
scripts/muse-mcp-util.sh uninstall   # stop, disable, remove the unit
```

Direct CLI (stdlib only, no venv needed):

```bash
python3 src/mcp_call.py list
python3 src/mcp_call.py status
python3 src/mcp_call.py <tool> '<json args>'
```

The daemon serves JSON-lines over `<repo>/run/mcp.sock`:
`{"id", "tool", "arguments"}` / `{"id", "list": true}` /
`{"id", "status": true}` → `{"id", "result", "correlation_id"}` or
`{"id", "error", "correlation_id"}`. Requests may carry
`correlation_id` (generated if absent); logs are structured JSON
with that id. It pings the session every 30 s and reconnects with
backoff (2 s doubling, capped at 60 s, one retry per call).
Requests are capped at 1 MiB, replies at 10 MiB.

## Tests and hardening

- Run the suite before reporting success:
  `.venv/bin/python -m pytest tests/ -q` and
  `.venv/bin/python -m ruff check src/ tests/`. CI runs both on
  push / pull request. New behaviour needs a failing test first.
- The service runs as the dedicated user `muse-mcp` (created by
  `install`), hardened (`NoNewPrivileges`, `PrivateTmp`,
  `ProtectSystem=strict`, `ProtectHome=read-only`,
  `MemoryMax=512M`, `CPUQuota=50%`). Never edit the installed unit
  by hand — change the template and re-run `install`.
- Full security review: `SECURITY.md` in the repo root.

## Safety rules

- Never print, log, or paste the API key. Never write it into the repo,
  a script, or a log. The daemon scrubs it from log lines; keep it that way.
- The key file must be `0600` for direct use. When the daemon runs as
  the service user `muse-mcp`, `0600` or `0640` group `muse-mcp` is
  accepted; `0640` with any other group, and every other mode, is
  rejected. The one-shot client never accepts `0640`. Never commit
  `run/` or `.venv/` (git-ignored).
- Verify the daemon is the only instance running before starting another:
  `pgrep -af "mcp_daemon.py"` should show exactly one process.
- After any restructure, update the systemd unit (`ExecStart`,
  `WorkingDirectory`) and restart the service, then verify with
  `muse-mcp-util.sh test` before reporting success.
- SDK 2.3.0 gotchas: it uses `httpx2`, not `httpx`;
  `streamable_http_client` yields two values `(read, write)`;
  `CallToolResult` uses `is_error` (snake_case, not `isError`).
