#!/bin/bash
# muse-mcp-util.sh — manage the Muse MCP persistent session daemon.
# Usage: muse-mcp-util.sh <install|uninstall|status|start|stop|restart|enable|disable|logs|test|list|call|doctor|url|help>
# System service: muse-mcp.service (starts automatically at boot once installed).
# Daemon socket: <repo>/run/mcp.sock — use src/mcp_call.py for tool calls.
#
# Permission changes made by `install` (review point 4 — read before sudo):
#   1. Creates system user `muse-mcp` (no login, no home) if missing.
#      No file permissions change.
#   2. Run directory: `chown muse-mcp:muse-mcp` + `chmod 750` on
#      `<repo>/run`. If chown is not permitted (host-owned files on some
#      VMs), uses `/var/lib/muse-mcp/run` instead (created 750, owned by
#      muse-mcp; parent `/var/lib/muse-mcp` gets `chmod 751`, traverse
#      only). The daemon's socket and log live there.
#   3. Code readability: tries `chgrp -R muse-mcp` on `src/` and
#      `.venv/` first (no world-readable change on a normal machine).
#      Only if chgrp is not permitted: `chmod o+rx` on directories and
#      `chmod o+r` on files under `src/` and `.venv/lib/` (plus `o+rx`
#      on the repo root, `.venv/`, `.venv/bin/` for traversal). This
#      makes the *public* code world-readable — never the key file,
#      never the socket, never the log. Needed because the service user
#      must read the code to run it.
#   4. Ancestor traversal: `chmod o+x` (execute/traverse ONLY, no read)
#      on every ancestor directory of the repo and of the key file
#      (e.g. /home/<user>). Without this the service user cannot reach
#      the repo or key at all. No directory gains read permission.
#   5. Key file: tries `chgrp muse-mcp` + `chmod 640` (service mode:
#      0640 group muse-mcp). If chgrp is not permitted, copies the key
#      to `/etc/muse-mcp/key.env` owned 0600 by muse-mcp (parent
#      `/etc/muse-mcp` gets `chmod 751`, traverse only) and uses the
#      copy; the original file is untouched. The key is NEVER made
#      world-readable, and never written into the repo or the unit.
#   6. Writes the systemd unit to /etc/systemd/system/muse-mcp.service
#      (from the template) and enables + starts it.
# Run `install --dry-run <url> [key-file] [tunnel-proxy]` to print the
# planned changes without applying any of them.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="muse-mcp.service"
TEMPLATE="$ROOT/systemd/muse-mcp.service"
CALL="$ROOT/src/mcp_call.py"
DAEMON_LOG="$ROOT/run/daemon.log"

cmd_status() {
    _resolve_sock_path
    systemctl status "$SERVICE" --no-pager
    echo "---"
    python3 "$CALL" status
}

cmd_logs() {
    # muse-mcp-util.sh logs [-f]
    if [ "${1:-}" = "-f" ]; then
        journalctl -u "$SERVICE" -f
    else
        journalctl -u "$SERVICE" -n 50 --no-pager
        echo "--- daemon log: $DAEMON_LOG"
        tail -n 20 "$DAEMON_LOG" 2>/dev/null || echo "(no daemon.log yet)"
    fi
}

cmd_test() {
    _resolve_sock_path
    echo "daemon status:"
    python3 "$CALL" status
    echo "timed tool list via daemon:"
    time python3 "$CALL" list | tail -2
}

