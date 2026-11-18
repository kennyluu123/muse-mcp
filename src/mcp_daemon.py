#!/usr/bin/env python3
"""Persistent MCP session daemon for an MCP server.

Connects once via the official `mcp` Python SDK (streamable HTTP) and holds
the ClientSession open, so tool calls don't pay initialize + Python startup
on every invocation. Serves tool calls over a Unix socket (JSON-lines):

  request  {"id": <n>, "tool": "<name>", "arguments": {...}}
           {"id": <n>, "list": true}
           {"id": <n>, "status": true}
  response {"id": <n>, "result": [...]}
           {"id": <n>, "error": "<msg>"}

Auth: the API key is read at runtime from the key file (MCP_KEY_FILE,
default ~/.config/muse-mcp/.env, 600 perms), sent as x-api-key +
Authorization Bearer. The key is NEVER printed or logged (log lines are
scrubbed).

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
reconnect.

Logs: daemon.log in the run directory. Only tool names, ids and statuses are
logged — never arguments, results, or the key.
"""
import asyncio
import json
import logging
import os
import signal
import sys
import urllib.parse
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

_KEY = ""  # cached key value, used ONLY to scrub it out of log lines


def _scrub(text):
    if _KEY and _KEY in text:
        return text.replace(_KEY, "***")
    return text


class _ScrubFilter(logging.Filter):
    def filter(self, record):
        record.msg = _scrub(str(record.msg))
        if record.args:
            record.args = tuple(_scrub(str(a)) for a in record.args)
        return True


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger("mcp_daemon")
log.addFilter(_ScrubFilter())


def load_key():
    """Read the API key from the 600-perm file. Returns '' if unavailable."""
    global _KEY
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
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        os.environ[var] = proxy


class Daemon:
    def __init__(self):
        self.session = None
        self.connected = asyncio.Event()
        self.check_now = asyncio.Event()
        self.lock = asyncio.Lock()
        self.stop = False
        self.backoff = 2.0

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
            self.backoff = min(self.backoff * 2, 60)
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
            async with streamable_http_client(URL, http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    info = session.server_info
                    log.info("connected: server=%s version=%s",
                             getattr(info, "name", "?"), getattr(info, "version", "?"))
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
        return [{"name": t.name, "description": t.description or ""}
                for t in res.tools]

    async def call_tool(self, name, arguments):
        for attempt in (1, 2):
            await self._wait_connected(CONNECT_WAIT if attempt == 1 else RETRY_WAIT)
            async with self.lock:
                session = self.session
                if session is None:
                    raise RuntimeError("MCP session not connected")
                try:
                    res = await asyncio.wait_for(
                        session.call_tool(name, arguments), timeout=CALL_TIMEOUT)
                except Exception as e:
                    # transport/session failure: wake the heartbeat so it
                    # reconnects promptly, then retry once on the new session
                    self.check_now.set()
                    log.warning("call %s failed (attempt %d): %s",
                                name, attempt, _scrub(str(e))[:200])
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
                    out.append({"type": getattr(c, "type", "?"),
                                "text": getattr(c, "text", "")})
            return out
        raise RuntimeError("unreachable")

    # -- socket server ---------------------------------------------------
    async def handle_conn(self, reader, writer):
        peer = "client"
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    await self._reply(writer, None, None, "invalid JSON")
                    continue
                req_id = req.get("id")
                try:
                    if req.get("list"):
                        result = await self.list_tools()
                        await self._reply(writer, req_id, result, None)
                    elif req.get("status"):
                        result = {"connected": self.connected.is_set(),
                                  "server": URL}
                        await self._reply(writer, req_id, result, None)
                    elif req.get("tool"):
                        log.info("call id=%s tool=%s", req_id, req.get("tool"))
                        result = await self.call_tool(
                            req["tool"], req.get("arguments") or {})
                        await self._reply(writer, req_id, result, None)
                        log.info("done id=%s tool=%s", req_id, req.get("tool"))
                    else:
                        await self._reply(writer, req_id, None, "unknown request")
                except Exception as e:
                    await self._reply(writer, req_id, None, _scrub(str(e))[:500])
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            log.warning("connection handler error: %s", _scrub(str(e))[:200])
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _reply(self, writer, req_id, result, error):
        msg = {"id": req_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        writer.write((json.dumps(msg) + "\n").encode())
        await writer.drain()

    async def serve(self):
        try:
            SOCK_PATH.unlink()
        except FileNotFoundError:
            pass
        server = await asyncio.start_unix_server(
            self.handle_conn, path=str(SOCK_PATH))
        os.chmod(SOCK_PATH, 0o600)
        log.info("listening on %s", SOCK_PATH)
        async with server:
            await server.serve_forever()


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
        try:
            SOCK_PATH.unlink()
        except FileNotFoundError:
            pass
        log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
