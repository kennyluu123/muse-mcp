#!/usr/bin/env python3
"""Thin CLI for the persistent MCP daemon (Unix socket, JSON-lines).

Usage:
  mcp_call.py list
  mcp_call.py status
  mcp_call.py <tool> '<json args>'

Talks to the daemon's socket; waits for the socket to appear (daemon just
started) and for the daemon's reply. Uses only the standard library.
"""

import json
import os
import socket
import sys
import time
from pathlib import Path

_sock_env = os.environ.get("MCP_SOCK_PATH", "")
# NB: Path("") is truthy, so check the string first — do not write
# Path(env) or <default>, it would resolve to "." when the env var is unset.
SOCK = _sock_env or str(Path(__file__).resolve().parent.parent / "run" / "mcp.sock")
SOCKET_WAIT = 30
REPLY_TIMEOUT = 90
MAX_REPLY_BYTES = 10 * 1024 * 1024  # 10 MiB: never buffer an unbounded reply
MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB per request line


def rpc(payload):
    data = (json.dumps(payload) + "\n").encode()
    if len(data) > MAX_REQUEST_BYTES:
        raise SystemExit("request too large")
    deadline = time.time() + SOCKET_WAIT
    while True:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(REPLY_TIMEOUT)
            s.connect(SOCK)
            break
        except (FileNotFoundError, ConnectionRefusedError):
            try:
                s.close()
            except Exception:
                pass
            if time.time() >= deadline:
                raise SystemExit(
                    "daemon socket not available (is muse-mcp.service running?)"
                )
            time.sleep(0.5)
    try:
        s.sendall(data)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_REPLY_BYTES:
                raise SystemExit("daemon reply too large")
        if not buf:
            raise SystemExit("daemon closed the connection without a reply")
        return json.loads(buf.split(b"\n", 1)[0])
    finally:
        s.close()


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return
    if args[0] == "list":
        res = rpc({"id": 1, "list": True})
        if "error" in res:
            print(f"error: {res['error']}", file=sys.stderr)
            raise SystemExit(1)
        for t in res["result"]:
            print(f"{t['name']} - {(t.get('description') or '')[:120]}")
        print(f"total: {len(res['result'])}")
    elif args[0] == "status":
        res = rpc({"id": 1, "status": True})
        if "error" in res:
            print(f"error: {res['error']}", file=sys.stderr)
            raise SystemExit(1)
        print(json.dumps(res["result"]))
    else:
        name = args[0]
        arguments = json.loads(args[1]) if len(args) > 1 else {}
        res = rpc({"id": 1, "tool": name, "arguments": arguments})
        if "error" in res:
            print(f"error: {res['error']}", file=sys.stderr)
            raise SystemExit(1)
        for c in res["result"]:
            if isinstance(c, dict) and c.get("type") == "text":
                print(c.get("text", ""))
            else:
                print(json.dumps(c))


if __name__ == "__main__":
    main()
