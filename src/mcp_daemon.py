#!/usr/bin/env python3
"""Persistent MCP session daemon for an MCP server.

Connects once via the official `mcp` Python SDK (streamable HTTP) and holds
the ClientSession open, so tool calls don't pay initialize + Python startup
on every invocation. Serves tool calls over a Unix socket (JSON-lines):

  request  {"id": <n>, "tool": "<name>", "arguments": {...}}
           {"id": <n>, "list": true}
           {"id": <n>, "status": true}
           (any request may carry "correlation_id"; it is echoed in the
           reply and attached to log lines for that request)
  response {"id": <n>, "result": [...], "correlation_id": "<id>"}
           {"id": <n>, "error": "<msg>", "correlation_id": "<id>"}

Auth: the API key is read at runtime from the key file (MCP_KEY_FILE,
default ~/.config/muse-mcp/.env, 600 perms), sent as x-api-key +
Authorization Bearer. The key is NEVER printed or logged (log lines are
scrubbed). A key file with group/other permission bits is refused.

Configuration (environment):
  MCP_SERVER_URL    the MCP stream endpoint (required)
  MCP_KEY_FILE      file holding the API key (default ~/.config/muse-mcp/.env)
  MCP_RUN_DIR       where the socket and log live (default <repo>/run)
  MCP_TUNNEL_PROXY  tunnel proxy URL for Tailscale hosts on sandboxed VMs;
                    when unset and the server is a 100.64.0.0/10 host, it is
                    derived from the egress proxy env var (same host, port
                    3130). On a normal machine nothing is proxied.

Auto-reconnect: a maintain loop holds the session, pings it every 30 s,
and reconnects with backoff (2 s doubling to 60 s) if it drops. Tool calls
that hit a transport error wake the ping immediately and retry once after
reconnect. Reconnects never re-send credentials to a different server and
never grow unbounded: at most one retry per call, backoff capped at 60 s.

Logs: daemon.log in the run directory, one JSON object per line
(structured logging: timestamp, level, message, correlation_id).
Only tool names, ids and statuses are logged — never arguments, results,
or the key.
"""

import asyncio
import contextvars
import grp
import json
import logging
import os
import signal
import stat
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = Path(os.environ.get("MCP_RUN_DIR", str(PROJECT_ROOT / "run")))
RUN_DIR.mkdir(parents=True, exist_ok=True)
SOCK_PATH = RUN_DIR / "mcp.sock"
LOG_PATH = RUN_DIR / "daemon.log"
KEY_FILE = Path(os.environ.get("MCP_KEY_FILE", "~/.config/muse-mcp/.env")).expanduser()
URL = os.environ.get("MCP_SERVER_URL", "")
TUNNEL_PROXY = os.environ.get("MCP_TUNNEL_PROXY", "")

PING_INTERVAL = 30
CONNECT_WAIT = 30
CALL_TIMEOUT = 60
RETRY_WAIT = 20
MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB per socket request line
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB per socket reply

_KEY = ""  # cached key value, used ONLY to scrub it out of log lines
correlation_id_var = contextvars.ContextVar("correlation_id", default=None)


def _scrub(text):
    if _KEY and _KEY in text:
        return text.replace(_KEY, "***")
    return text


def new_correlation_id():
    """Short unique id for tracing one request through logs and replies."""
    return uuid.uuid4().hex[:12]


def next_backoff(current, cap=60.0):
    """Exponential backoff, doubling each time, capped so reconnects can
    neither spin hot nor wait forever."""
    return min(current * 2, cap)


# Key-file modes (review point 1, documented in README.md / SECURITY.md):
#   * direct use — the one-shot client, or the daemon run by the key
#     owner: 0600 only. See key_file_is_safe() below.
#   * service use — the daemon run as the dedicated service account:
#     0600, or 0640 with group SERVICE_USER. Any other group, or any
#     other mode (0644, 0660, ...), is rejected.
# The one-shot client never accepts 0640.
SERVICE_USER = "muse-mcp"


def key_file_is_safe(path):
    """True only if *path* exists, is a regular file, and is owner-only
    (mode 0600, no group/other bits). This is the direct-use rule; it
    deliberately rejects 0640, which is a service-only mode."""
    try:
        st = Path(path).stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return (st.st_mode & 0o777) == 0o600


def daemon_key_file_is_safe(path):
    """True for the modes the daemon accepts: 0600 (direct use), or
    0640 with group SERVICE_USER (service use, so the daemon can read
    a key file owned by someone else without it being world-readable).
    0640 with any other group, and every other mode, is rejected."""
    try:
        st = Path(path).stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    mode = st.st_mode & 0o777
    if mode == 0o600:
        return True
    if mode == 0o640:
        try:
            return grp.getgrgid(st.st_gid).gr_name == SERVICE_USER
        except (KeyError, OSError):
            return False
    return False


