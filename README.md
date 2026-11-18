# Muse MCP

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
├── requirements.txt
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
response {"id": 1, "result": [...]}
         {"id": 1, "error": "<msg>"}
```

The daemon pings the session every 30 s and reconnects with backoff
(2 s doubling to 60 s) if it drops. A tool call that hits a transport error
retries once after reconnect.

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
key file at `600` permissions and never commit it.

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
- The daemon socket is `0600` and the key file should be `0600`.
- `run/` (socket, log) and `.venv/` are git-ignored.
