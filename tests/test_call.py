"""Tests for the thin daemon CLI (src/mcp_call.py)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import mcp_call


def test_reply_size_is_bounded():
    assert mcp_call.MAX_REPLY_BYTES > 0
    assert mcp_call.MAX_REPLY_BYTES <= 64 * 1024 * 1024


def test_socket_wait_and_reply_timeout_are_bounded():
    assert 0 < mcp_call.SOCKET_WAIT <= 60
    assert 0 < mcp_call.REPLY_TIMEOUT <= 120


def test_sock_path_from_env(monkeypatch):
    monkeypatch.setenv("MCP_SOCK_PATH", "/tmp/custom/mcp.sock")
    import importlib

    importlib.reload(mcp_call)
    assert mcp_call.SOCK == "/tmp/custom/mcp.sock"


def test_sock_path_defaults_to_repo_run_dir(monkeypatch):
    monkeypatch.delenv("MCP_SOCK_PATH", raising=False)
    import importlib

    importlib.reload(mcp_call)
    assert mcp_call.SOCK.endswith("run/mcp.sock")