def socket_path_is_safe(path):
    """True only if *path* is safe to replace by atomic rename: it must
    not be a symlink, must not live under a symlinked directory, and if
    it already exists it must be a Unix socket (not a regular file
    planted there). A symlink or regular file is never replaced."""
    path = Path(path)
    if path.is_symlink():
        return False
    for parent in path.parents:
        if parent.is_symlink():
            return False
    if path.exists():
        try:
            return stat.S_ISSOCK(path.stat().st_mode)
        except OSError:
            return False
    return True


def validate_request(req):
    """Return an error string for a malformed socket request, else None."""
    if not isinstance(req, dict):
        return "request must be a JSON object"
    if "id" not in req:
        return "request missing id"
    if "arguments" in req and not isinstance(req["arguments"], dict):
        return "arguments must be an object"
    has_tool = "tool" in req
    has_list = bool(req.get("list"))
    has_status = bool(req.get("status"))
    if has_tool:
        tool = req["tool"]
        if not isinstance(tool, str) or not tool.strip():
            return "tool must be a non-empty string"
    if not (has_tool or has_list or has_status):
        return "unknown request"
    return None


class JsonLogFormatter(logging.Formatter):
    """One JSON object per log line: timestamp, level, logger, message,
    correlation_id (from the record or the current context)."""

    def format(self, record):
        corr = getattr(record, "correlation_id", None) or correlation_id_var.get()
        payload = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if corr:
            payload["correlation_id"] = corr
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _ScrubFilter(logging.Filter):
    def filter(self, record):
        # Scrub only string values; converting numbers to str would break
        # %-formatting (e.g. "%d" with an int arg turned into "2").
        if isinstance(record.msg, str):
            record.msg = _scrub(record.msg)
        if record.args:
            record.args = tuple(
                _scrub(a) if isinstance(a, str) else a for a in record.args
            )
        record.correlation_id = correlation_id_var.get()
        return True


logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(JsonLogFormatter())
log = logging.getLogger("mcp_daemon")
log.addFilter(_ScrubFilter())


def load_key():
    """Read the API key from the key file. Returns '' if unavailable
    or if the file mode is not one the daemon accepts (0600, or 0640
    with group muse-mcp). A refused file is never loaded."""
    global _KEY
    if not daemon_key_file_is_safe(KEY_FILE):
        log.warning(
            "refusing key file %s: must be 0600, or 0640 group %s",
            KEY_FILE,
            SERVICE_USER,
        )
        return ""
    try:
        with open(KEY_FILE) as f:
            for line in f:
                line = line.strip()
                for name in ("MCP_API_KEY=", "OMNIROUTE_API_KEY="):
                    if line.startswith(name):
                        _KEY = line.split("=", 1)[1].strip()
                        return _KEY
    except OSError as e:
        log.warning("cannot read key file %s: %s", KEY_FILE, _scrub(str(e)))
    return ""


def _tunnel_proxy_url():
    """Tunnel proxy URL for Tailscale hosts on sandboxed VMs: MCP_TUNNEL_PROXY
    when set, else derived from the egress proxy env var (same host, port
    3130). Empty when no tunnel proxy applies, so a normal machine is never
    proxied."""
    if TUNNEL_PROXY:
        return TUNNEL_PROXY
    host = urllib.parse.urlparse(URL).hostname or ""
    if not host.startswith("100."):
        return ""
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(var, "")
        if val:
            try:
                parts = urllib.parse.urlparse(val)
                host = parts.hostname or "hatch-egress-proxy"
                return f"http://{host}:3130"
            except ValueError:
                pass
    return ""


def use_tunnel_proxy():
    """Force all proxy env vars (both cases) to the tunnel proxy, so httpx
    (which prefers lowercase vars) reaches the tailnet. No-op when no
    tunnel proxy applies."""
    proxy = _tunnel_proxy_url()
    if not proxy:
        return
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ[var] = proxy


