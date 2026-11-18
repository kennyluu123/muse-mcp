"""Shared fixtures: point the daemon at a temp run dir before import."""

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


@pytest.fixture(scope="session", autouse=True)
def _isolate_daemon_env(tmp_path_factory):
    run_dir = tmp_path_factory.mktemp("muse-mcp-run")
    os.environ["MCP_RUN_DIR"] = str(run_dir)
    os.environ["MCP_SERVER_URL"] = "http://127.0.0.1:9/mcp"
    os.environ["MCP_KEY_FILE"] = str(run_dir / "missing.env")
    os.environ.pop("MCP_API_KEY", None)
    os.environ.pop("MCP_BEARER_TOKEN", None)
    yield
