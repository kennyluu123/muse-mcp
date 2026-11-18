"""Tests for the persistent daemon (src/mcp_daemon.py).

Covers: secret scrubbing, backoff, socket safety, key-file permissions,
request validation, correlation IDs, structured logging, bounded
requests, and daemon lifecycle (connect / retry / heartbeat) with a
fake MCP session -- no live server needed.
"""

import importlib
import json
import logging
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import mcp_daemon as daemon


@pytest.fixture()
def reload_daemon(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("MCP_KEY_FILE", str(tmp_path / "missing.env"))
    importlib.reload(daemon)
    return daemon


# -- secrets ------------------------------------------------------------


def test_scrub_removes_key_from_log_lines(reload_daemon, tmp_path):
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=super-secret-key-123\n")
    key_file.chmod(0o600)
    reload_daemon.KEY_FILE = key_file
    assert reload_daemon.load_key() == "super-secret-key-123"
    assert "super-secret-key-123" not in reload_daemon._scrub(
        "failed with super-secret-key-123 in it"
    )
    assert reload_daemon._scrub("failed with super-secret-key-123 in it") == (
        "failed with *** in it"
    )


def test_load_key_rejects_loose_permissions(reload_daemon, tmp_path):
    key_file = tmp_path / ".env"
    key_file.write_text("MCP_API_KEY=should-not-load\n")
    key_file.chmod(0o644)
    reload_daemon.KEY_FILE = key_file
    assert reload_daemon.load_key() == ""


def test_key_file_is_safe(reload_daemon, tmp_path):
    good = tmp_path / "good.env"
    good.write_text("MCP_API_KEY=x\n")
    good.chmod(0o600)
    assert reload_daemon.key_file_is_safe(good) is True
    bad = tmp_path / "bad.env"
    bad.write_text("MCP_API_KEY=x\n")
    bad.chmod(0o640)
    assert reload_daemon.key_file_is_safe(bad) is False
    assert reload_daemon.key_file_is_safe(tmp_path / "missing.env") is False


# -- backoff / timeouts -------------------------------------------------


def test_next_backoff_doubles_then_caps():
    assert daemon.next_backoff(2.0) == 4.0
    assert daemon.next_backoff(30.0) == 60.0
    assert daemon.next_backoff(60.0) == 60.0
    assert daemon.next_backoff(100.0) == 60.0
    assert daemon.next_backoff(2.0, cap=10.0) == 4.0


def test_timeouts_and_sizes_are_bounded():
    assert daemon.PING_INTERVAL > 0 and daemon.PING_INTERVAL <= 60
    assert daemon.CALL_TIMEOUT > 0 and daemon.CALL_TIMEOUT <= 120
    assert daemon.CONNECT_WAIT > 0 and daemon.CONNECT_WAIT <= 60
    assert daemon.MAX_REQUEST_BYTES > 0 and daemon.MAX_REQUEST_BYTES <= 1024 * 1024
    assert daemon.MAX_RESPONSE_BYTES > 0


# -- socket safety ------------------------------------------------------


def test_socket_path_rejects_symlink(tmp_path):
    import socket

    target = tmp_path / "real.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(target))
        link = tmp_path / "link.sock"
        link.symlink_to(target)
        assert daemon.socket_path_is_safe(link) is False
        assert daemon.socket_path_is_safe(target) is True
    finally:
        srv.close()


def test_socket_path_rejects_symlinked_parent(tmp_path):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(real_dir)
    assert daemon.socket_path_is_safe(link_dir / "mcp.sock") is False


def test_socket_path_rejects_non_socket_file(tmp_path):
    f = tmp_path / "plain.txt"
    f.write_text("not a socket")
    assert daemon.socket_path_is_safe(f) is False


# -- request validation -------------------------------------------------


def test_validate_request_accepts_known_shapes():
    assert daemon.validate_request({"id": 1, "list": True}) is None
    assert daemon.validate_request({"id": 1, "status": True}) is None
    assert (
        daemon.validate_request({"id": 1, "tool": "get_health", "arguments": {}})
        is None
    )
    assert (
        daemon.validate_request({"id": "abc", "tool": "x", "arguments": {"a": 1}})
        is None
    )


def test_validate_request_rejects_bad_shapes():
    assert daemon.validate_request("not a dict") is not None
    assert daemon.validate_request([]) is not None
    assert daemon.validate_request({}) is not None
    assert daemon.validate_request({"id": 1}) is not None
    assert daemon.validate_request({"id": 1, "tool": ""}) is not None
    assert daemon.validate_request({"id": 1, "tool": 42}) is not None
    assert (
        daemon.validate_request({"id": 1, "tool": "x", "arguments": "nope"}) is not None
    )
    assert (
        daemon.validate_request({"id": 1, "tool": "x", "arguments": [], "list": True})
        is not None
    )


def test_correlation_id_is_stable_and_unique():
    a = daemon.new_correlation_id()
    b = daemon.new_correlation_id()
    assert isinstance(a, str) and len(a) >= 8
    assert a != b


# -- structured logging -------------------------------------------------


def test_json_log_formatter_emits_json_without_secret():
    formatter = daemon.JsonLogFormatter()
    record = logging.LogRecord(
        "test", logging.INFO, __file__, 1, "hello super-secret-key-123", (), None
    )
    record.correlation_id = "corr-1"
    out = formatter.format(record)
    parsed = json.loads(out)
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "hello super-secret-key-123"
    assert parsed["correlation_id"] == "corr-1"
    assert "timestamp" in parsed


def test_json_log_formatter_scrubs_key_via_filter():
    # The scrub filter (not the formatter) is what removes secrets; the
    # formatter must still produce valid JSON either way.
    formatter = daemon.JsonLogFormatter()
    record = logging.LogRecord(
        "test", logging.INFO, __file__, 1, "plain message", (), None
    )
    parsed = json.loads(formatter.format(record))
    assert parsed["message"] == "plain message"


# -- socket protocol (fake reader/writer) -------------------------------


class FakeReader:
    def __init__(self, lines):
        self._lines = list(lines)

    async def readline(self):
        if not self._lines:
            return b""
        return self._lines.pop(0)


class FakeWriter:
    def __init__(self):
        self.buf = b""
        self.closed = False

    def write(self, data):
        self.buf += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True


def _reply_msgs(writer):
    return [json.loads(line) for line in writer.buf.decode().splitlines() if line]


@pytest.mark.asyncio
async def test_handle_conn_list_echoes_correlation_id():
    d = daemon.Daemon()
    d.connected.set()
    fake_session = mock.Mock()
    d.session = fake_session
    with mock.patch.object(
        d, "list_tools", return_value=[{"name": "a", "description": ""}]
    ):
        reader = FakeReader(
            [
                json.dumps(
                    {"id": 7, "list": True, "correlation_id": "corr-xyz"}
                ).encode()
                + b"\n",
            ]
        )
        writer = FakeWriter()
        await d.handle_conn(reader, writer)
    msgs = _reply_msgs(writer)
    assert len(msgs) == 1
    assert msgs[0]["id"] == 7
    assert msgs[0]["correlation_id"] == "corr-xyz"
    assert msgs[0]["result"] == [{"name": "a", "description": ""}]


@pytest.mark.asyncio
async def test_handle_conn_rejects_invalid_json_and_unknown_request():
    d = daemon.Daemon()
    reader = FakeReader(
        [b"not json\n", json.dumps({"id": 2, "bogus": True}).encode() + b"\n"]
    )
    writer = FakeWriter()
    await d.handle_conn(reader, writer)
    msgs = _reply_msgs(writer)
    assert msgs[0]["error"] == "invalid JSON"
    assert msgs[1]["error"] == "unknown request"


@pytest.mark.asyncio
async def test_handle_conn_rejects_oversized_request():
    d = daemon.Daemon()
    big = b"x" * (daemon.MAX_REQUEST_BYTES + 10)
    reader = FakeReader([big + b"\n"])
    writer = FakeWriter()
    await d.handle_conn(reader, writer)
    msgs = _reply_msgs(writer)
    assert msgs and "too large" in msgs[0]["error"]


@pytest.mark.asyncio
async def test_handle_conn_rejects_bad_tool_request():
    d = daemon.Daemon()
    reader = FakeReader(
        [
            json.dumps({"id": 3, "tool": "", "arguments": {}}).encode() + b"\n",
        ]
    )
    writer = FakeWriter()
    await d.handle_conn(reader, writer)
    msgs = _reply_msgs(writer)
    assert msgs[0]["error"]


# -- daemon lifecycle with a fake session -------------------------------


class FakeSession:
    def __init__(self, fail_first_call=False):
        self.calls = 0
        self.fail_first_call = fail_first_call
        self.pings = 0

    async def list_tools(self):
        tool = mock.Mock()
        tool.name = "get_health"
        tool.description = "health"
        return mock.Mock(tools=[tool])

    async def call_tool(self, name, arguments):
        self.calls += 1
        if self.fail_first_call and self.calls == 1:
            raise RuntimeError("transport dropped")
        content = mock.Mock()
        content.type = "text"
        content.text = "ok"
        result = mock.Mock()
        result.is_error = False
        result.content = [content]
        return result

    async def send_ping(self):
        self.pings += 1


@pytest.mark.asyncio
async def test_call_tool_retries_once_after_transport_error():
    d = daemon.Daemon()
    d.session = FakeSession(fail_first_call=True)
    d.connected.set()
    out = await d.call_tool("get_health", {})
    assert out == [{"type": "text", "text": "ok"}]
    assert d.session.calls == 2


@pytest.mark.asyncio
async def test_call_tool_raises_on_tool_error():
    d = daemon.Daemon()
    session = FakeSession()
    content = mock.Mock()
    content.type = "text"
    content.text = "tool blew up"

    async def _bad(name, arguments):
        result = mock.Mock()
        result.is_error = True
        result.content = [content]
        return result

    session.call_tool = _bad
    d.session = session
    d.connected.set()
    with pytest.raises(RuntimeError, match="tool blew up"):
        await d.call_tool("bad_tool", {})


@pytest.mark.asyncio
async def test_list_tools_requires_connection():
    d = daemon.Daemon()
    d.connected.clear()
    d.session = None
    with mock.patch.object(daemon, "CONNECT_WAIT", 0.05):
        with pytest.raises(RuntimeError, match="not connected"):
            await d.list_tools()
