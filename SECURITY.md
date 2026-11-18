# Security review — Muse MCP

Reviewed 2026-11-19 for issue #1 ("Add tests and harden Muse MCP for
production readiness"). This document records what was verified, what
the code enforces, and what remains the operator's responsibility.

## Secrets: API keys and bearer tokens

- **Verified:** the key is read only from the key file (`MCP_KEY_FILE`,
  default `~/.config/muse-mcp/.env`) or from the environment, and is
  sent only as `Authorization: Bearer` + `x-api-key` to the configured
  server (`MCP_SERVER_URL`).
- **Enforced in code:** `load_env_file()` (one-shot client) and
  `load_key()` (daemon) refuse a key file that is not owner-only
  (`key_file_is_safe()`: regular file, mode `0600` or stricter, no
  group/other bits). A loose file is logged as a warning and the key
  is **not** loaded. Tests: `test_key_file_with_loose_permissions_*`,
  `test_load_key_rejects_loose_permissions`.
- **Enforced in code:** the one-shot client loads the key file only
  when the target URL equals `MCP_SERVER_URL`; pointing it at any
  other URL never sends that key. Test:
  `test_key_file_only_loaded_for_configured_server`.
- **Enforced in code:** the daemon scrubs the cached key out of every
  log line (`_ScrubFilter`, `_scrub()`). The filter preserves numeric
  log arguments so `%d` formatting still works (a bug found by the
  test suite: the old filter stringified all args). Tests:
  `test_scrub_removes_key_from_log_lines`.
- **Operator responsibility:** prefer the key file over
  `export MCP_API_KEY=...` (which lands in shell history); keep the
  key file at `0600`; never commit it (`run/` and `.venv/` are
  git-ignored, the key file lives outside the repo). Rotate the key
  if it was ever pasted into chat, a log, or a shell history file.
- **Not yet done:** no automated secret scanning in CI (e.g. gitleaks).
  That is a follow-up, not a blocker: the repo currently contains no
  secrets (verified before each push by checking `git diff` for key
  material and by the `.gitignore` rules).

## Unix socket

- **Enforced in code:** the daemon socket is created with mode `0600`
  (`os.chmod(SOCK_PATH, 0o600)` in `serve()`), so only the service
  user can connect.
- **Enforced in code:** `socket_path_is_safe()` refuses to bind if the
  socket path is a symlink, lives under a symlinked directory, or
  already exists as a non-socket file. The daemon raises instead of
  unlinking a planted file. On shutdown it unlinks the socket only if
  it is still a safe socket path. Tests:
  `test_socket_path_rejects_symlink`,
  `test_socket_path_rejects_symlinked_parent`,
  `test_socket_path_rejects_non_socket_file`.
- **Enforced in code:** requests are capped at 1 MiB
  (`MAX_REQUEST_BYTES`) and replies at 10 MiB (`MAX_RESPONSE_BYTES`);
  oversized requests get a `request too large` error, oversized
  replies are replaced with a `response too large` error. The
  `mcp_call.py` CLI enforces the same caps on its side. Tests:
  `test_handle_conn_rejects_oversized_request`,
  `test_reply_size_is_bounded`.
- **Residual risk:** any local process running as the service user can
  connect to the socket and call any tool the MCP server exposes.
  That is by design (the daemon is a local accelerator, not an auth
  boundary). Do not run the daemon as a shared / privileged user, and
  do not expose the socket directory to other users.

## Timeouts, retries, and load amplification

- **Enforced in code:** HTTP timeout 60 s, per-call timeout 60 s
  (`CALL_TIMEOUT`), connect wait 30 s (`CONNECT_WAIT`), heartbeat
  ping every 30 s with a 15 s ping timeout.
- **Enforced in code:** reconnect backoff is `next_backoff()` —
  doubling from 2 s, capped at 60 s — so a dead server cannot cause a
  hot reconnect loop. A tool call retries **at most once** after a
  transport error, and only after waking the heartbeat to reconnect.
  No retry path re-sends credentials to a different server, and no
  retry is unbounded. Tests: `test_next_backoff_doubles_then_caps`,
  `test_call_tool_retries_once_after_transport_error`,
  `test_timeouts_and_sizes_are_bounded`.
- **Verified:** request validation (`validate_request()`) rejects
  non-object requests, missing ids, empty/non-string tool names, and
  non-object arguments before any MCP call is made.

## Environment variables and the systemd service

- The systemd unit sets only `MCP_SERVER_URL`, `MCP_KEY_FILE`, and
  `MCP_TUNNEL_PROXY` via `Environment=` lines generated at install
  time from the template — no secrets are baked into the unit file.
  The key itself stays in the key file.
- The unit runs as a dedicated non-root user (`User=muse-mcp`,
  created by `install` if missing), with `NoNewPrivileges=true`,
  `PrivateTmp=true`, `ProtectSystem=strict`, `ProtectHome=read-only`,
  `WorkingDirectory=` set to the repo root, `Restart=on-failure`,
  and finite `MemoryMax` / `CPUQuota` limits. See
  `systemd/muse-mcp.service` and `docs` in README.md.
- `ProtectHome=read-only` still allows the key file to be read (it
  lives under `~/.config/muse-mcp/`); if the operator moves the key
  file elsewhere, check that the hardening directives still allow
  reading it — `doctor` reports the key-file path and its
  permissions.

## Logging and observability

- Logs are structured JSON (one object per line: timestamp, level,
  logger, message, correlation_id). Only tool names, request ids,
  and statuses are logged — never arguments, results, or the key.
- Every socket request may carry a `correlation_id`; the daemon
  generates one if absent, echoes it in the reply, and attaches it
  to log lines for that request, so one request can be traced
  end-to-end without logging its payload.

## What was NOT verified

- The MCP server itself (OmniRoute or any other server) is out of
  scope: its auth, tool permissions, and data handling are the
  server operator's responsibility.
- No formal penetration test was run. This review is a code + config
  review with automated tests, not an audit.

## Reporting a vulnerability

Do not open a public issue. Contact the maintainer privately via
GitHub (kennyluu123) with a description, reproduction steps, and the
affected version. Please allow reasonable time for a fix before any
public disclosure.
