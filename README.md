# Muse MCP

[![CI](https://github.com/kennyluu123/muse-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kennyluu123/muse-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A small toolkit for talking to a [Model Context Protocol (MCP)](https://modelcontextprotocol.io/)
server over streamable HTTP, using the official `mcp` Python SDK.

It has two ways to call tools:

- **One-shot client** (`src/mcp_client.py`) — connect, list or call, exit.
  Simple, but every call pays Python startup + MCP initialize (~5 s).
- **Persistent daemon** (`src/mcp_daemon.py`) — connects once, holds the
  session open, and serves tool calls over a Unix socket. Repeat calls take
  ~0.7 s instead of ~5 s. Managed as a systemd service that starts at boot.

## Layout

```
muse-mcp/
├── README.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── SECURITY.md
├── LICENSE
├── pyproject.toml        package metadata, pinned mcp==2.3.0, entry points
├── requirements.txt      same pin as pyproject.toml
├── tests/                pytest suite (see Tests below)
├── .github/workflows/ci.yml   pytest + ruff on push / pull request
├── src/
│   ├── mcp_client.py    one-shot client: list / call
│   ├── mcp_daemon.py    persistent session daemon (Unix socket, JSON-lines)
│   └── mcp_call.py      thin CLI that talks to the daemon
├── scripts/
│   └── muse-mcp-util.sh manage the daemon: install / status / logs / test / call
├── systemd/
│   └── muse-mcp.service systemd unit template (used by the install command)
└── skill/
    └── muse-mcp/        agent skill: SKILL.md + skill.yaml
```

## Tests

```bash
.venv/bin/python -m pip install pytest pytest-asyncio ruff
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m ruff check src/ tests/
.venv/bin/python -m ruff format --check src/ tests/
```

Tests cover the one-shot client, daemon lifecycle (with fake MCP
sessions, no live server needed), reconnect/backoff, Unix-socket
handling, secret handling, and request/response bounds. CI runs the
same commands on every push and pull request.

## Packaging and releases

- Python `>= 3.12`, `mcp` pinned exactly to `2.3.0` in both
  `pyproject.toml` and `requirements.txt`. Bump the SDK only after the
  full test suite passes on the new version, in the same change.
- Console entry points (after `pip install .`): `muse-mcp-client`,
  `muse-mcp-call`, `muse-mcp-daemon`.
- Version: `0.1.0` in `pyproject.toml`, following
  [Semantic Versioning](https://semver.org/). Releases are tagged
  `vX.Y.Z` on `main`; changes are listed in `CHANGELOG.md`.
  Bug fixes land on `main` first; see `CONTRIBUTING.md`.
- License: MIT (`LICENSE`).

## Quickstart

```bash
git clone https://github.com/<you>/muse-mcp.git
cd muse-mcp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Configure the server (see [Configuration](#configuration)):

```bash
export MCP_SERVER_URL="https://your-mcp-server.example/mcp"
# if the server needs auth:
export MCP_API_KEY="your-api-key"
```

## One-shot client

```bash
.venv/bin/python src/mcp_client.py list
.venv/bin/python src/mcp_client.py list https://another-server.example/mcp
.venv/bin/python src/mcp_client.py call get_health '{}'
.venv/bin/python src/mcp_client.py call analyze_data '{"dataSource":"test"}' https://another-server.example/mcp
```

## Persistent daemon

Install it as a systemd service (needs root; starts automatically at boot):

```bash
sudo scripts/muse-mcp-util.sh install "$MCP_SERVER_URL"
# with an explicit key file and tunnel proxy:
sudo scripts/muse-mcp-util.sh install "$MCP_SERVER_URL" ~/.config/muse-mcp/.env http://proxy:3130
```

Install creates the dedicated system user `muse-mcp` (no login) and runs
the daemon as that user, hardened (`NoNewPrivileges`, `PrivateTmp`,
`ProtectSystem=strict`, `ProtectHome=read-only`, `MemoryMax=512M`,
`CPUQuota=50%`). On a normal machine the repo `run/` directory and the
key file are group-owned by `muse-mcp` (key file `0640`); on VMs where
those files are host-owned and `chown` is not permitted, install falls
back to `/var/lib/muse-mcp/run` and a `0600` copy of the key at
`/etc/muse-mcp/key.env` (the original key file is left untouched —
rotate the key in both places if you rotate it).

Then call tools through the daemon — no per-call startup cost:

```bash
scripts/muse-mcp-util.sh list
scripts/muse-mcp-util.sh test        # timed smoke test via the daemon
scripts/muse-mcp-util.sh call get_health '{}'
python3 src/mcp_call.py list
python3 src/mcp_call.py status
```

Other management commands:

```bash
scripts/muse-mcp-util.sh status     # service + daemon status
scripts/muse-mcp-util.sh logs [-f]  # journal logs (or follow)
scripts/muse-mcp-util.sh restart
scripts/muse-mcp-util.sh doctor     # service + socket + daemon + endpoint check
scripts/muse-mcp-util.sh uninstall  # stop, disable, remove the unit
```

The daemon protocol (Unix socket `<repo>/run/mcp.sock`, one JSON object per
line):

```
request  {"id": 1, "tool": "<name>", "arguments": {...}}
         {"id": 1, "list": true}
         {"id": 1, "status": true}
response {"id": 1, "result": [...], "correlation_id": "<id>"}
         {"id": 1, "error": "<msg>", "correlation_id": "<id>"}
```

Any request may carry `"correlation_id"`; the daemon echoes it in the
reply and attaches it to log lines for that request (it generates one
if absent). Requests are capped at 1 MiB, replies at 10 MiB.

The daemon pings the session every 30 s and reconnects with backoff
(2 s doubling to 60 s) if it drops. A tool call that hits a transport error
retries once after reconnect.

## Observability

Daemon logs (`<repo>/run/daemon.log`, plus the journal) are structured
JSON, one object per line: `timestamp`, `level`, `logger`, `message`,
`correlation_id`. Only tool names, request ids, and statuses are
logged — never arguments, results, or the key. Use `doctor` for an
actionable health check (service, hardening flags, socket, key-file
permissions, log tail, daemon status, endpoint):

```bash
scripts/muse-mcp-util.sh doctor
```

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `MCP_SERVER_URL` | MCP stream endpoint (required) | — |
| `MCP_API_KEY` / `MCP_BEARER_TOKEN` | Bearer token for the server | — |
| `MCP_KEY_FILE` | File holding the key, one `MCP_API_KEY=...` line | `~/.config/muse-mcp/.env` |
| `MCP_RUN_DIR` | Where the daemon socket and log live | `<repo>/run` |
| `MCP_SOCK_PATH` | Daemon socket path (for `mcp_call.py`) | `<repo>/run/mcp.sock` |
| `MCP_TUNNEL_PROXY` | Tunnel proxy URL for Tailscale hosts on sandboxed VMs | derived from the egress proxy, else none |

The key file is only ever loaded for the configured server (`MCP_SERVER_URL`):
pointing the one-shot client at any other URL never sends that key. Keep the
key file at `0600` permissions and never commit it.

Key-file modes (the two accepted modes, enforced in code — see
`SECURITY.md` for the full rule):

- **Direct use** — the one-shot client, or the daemon run by the key
  owner: mode `0600` only. The client never accepts `0640`.
- **Service use** — the daemon run as the dedicated service user
  `muse-mcp`: mode `0600`, or mode `0640` with group `muse-mcp`.
  `0640` with any other group, and every other mode (`0644`, `0660`,
  `0400`, ...), is rejected by the daemon and the key is never loaded.

## Notes

- Requires Python 3.12+ and `mcp` 2.3.0 (see `requirements.txt`). The SDK
  2.3.0 uses `httpx2` (not `httpx`); `streamable_http_client` yields two
  values `(read, write)`; `CallToolResult` reports errors as `is_error`
  (snake_case, not `isError`).
- On sandboxed VMs where the default egress proxy cannot reach Tailscale
  IPs, set `MCP_TUNNEL_PROXY` (or let it be derived from the egress proxy
  env var with port 3130). On a normal machine nothing is proxied.
- Tested against an OmniRoute MCP server (110 tools) and five public
  MCP playground servers (app, stateless, auth, complex, error).

## Security

- The API key lives only in the key file / environment — never in the repo,
  never in logs (daemon log lines are scrubbed), never in shell history
  (prefer the key file over `export`).
- The key file has two accepted modes, enforced in code (see
  `SECURITY.md`): direct use is `0600` only (the one-shot client never
  accepts `0640`); service use is `0600`, or `0640` with group
  `muse-mcp`. `0640` with any other group, and every other mode, is
  rejected and the key is never loaded.
- The daemon socket is `0600`. The daemon never unlinks the socket
  path: it binds a PID-unique temp socket in the same directory and
  atomically renames it into place, re-validating the destination
  immediately before the rename. It refuses to bind if the socket path
  is a symlink, under a symlinked directory, or an existing non-socket
  file, and on shutdown it removes only a socket it bound itself
  (inode-checked).
- The systemd service runs as the dedicated non-root user `muse-mcp`
  with `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`,
  `ProtectHome=read-only` (plus `ReadWritePaths` for the run directory),
  and `MemoryMax=512M` / `CPUQuota=50%` limits. On VMs where the repo
  files are host-owned and `chown` is not permitted, install uses
  `/var/lib/muse-mcp/run` and a `0600` key copy at
  `/etc/muse-mcp/key.env` instead — see README.md.
- Full review: `SECURITY.md`. To report a vulnerability, contact the
  maintainer privately (see `SECURITY.md`) — do not open a public issue.
- `run/` (socket, log) and `.venv/` are git-ignored.
