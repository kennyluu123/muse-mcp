"""Tests for the one-shot client (src/mcp_client.py).

TDD note: several helpers asserted here (is_tailnet_host, key-file
permission check) did not exist when the tests were written; they were
added to make the tests pass.
"""

import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "https://mcp.example.test/mcp")
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    monkeypatch.delenv("OMNIROUTE_API_KEY", raising=False)
    import mcp_client

    importlib.reload(mcp_client)
    return mcp_client


def test_headers_empty_without_token(client):
    assert client.headers() == {}


def test_headers_include_bearer_and_api_key(client, monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "secret-token-123")
    h = client.headers()
    assert h["Authorization"] == "Bearer secret-token-123"
    assert h["x-api-key"] == "secret-token-123"


def test_tailnet_host_is_cgnat_range(client):
    # 100.64.0.0/10 is 100.64.0.0 - 100.127.255.255
    assert client.is_tailnet_host("100.74.147.91") is True
    assert client.is_tailnet_host("100.97.147.62") is True
    assert client.is_tailnet_host("100.64.0.1") is True
    assert client.is_tailnet_host("100.127.255.255") is True


def test_tailnet_host_rejects_outside_cgnat(client):
    assert client.is_tailnet_host("100.128.0.1") is False
    assert client.is_tailnet_host("100.200.1.1") is False
    assert client.is_tailnet_host("100.63.255.255") is False
    assert client.is_tailnet_host("8.8.8.8") is False
    assert client.is_tailnet_host("example.com") is False
    assert client.is_tailnet_host("") is False


def test_tunnel_proxy_only_for_tailnet(client, monkeypatch):
    monkeypatch.setenv("MCP_TUNNEL_PROXY", "http://proxy.test:3130")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    client._use_tunnel_proxy("https://example.com/mcp")
    assert os.environ.get("HTTPS_PROXY") in (None, "")
    client._use_tunnel_proxy("http://100.74.147.91:20128/api/mcp/stream")
    assert os.environ.get("HTTPS_PROXY") == "http://proxy.test:3130"
    assert os.environ.get("https_proxy") == "http://proxy.test:3130"


def test_key_file_only_loaded_for_configured_server(client, monkeypatch, tmp_path):
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=from-file-token\n")
    key_file.chmod(0o600)
    monkeypatch.setenv("MCP_KEY_FILE", str(key_file))
    importlib.reload(client)
    # Other server: key must NOT be loaded.
    client.load_env_file("https://other.example.test/mcp")
    assert os.environ.get("MCP_API_KEY") is None
    # Configured server: key IS loaded.
    client.load_env_file("https://mcp.example.test/mcp")
    assert os.environ.get("MCP_API_KEY") == "from-file-token"


def test_key_file_with_0640_is_rejected_by_client(client, monkeypatch, tmp_path):
    # The one-shot client accepts 0600 only; 0640 is a service-only mode
    # and the client must never trust it (review point 1).
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=from-file-token\n")
    key_file.chmod(0o640)
    monkeypatch.setenv("MCP_KEY_FILE", str(key_file))
    importlib.reload(client)
    assert client.key_file_is_safe(key_file) is False
    client.load_env_file("https://mcp.example.test/mcp")
    assert os.environ.get("MCP_API_KEY") is None


def test_key_file_with_loose_permissions_is_rejected(client, monkeypatch, tmp_path):
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=from-file-token\n")
    key_file.chmod(0o644)
    monkeypatch.setenv("MCP_KEY_FILE", str(key_file))
    importlib.reload(client)
    # A world/group-readable key file must not be trusted.
    assert client.key_file_is_safe(key_file) is False
    client.load_env_file("https://mcp.example.test/mcp")
    assert os.environ.get("MCP_API_KEY") is None


def test_key_file_with_safe_permissions_is_accepted(client, tmp_path):
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=x\n")
    key_file.chmod(0o600)
    assert client.key_file_is_safe(key_file) is True
    missing = tmp_path / "nope.env"
    assert client.key_file_is_safe(missing) is False
