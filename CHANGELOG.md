# Changelog

All notable changes to Muse MCP are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] - 2026-11-19

### Added
- One-shot MCP client (`src/mcp_client.py`) and persistent daemon
  (`src/mcp_daemon.py`) with Unix-socket CLI (`src/mcp_call.py`).
- Systemd service template and `muse-mcp-util.sh` management script.
- Automated tests (unit + integration with fake sessions) and GitHub
  Actions CI (pytest + ruff on push / pull request).
- `pyproject.toml` with `requires-python >= 3.12`, pinned `mcp==2.3.0`,
  and console entry points (`muse-mcp-client`, `muse-mcp-call`,
  `muse-mcp-daemon`).
- MIT license, `CONTRIBUTING.md`, `SECURITY.md`, and this changelog.
- Hardened daemon/systemd: owner-only key file and socket, socket
  symlink guard, bounded request/response sizes and timeouts, capped
  exponential backoff with a single retry per call, structured JSON
  logging with correlation IDs, non-root systemd service with
  `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem`, `ProtectHome`,
  and resource limits.

### Fixed
- Log scrub filter no longer stringifies numeric log arguments, which
  broke `%d` formatting (e.g. retry-attempt warnings).
- Tunnel-proxy detection now uses the real 100.64.0.0/10 CGNAT range
  instead of the over-broad `100.*` prefix.