class Daemon:
    def __init__(self):
        self.session = None
        self.connected = asyncio.Event()
        self.check_now = asyncio.Event()
        self.lock = asyncio.Lock()
        self.stop = False
        self.backoff = 2.0
        self._bound_ino = None  # inode of the socket this daemon bound

    # -- session maintenance -------------------------------------------
    async def maintain(self):
        while not self.stop:
            try:
                await self._connect_loop()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("session loop ended: %s", _scrub(str(e))[:300])
            if self.stop:
                break
            delay = self.backoff
            self.backoff = next_backoff(self.backoff)
            log.info("reconnecting in %.0fs", delay)
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

    async def _connect_loop(self):
        if not URL:
            raise RuntimeError("MCP_SERVER_URL is not set")
        key = load_key()
        if not key:
            raise RuntimeError("no API key available")
        headers = {"x-api-key": key, "Authorization": f"Bearer {key}"}
        use_tunnel_proxy()
        async with httpx.AsyncClient(headers=headers, timeout=60) as http_client:
            async with streamable_http_client(URL, http_client=http_client) as (
                read,
                write,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    info = session.server_info
                    log.info(
                        "connected: server=%s version=%s",
                        getattr(info, "name", "?"),
                        getattr(info, "version", "?"),
                    )
                    self.session = session
                    self.connected.set()
                    self.backoff = 2.0
                    await self._heartbeat(session)
        self.session = None
        self.connected.clear()
        log.info("disconnected")

    async def _heartbeat(self, session):
        while not self.stop:
            self.check_now.clear()
            try:
                await asyncio.wait_for(self.check_now.wait(), timeout=PING_INTERVAL)
            except asyncio.TimeoutError:
                pass  # regular ping time
            if self.stop:
                return
            async with self.lock:
                try:
                    if hasattr(session, "send_ping"):
                        await asyncio.wait_for(session.send_ping(), timeout=15)
                    else:
                        await asyncio.wait_for(session.list_tools(), timeout=15)
                except Exception as e:
                    log.warning("heartbeat failed: %s", _scrub(str(e))[:200])
                    return  # drop out -> _connect_loop exits -> reconnect

    # -- tool calls ------------------------------------------------------
    async def _wait_connected(self, timeout):
        try:
            await asyncio.wait_for(self.connected.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("MCP session not connected")

    async def list_tools(self):
        await self._wait_connected(CONNECT_WAIT)
        async with self.lock:
            session = self.session
            if session is None:
                raise RuntimeError("MCP session not connected")
            res = await asyncio.wait_for(session.list_tools(), timeout=CALL_TIMEOUT)
        return [{"name": t.name, "description": t.description or ""} for t in res.tools]

    async def call_tool(self, name, arguments):
        for attempt in (1, 2):
            await self._wait_connected(CONNECT_WAIT if attempt == 1 else RETRY_WAIT)
            async with self.lock:
                session = self.session
                if session is None:
                    raise RuntimeError("MCP session not connected")
                try:
                    res = await asyncio.wait_for(
                        session.call_tool(name, arguments), timeout=CALL_TIMEOUT
                    )
                except Exception as e:
                    # transport/session failure: wake the heartbeat so it
                    # reconnects promptly, then retry once on the new session
                    self.check_now.set()
                    log.warning(
                        "call %s failed (attempt %d): %s",
                        name,
                        attempt,
                        _scrub(str(e))[:200],
                    )
                    if attempt == 1:
                        continue
                    raise RuntimeError(f"call {name} failed: {_scrub(str(e))[:200]}")
            if getattr(res, "is_error", False):
                text = " ".join(getattr(c, "text", "") for c in res.content)
                raise RuntimeError(text[:500] or f"tool {name} returned an error")
            out = []
            for c in res.content:
                if getattr(c, "type", "") == "text":
                    out.append({"type": "text", "text": c.text})
                else:
                    out.append(
                        {
                            "type": getattr(c, "type", "?"),
                            "text": getattr(c, "text", ""),
                        }
                    )
            return out
        raise RuntimeError("unreachable")

    # -- socket server ---------------------------------------------------
    async def handle_conn(self, reader, writer):
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    await self._reply(writer, None, None, "request too large")
                    break
                if not line:
                    break
                if len(line) > MAX_REQUEST_BYTES:
                    await self._reply(writer, None, None, "request too large")
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    await self._reply(writer, None, None, "invalid JSON")
                    continue
                req_id = req.get("id") if isinstance(req, dict) else None
                corr = (
                    req.get("correlation_id") if isinstance(req, dict) else None
                ) or new_correlation_id()
                token = correlation_id_var.set(corr)
                try:
                    err = validate_request(req)
                    if err is not None:
                        await self._reply(writer, req_id, None, err, corr)
                        continue
                    try:
                        if req.get("list"):
                            result = await self.list_tools()
                            await self._reply(writer, req_id, result, None, corr)
                        elif req.get("status"):
                            result = {
                                "connected": self.connected.is_set(),
                                "server": URL,
                            }
                            await self._reply(writer, req_id, result, None, corr)
                        elif req.get("tool"):
                            log.info("call id=%s tool=%s", req_id, req.get("tool"))
                            result = await self.call_tool(
                                req["tool"], req.get("arguments") or {}
                            )
                            await self._reply(writer, req_id, result, None, corr)
                            log.info("done id=%s tool=%s", req_id, req.get("tool"))
                        else:
                            await self._reply(
                                writer, req_id, None, "unknown request", corr
                            )
                    except Exception as e:
                        await self._reply(
                            writer, req_id, None, _scrub(str(e))[:500], corr
                        )
                finally:
                    correlation_id_var.reset(token)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            log.warning("connection handler error: %s", _scrub(str(e))[:200])
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _reply(self, writer, req_id, result, error, correlation_id=None):
        msg = {"id": req_id}
        if correlation_id:
            msg["correlation_id"] = correlation_id
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        data = (json.dumps(msg) + "\n").encode()
        if len(data) > MAX_RESPONSE_BYTES:
            msg = {"id": req_id, "error": "response too large"}
            if correlation_id:
                msg["correlation_id"] = correlation_id
            data = (json.dumps(msg) + "\n").encode()
        writer.write(data)
        await writer.drain()

    def _safe_unlink_own_socket(self):
        """Remove the socket this daemon bound, and only that socket:
        the path must still be a Unix socket whose inode matches the
        one recorded at bind time. A symlink, a regular file, or a
        socket bound by someone else is left alone."""
        if getattr(self, "_bound_ino", None) is None:
            return
        try:
            st = os.lstat(SOCK_PATH)
        except FileNotFoundError:
            return
        except OSError:
            return
        if not stat.S_ISSOCK(st.st_mode):
            return
        if st.st_ino != self._bound_ino:
            return
        try:
            SOCK_PATH.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    async def serve(self):
        """Bind the Unix socket TOCTOU-safely (review point 2).

        The old code checked the path and then unlinked it: between
        the check and the unlink, the path could be swapped for a
        symlink to a victim file, and the unlink would delete that
        file. This version never unlinks the destination path at all:
        it binds a PID-unique temp socket in the same directory,
        chmods it 0600, re-validates the destination immediately
        before the swap, and atomically renames the temp socket into
        place. rename() replaces the directory entry itself, so even
        a symlink swapped in at the last moment is replaced, never
        followed — its target is untouched. A pre-existing symlink or
        regular file is refused outright.
        """
        self._bound_ino = None
        try:
            st = os.lstat(SOCK_PATH)
        except FileNotFoundError:
            st = None
        except OSError as e:
            raise RuntimeError(f"cannot inspect socket path {SOCK_PATH}: {e}")
        if st is not None and not socket_path_is_safe(SOCK_PATH):
            raise RuntimeError(
                f"refusing to bind unsafe socket path {SOCK_PATH}: "
                "symlink or non-socket file present"
            )
        tmp_path = SOCK_PATH.with_name(f".mcp.sock.{os.getpid()}.tmp")
        try:
            tmp_st = os.lstat(tmp_path)
        except FileNotFoundError:
            tmp_st = None
        if tmp_st is not None:
            # A PID-unique temp path should not exist; refuse rather
            # than unlinking something we did not create.
            raise RuntimeError(f"refusing to use existing temp socket {tmp_path}")
        server = await asyncio.start_unix_server(
            self.handle_conn, path=str(tmp_path), limit=MAX_REQUEST_BYTES + 1024
        )
        try:
            os.chmod(tmp_path, 0o600)
            # Re-validate the destination immediately before the swap.
            try:
                st = os.lstat(SOCK_PATH)
            except FileNotFoundError:
                st = None
            if st is not None and not socket_path_is_safe(SOCK_PATH):
                raise RuntimeError(
                    f"refusing to bind unsafe socket path {SOCK_PATH}: "
                    "symlink or non-socket file present"
                )
            self._bound_ino = os.lstat(tmp_path).st_ino
            os.rename(tmp_path, SOCK_PATH)
        except BaseException:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
            # The temp socket is ours; remove it if it is still there.
            try:
                tmp_st = os.lstat(tmp_path)
            except FileNotFoundError:
                tmp_st = None
            if tmp_st is not None and stat.S_ISSOCK(tmp_st.st_mode):
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        log.info("listening on %s", SOCK_PATH)
        try:
            async with server:
                await server.serve_forever()
        finally:
            self._safe_unlink_own_socket()


async def main():
    daemon = Daemon()
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_signal():
        daemon.stop = True
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except (ValueError, RuntimeError):
            pass

    maintain_task = asyncio.create_task(daemon.maintain())
    serve_task = asyncio.create_task(daemon.serve())
    try:
        await stop_event.wait()
    finally:
        log.info("shutting down")
        serve_task.cancel()
        maintain_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass
        try:
            await maintain_task
        except asyncio.CancelledError:
            pass
        # serve() already cleans up its own socket on cancellation;
        # this is a belt-and-braces pass that only removes a socket
        # this daemon bound (inode-checked, never a symlink/file).
        daemon._safe_unlink_own_socket()
        log.info("stopped")


def run_daemon():
    """Sync entry point for the ``muse-mcp-daemon`` console script."""
    asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
