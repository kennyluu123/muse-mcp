# Security review — Muse MCP

Reviewed 2026-11-19 for issue #1 ("Add tests and harden Muse MCP for
production readiness"). This document records what was verified, what
the code enforces, and what remains the operator's responsibility.

## Secrets: API keys and bearer tokens

### Key-file modes (review point 1)

There are two accepted modes, and they are different on purpose:

| Use | Accepted mode | Enforced by |
| --- | --- | --- |
| Direct use: one-shot client, or daemon run by the key owner | `0600` only | `key_file_is_safe()` in `mcp_client.py` and `mcp_daemon.py` |
| Service use: daemon run as the dedicated user `muse-mcp` | `0600`, or `0640` with group `muse-mcp` | `daemon_key_file_is_safe()` in `mcp_daemon.py` |

- The one-shot client **never** accepts `0640`: a `0640` key file is
  a service-only mode, and the client refuses it (test
  `test_key_file_with_0640_is_rejected_by_client`).
- The daemon accepts `0640` **only** when the file's group is
  `muse-mcp`. `0640` with any other group, and every other mode
  (`0644`, `0660`, `0400`, `0777`, ...), is rejected (tests
  `test_daemon_key_file_*`, `test_daemon_load_key_*`).
- A rejected file is logged as a warning and the key is **not**
  loaded. Tests: `test_key_file_with_loose_permissions_*`,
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
  (`os.chmod(tmp_path, 0o600)` in `serve()` before the rename), so
  only the service user can connect.
- **Enforced in code (TOCTOU-safe replacement, review point 2):**
  `serve()` never unlinks the destination path. It binds a
  PID-unique temp socket in the same directory, chmods it `0600`,
  re-validates the destination immediately before the swap, and
  atomically renames the temp socket into place. `rename()` replaces
  the directory entry itself, so even a symlink swapped in at the
  last moment is replaced, never followed — its target is untouched.
  `socket_path_is_safe()` refuses to bind if the socket path is a
  symlink, lives under a symlinked directory, or already exists as a
  non-socket file. On shutdown the daemon removes only a socket it
  bound itself (`_safe_unlink_own_socket()`: the path must still be a
  Unix socket whose inode matches the one recorded at bind time).
  Tests: `test_socket_path_rejects_symlink`,
  `test_socket_path_rejects_symlinked_parent`,
  `test_socket_path_rejects_non_socket_file`,
  `test_serve_refuses_symlink_and_preserves_target`,
  `test_serve_refuses_regular_file_and_preserves_it`,
  `test_serve_replaces_stale_socket_without_unlinking_it`,
  `test_serve_binds_fresh_socket_and_cleans_up`.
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

### Install permission changes (review point 4)

`scripts/muse-mcp-util.sh install` runs as root and changes
permissions. Every change is listed in the script header and printed
as it happens; `install --dry-run` prints the plan without applying
it. The complete list:

1. Creates system user `muse-mcp` if missing (no file changes).
2. Run dir: `chown muse-mcp:muse-mcp` + `chmod 750` on `<repo>/run`;
   fallback `/var/lib/muse-mcp/run` (750, parent `751`) when chown
   is not permitted (host-owned files).
3. Code: `chgrp -R muse-mcp` on `src/` and `.venv/` first; only if
   that fails, `o+rx` on directories and `o+r` on files under `src/`
   and `.venv/lib/`, plus `o+rx` on the repo root, `.venv/`,
   `.venv/bin/` — the public code only, never the key, socket or log.
4. Ancestors of the repo and of the key file: `chmod o+x` (traverse
   only, no read).
5. Key file: `chgrp muse-mcp` + `chmod 640`; if chgrp fails, a `0600`
   copy at `/etc/muse-mcp/key.env` (parent `751`), original untouched.
6. Writes the unit file and enables + starts the service.

The key is never made world-readable, never written into the repo,
and never baked into the unit file.

### Systemd verification (review point 3)

Verified on a real VM (2026-11-19, after the review fixes — see the
PR comment for the command outputs): the service runs as user
`muse-mcp` (`User=muse-mcp`, `NoNewPrivileges=yes`,
`PrivateTmp=yes`, `ProtectSystem=strict`, `ProtectHome=read-only`,
`MemoryMax=512M`, `CPUQuota=50%`, `Restart=on-failure`,
`LimitNOFILE=1024`); the socket is `0600` at the fallback
`/var/lib/muse-mcp/run/mcp.sock` (the repo run dir could not be
chowned on that host-owned VM); `ReadWritePaths` covers the run
directory so `ProtectSystem=strict` does not lock the daemon out of
its own socket/log; the daemon connects and lists 110 tools as the
service user. The `0640` service mode was also verified live: with
the key file at `0640` group `muse-mcp` the daemon still connected
(`{"connected": true, ...}`), and it was then restored to `0600`
and re-verified (connected, 110 tools). Repo tests assert the unit contains `User=muse-mcp`,
`ProtectHome=read-only` and a `ReadWritePaths=` entry covering the
run dir (`test_systemd_unit_readwrite_paths_cover_run_dir`).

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
