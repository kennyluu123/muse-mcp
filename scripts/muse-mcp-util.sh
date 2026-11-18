#!/bin/bash
# muse-mcp-util.sh — manage the Muse MCP persistent session daemon.
# Usage: muse-mcp-util.sh <install|uninstall|status|start|stop|restart|enable|disable|logs|test|list|call|doctor|url|help>
# System service: muse-mcp.service (starts automatically at boot once installed).
# Daemon socket: <repo>/run/mcp.sock — use src/mcp_call.py for tool calls.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="muse-mcp.service"
TEMPLATE="$ROOT/systemd/muse-mcp.service"
CALL="$ROOT/src/mcp_call.py"
DAEMON_LOG="$ROOT/run/daemon.log"

cmd_status() {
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
    echo "daemon status:"
    python3 "$CALL" status
    echo "timed tool list via daemon:"
    time python3 "$CALL" list | tail -2
}

cmd_install() {
    # muse-mcp-util.sh install <server-url> [key-file] [tunnel-proxy]
    # Creates the systemd unit from the bundled template, enables it so the
    # daemon starts at boot, and starts it now. Needs root.
    if [ "$(id -u)" -ne 0 ]; then
        echo "install needs root — run with sudo: sudo $0 install <server-url>"
        exit 1
    fi
    local server_url="${1:-${MCP_SERVER_URL:-}}"
    local key_file="${2:-${MCP_KEY_FILE:-}}"
    local tunnel_proxy="${3:-${MCP_TUNNEL_PROXY:-}}"
    if [ -z "$server_url" ]; then
        echo "usage: $0 install <server-url> [key-file] [tunnel-proxy]"
        echo "   or set MCP_SERVER_URL and run: $0 install"
        exit 1
    fi
    local python="$ROOT/.venv/bin/python"
    [ -x "$python" ] || python="$(command -v python3)"
    local unit="/etc/systemd/system/$SERVICE"
    sed -e "s|__PYTHON__|$python|g" \
        -e "s|__PROJECT_ROOT__|$ROOT|g" \
        -e "s|__SERVER_URL__|$server_url|g" \
        -e "s|__KEY_FILE__|$key_file|g" \
        -e "s|__TUNNEL_PROXY__|$tunnel_proxy|g" \
        "$TEMPLATE" > "$unit"
    # drop Environment lines left empty (key file / tunnel proxy are optional)
    sed -i '/^Environment=MCP_KEY_FILE=$/d; /^Environment=MCP_TUNNEL_PROXY=$/d' "$unit"
    systemctl daemon-reload
    systemctl enable --now "$SERVICE"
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
    echo "== service =="
    systemctl is-active "$SERVICE" || echo "(not active)"
    systemctl is-enabled "$SERVICE" || echo "(not enabled)"
    echo "== socket =="
    ls -l "$ROOT/run/mcp.sock" 2>&1
    echo "== daemon =="
    pgrep -af "mcp_daemon.py" | grep -v "pgrep\|muse-mcp-util" || echo "(daemon process not found)"
    python3 "$CALL" status 2>&1 || echo "(daemon not responding)"
    echo "== endpoint =="
    grep -h "MCP_SERVER_URL=" "/etc/systemd/system/$SERVICE" 2>/dev/null \
        || echo "${MCP_SERVER_URL:-unknown (run install with a server URL)}"
}

cmd_usage() {
    echo "Usage: $0 <command> [args]"
    echo "  install <url> [key-file] [tunnel-proxy]   create the systemd unit,"
    echo "                                            enable it (starts at boot) and start it"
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