cmd_install() {
    # muse-mcp-util.sh install [--dry-run] <server-url> [key-file] [tunnel-proxy]
    # Creates the systemd unit from the bundled template, enables it so the
    # daemon starts at boot, and starts it now. Needs root, except
    # --dry-run, which only prints the planned permission changes.
    # See the "Permission changes" header at the top of this file.
    local dry_run=0
    if [ "${1:-}" = "--dry-run" ]; then
        dry_run=1
        shift
    fi
    if [ "$dry_run" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
        echo "install needs root — run with sudo: sudo $0 install <server-url>"
        exit 1
    fi
    local server_url="${1:-${MCP_SERVER_URL:-}}"
    local key_file="${2:-${MCP_KEY_FILE:-}}"
    local tunnel_proxy="${3:-${MCP_TUNNEL_PROXY:-}}"
    if [ -z "$server_url" ]; then
        echo "usage: $0 install [--dry-run] <server-url> [key-file] [tunnel-proxy]"
        echo "   or set MCP_SERVER_URL and run: $0 install"
        exit 1
    fi
    if [ "$dry_run" -eq 1 ]; then
        echo "dry-run: no changes will be made. Planned permission changes:"
        echo "  1. useradd muse-mcp (system user, no login) if missing"
        echo "  2. run dir: chown muse-mcp:muse-mcp + chmod 750 $ROOT/run;"
        echo "     if chown is not permitted, use /var/lib/muse-mcp/run (750, parent 751)"
        echo "  3. code: chgrp -R muse-mcp $ROOT/src $ROOT/.venv; if that fails,"
        echo "     chmod o+rx on dirs + o+r on files under $ROOT/src and $ROOT/.venv/lib,"
        echo "     plus o+rx on $ROOT, $ROOT/.venv, $ROOT/.venv/bin (traversal only)"
        echo "  4. ancestors of $ROOT: chmod o+x (traverse only, no read)"
        if [ -n "$key_file" ]; then
            echo "  5. key file: chgrp muse-mcp + chmod 640 $key_file; if chgrp fails,"
            echo "     copy it to /etc/muse-mcp/key.env (0600, muse-mcp; parent 751), original untouched"
            echo "     ancestors of the key file: chmod o+x (traverse only)"
        fi
        echo "  6. write /etc/systemd/system/$SERVICE from the template, daemon-reload, enable + start"
        echo "  server URL: $server_url"
        return 0
    fi
    local python="$ROOT/.venv/bin/python"
    [ -x "$python" ] || python="$(command -v python3)"
    # Dedicated non-root service account (created if missing).
    if ! id muse-mcp >/dev/null 2>&1; then
        useradd --system --no-create-home --shell /usr/sbin/nologin muse-mcp
        echo "created system user muse-mcp"
    fi
    # The service user needs read+exec on the code/venv and write on run/.
    # Normal case: chown the repo run dir to the service user. On VMs
    # where the repo files are host-owned (uid-map, chown not permitted),
    # fall back to a service-owned run dir under /var/lib/muse-mcp and
    # make the (public) code world-readable instead.
    local run_dir="$ROOT/run"
    mkdir -p "$ROOT/run"
    if chown muse-mcp:muse-mcp "$ROOT/run" 2>/dev/null; then
        chmod 750 "$ROOT/run"
        echo "run dir: $ROOT/run now owned by muse-mcp (750)"
    else
        run_dir="/var/lib/muse-mcp/run"
        mkdir -p "$run_dir"
        chown muse-mcp:muse-mcp "$run_dir"
        chmod 750 "$run_dir"
        chmod 751 /var/lib/muse-mcp
        echo "note: cannot chown $ROOT/run (host-owned files); using $run_dir (750, parent 751)"
    fi
    if ! chgrp -R muse-mcp "$ROOT/src" "$ROOT/.venv" 2>/dev/null; then
        # Fallback only when chgrp is not permitted (host-owned files):
        # targeted o+rx on directories, o+r on files, under src/ and
        # .venv/lib/ only — no blanket recursive chmod on the venv.
        find "$ROOT/src" "$ROOT/.venv/lib" -type d -exec chmod o+rx {} + 2>/dev/null || true
        find "$ROOT/src" "$ROOT/.venv/lib" -type f -exec chmod o+r {} + 2>/dev/null || true
        chmod o+rx "$ROOT" "$ROOT/.venv" "$ROOT/.venv/bin" 2>/dev/null || true
        echo "note: cannot chgrp code (host-owned files); made $ROOT/src and $ROOT/.venv/lib world-readable (o+rx dirs, o+r files) so muse-mcp can read the public code"
    fi
    chmod g+rx "$ROOT" "$ROOT/src" "$ROOT/.venv" 2>/dev/null || true
    # (4) Ancestor traversal: o+x only, no read.
    _p="$ROOT"
    while [ "$_p" != "/" ] && [ -n "$_p" ]; do
        chmod o+x "$_p" 2>/dev/null || true
        _p="$(dirname "$_p")"
    done
    echo "ancestors of $ROOT: chmod o+x (traverse only)"
    # Key file: service user needs read access, nobody else does.
    # Normal case: group muse-mcp + 0640. If chgrp is not permitted
    # (host-owned file), copy the key to /etc/muse-mcp/key.env owned
    # 0600 by the service user and use that copy instead.
    if [ -n "$key_file" ] && [ -f "$key_file" ]; then
        local orig_key_file="$key_file"
        if chgrp muse-mcp "$key_file" 2>/dev/null; then
            chmod 640 "$key_file"
            echo "note: key file $key_file is now 0640 group muse-mcp"
        else
            mkdir -p /etc/muse-mcp
            cp "$key_file" /etc/muse-mcp/key.env
            chown muse-mcp:muse-mcp /etc/muse-mcp/key.env
            chmod 600 /etc/muse-mcp/key.env
            chmod 751 /etc/muse-mcp
            key_file="/etc/muse-mcp/key.env"
            echo "note: cannot chgrp $orig_key_file; copied it to $key_file (0600, muse-mcp)"
            echo "      the original file is untouched; rotate the key in both places if you rotate it"
        fi
        _p="$(dirname "$key_file")"
        while [ "$_p" != "/" ] && [ -n "$_p" ]; do
            chmod o+x "$_p" 2>/dev/null || true
            _p="$(dirname "$_p")"
        done
        echo "ancestors of the key file: chmod o+x (traverse only)"
    fi
    local unit="/etc/systemd/system/$SERVICE"
    sed -e "s|__PYTHON__|$python|g" \
        -e "s|__PROJECT_ROOT__|$ROOT|g" \
        -e "s|__SERVER_URL__|$server_url|g" \
        -e "s|__KEY_FILE__|$key_file|g" \
        -e "s|__RUN_DIR__|$run_dir|g" \
        -e "s|__TUNNEL_PROXY__|$tunnel_proxy|g" \
        "$TEMPLATE" > "$unit"
    # drop Environment lines left empty (key file / tunnel proxy are optional)
    sed -i '/^Environment=MCP_KEY_FILE=$/d; /^Environment=MCP_TUNNEL_PROXY=$/d' "$unit"
    systemctl daemon-reload
    systemctl restart "$SERVICE"
    systemctl enable "$SERVICE"
    echo "installed $unit — service enabled (starts at boot) and started"
    cmd_test
}

cmd_uninstall() {
    # Stops the service, disables it, and removes the unit file.
    if [ "$(id -u)" -ne 0 ]; then
        echo "uninstall needs root — run with sudo: sudo $0 uninstall"
        exit 1
    fi
    systemctl stop "$SERVICE" 2>/dev/null || true
    systemctl disable "$SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/$SERVICE"
    systemctl daemon-reload
    echo "uninstalled $SERVICE"
}

cmd_doctor() {
    _resolve_sock_path
    echo "== service =="
    systemctl is-active "$SERVICE" || echo "(not active)"
    systemctl is-enabled "$SERVICE" || echo "(not enabled)"
    systemctl show "$SERVICE" -p User,NoNewPrivileges,PrivateTmp,ProtectSystem,ProtectHome,MemoryMax,CPUQuota 2>/dev/null
    echo "== socket =="
    ls -l "${MCP_SOCK_PATH:-$ROOT/run/mcp.sock}" 2>&1
    echo "== key file =="
    local key_file
    key_file="$(grep -h "MCP_KEY_FILE=" "/etc/systemd/system/$SERVICE" 2>/dev/null | sed 's/Environment=MCP_KEY_FILE=//')"
    if [ -n "${key_file:-}" ]; then
        ls -l "$key_file" 2>&1
        stat -c "mode %a (want 600, or 640 group muse-mcp)" "$key_file" 2>/dev/null || true
    else
        echo "(no key file configured in unit; using MCP_KEY_FILE=${MCP_KEY_FILE:-~/.config/muse-mcp/.env})"
    fi
    echo "== daemon log (last JSON lines) =="
    tail -n 5 "$(dirname "${MCP_SOCK_PATH:-$ROOT/run/mcp.sock}")/daemon.log" 2>/dev/null || echo "(no daemon.log yet)"
    echo "== daemon =="
    pgrep -af "mcp_daemon.py" | grep -v "pgrep\|muse-mcp-util" || echo "(daemon process not found)"
    python3 "$CALL" status 2>&1 || echo "(daemon not responding)"
    echo "== endpoint =="
    grep -h "MCP_SERVER_URL=" "/etc/systemd/system/$SERVICE" 2>/dev/null \
        || echo "${MCP_SERVER_URL:-unknown (run install with a server URL)}"
}

cmd_usage() {
    echo "Usage: $0 <command> [args]"
    echo "  install [--dry-run] <url> [key-file] [tunnel-proxy]  create the systemd unit,"
    echo "                                            enable it (starts at boot) and start it"
    echo "                                            (--dry-run prints planned permission changes only)"
    echo "  uninstall         stop, disable and remove the systemd unit"
    echo "  status            service status + daemon status"
    echo "  start|stop|restart|enable|disable   systemd service control"
    echo "  logs [-f]         journal logs (tail 50, or follow)"
    echo "  test              timed smoke test via the daemon (status + list)"
    echo "  list              list tools via the daemon"
    echo "  call <tool> '<json>'  call a tool via the daemon"
    echo "  doctor            service + socket + daemon + endpoint check"
    echo "  url               print the MCP endpoint URL"
}

# Socket lives in the unit's MCP_RUN_DIR when installed, else <repo>/run.
# mcp_call.py honours MCP_SOCK_PATH, so set it here when the user did not.
# Re-resolve on every call: the unit may have been (re)installed after
# this script started, e.g. `install` calls `test` at the end.
_resolve_sock_path() {
    if [ -z "${MCP_SOCK_PATH:-}" ] && [ -f "/etc/systemd/system/$SERVICE" ]; then
        _rd="$(grep -h "^Environment=MCP_RUN_DIR=" "/etc/systemd/system/$SERVICE" 2>/dev/null | sed 's/Environment=MCP_RUN_DIR=//')"
        if [ -n "${_rd:-}" ]; then export MCP_SOCK_PATH="$_rd/mcp.sock"; fi
    fi
}

if [ -z "${MCP_SOCK_PATH:-}" ] && [ -f "/etc/systemd/system/$SERVICE" ]; then
    _rd="$(grep -h "^Environment=MCP_RUN_DIR=" "/etc/systemd/system/$SERVICE" 2>/dev/null | sed 's/Environment=MCP_RUN_DIR=//')"
    if [ -n "${_rd:-}" ]; then export MCP_SOCK_PATH="$_rd/mcp.sock"; fi
fi

case "${1:-help}" in
    install)   shift; cmd_install "$@" ;;
    uninstall) cmd_uninstall ;;
    status)    cmd_status ;;
    start)     systemctl start "$SERVICE" ;;
    stop)      systemctl stop "$SERVICE" ;;
    restart)   systemctl restart "$SERVICE" ;;
    enable)    systemctl enable "$SERVICE" ;;
    disable)   systemctl disable "$SERVICE" ;;
    logs)      cmd_logs "${2:-}" ;;
    test)      cmd_test ;;
    list)      python3 "$CALL" list ;;
    call)      shift; python3 "$CALL" "$@" ;;
    doctor)    cmd_doctor ;;
    url)       grep -h "MCP_SERVER_URL=" "/etc/systemd/system/$SERVICE" 2>/dev/null \
                   | sed 's/Environment=MCP_SERVER_URL=//' \
                   || echo "${MCP_SERVER_URL:-not set}" ;;
    help|*)    cmd_usage ;;
esac
