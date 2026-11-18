#!/usr/bin/env python3
"""SDK-based MCP client (official `mcp` Python SDK) for a streamable-HTTP
MCP server.

Usage:
  mcp_client.py list [url]
  mcp_client.py call <tool> '<json args>' [url]

Configuration (environment):
  MCP_SERVER_URL    default server URL (used when no URL argument is given)
  MCP_BEARER_TOKEN  bearer token, sent as Authorization + x-api-key
  MCP_API_KEY       same as MCP_BEARER_TOKEN
  MCP_KEY_FILE      file holding the API key (default ~/.config/muse-mcp/.env);
                    only loaded when the target URL is MCP_SERVER_URL, so the
                    key is never sent to any other server.
  MCP_TUNNEL_PROXY  tunnel proxy URL for Tailscale hosts on sandboxed VMs
                    (e.g. http://hatch-egress-proxy:3130); when unset and the
                    target is a 100.64.0.0/10 host, it is derived from the
                    egress proxy env var (same host, port 3130).
"""
import asyncio
import json
import os
import sys
import urllib.parse

import httpx2 as httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

SERVER_URL = os.environ.get("MCP_SERVER_URL", "")


def headers():
    h = {}
    token = (os.environ.get("MCP_BEARER_TOKEN")
             or os.environ.get("MCP_API_KEY")
             or os.environ.get("OMNIROUTE_API_KEY"))
    if token:
        h["Authorization"] = f"Bearer {token}"
        h["x-api-key"] = token
    return h


def _use_tunnel_proxy(url):
    """Tailnet hosts (100.64.0.0/10) on sandboxed VMs may need the tunnel
    proxy instead of the default egress proxy. Uses MCP_TUNNEL_PROXY when
    set; otherwise derives it from the egress proxy env var (same host,
    port 3130). Public hosts are left alone."""
    host = urllib.parse.urlparse(url).hostname or ""
    if not host.startswith("100."):
        return
    proxy = os.environ.get("MCP_TUNNEL_PROXY", "")
    if not proxy:
        for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            val = os.environ.get(var, "")
            if val:
                try:
                    parts = urllib.parse.urlparse(val)
                    proxy = f"http://{parts.hostname or 'hatch-egress-proxy'}:3130"
                    break
                except ValueError:
                    pass
    if not proxy:
        return
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        os.environ[key] = proxy


def load_env_file(url):
    """Load the API key from the key file (MCP_KEY_FILE, default
    ~/.config/muse-mcp/.env) when it is not already in the environment.
    Only for the configured server itself — never send that key to other
    servers."""
    if not SERVER_URL or url != SERVER_URL:
        return
    if (os.environ.get("MCP_BEARER_TOKEN") or os.environ.get("MCP_API_KEY")
            or os.environ.get("OMNIROUTE_API_KEY")):
        return
    path = os.path.expanduser(
        os.environ.get("MCP_KEY_FILE", "~/.config/muse-mcp/.env"))
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                for name in ("MCP_API_KEY=", "OMNIROUTE_API_KEY="):
                    if line.startswith(name):
                        os.environ["MCP_API_KEY"] = line.split("=", 1)[1].strip()
                        return
    except OSError:
        pass


async def run(url, args):
    async with httpx.AsyncClient(headers=headers(), timeout=60) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                if args[0] == "list":
                    res = await session.list_tools()
                    for t in res.tools:
                        print(f"{t.name} - {(t.description or '')[:120]}")
                    print(f"total: {len(res.tools)}")
                elif args[0] == "call":
                    name = args[1]
                    arguments = json.loads(args[2]) if len(args) > 2 else {}
                    res = await session.call_tool(name, arguments)
                    for c in res.content:
                        print(getattr(c, "text", c))
                    dump = res.model_dump() if hasattr(res, "model_dump") else {}
                    if dump.get("isError") or dump.get("is_error"):
                        raise SystemExit(1)
                else:
                    print("unknown command:", args[0], file=sys.stderr)
                    raise SystemExit(2)


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return
    url = SERVER_URL
    if args[-1].startswith("http"):
        url = args.pop()
    if not url:
        print("error: no server URL — pass it as the last argument or set "
              "MCP_SERVER_URL", file=sys.stderr)
        raise SystemExit(2)
    load_env_file(url)
    _use_tunnel_proxy(url)
    print(f"server: {url}", file=sys.stderr)
    asyncio.run(run(url, args))


if __name__ == "__main__":
    main()
