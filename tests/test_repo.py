"""Repo-level acceptance tests for issue #1: packaging, metadata,
license, CI, security docs and systemd hardening. These assert on
files, not on behaviour -- they are the checklist from the issue,
made executable.
"""

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_pyproject_exists_with_metadata():
    p = REPO / "pyproject.toml"
    assert p.exists(), "pyproject.toml missing"
    data = tomllib.loads(p.read_text())
    project = data["project"]
    assert project["name"] == "muse-mcp"
    assert "requires-python" in project
    assert project["requires-python"].startswith(">=")
    # Python 3.12+ (the daemon and SDK need it)
    assert "3.12" in project["requires-python"]
    deps = project["dependencies"]
    assert any(d.startswith("mcp==") for d in deps), (
        "mcp must be pinned exactly, not mcp>=2.3.0"
    )
    assert "scripts" in project or "gui-scripts" in project, (
        "console entry points expected"
    )


def test_requirements_matches_pyproject_pin():
    req = (REPO / "requirements.txt").read_text()
    assert "mcp==" in req
    data = tomllib.loads((REPO / "pyproject.toml").read_text())
    pinned = [d for d in data["project"]["dependencies"] if d.startswith("mcp==")][0]
    assert pinned in req, "requirements.txt and pyproject.toml pins must agree"


def test_license_exists_and_is_mit():
    lic = REPO / "LICENSE"
    assert lic.exists()
    text = lic.read_text()
    assert "MIT License" in text
    assert "Permission is hereby granted" in text


def test_contributing_and_security_docs_exist():
    assert (REPO / "CONTRIBUTING.md").exists()
    assert "contribut" in (REPO / "CONTRIBUTING.md").read_text().lower()
    sec = REPO / "SECURITY.md"
    assert sec.exists()
    text = sec.read_text().lower()
    for keyword in ("api key", "socket", "permission", "timeout", "reconnect"):
        assert keyword in text, f"SECURITY.md must discuss {keyword}"


def test_release_policy_documented():
    readme = (REPO / "README.md").read_text()
    assert "version" in readme.lower()
    assert "CHANGELOG" in readme or "release" in readme.lower()


def test_ci_workflow_exists():
    wf = REPO / ".github" / "workflows" / "ci.yml"
    assert wf.exists()
    text = wf.read_text()
    assert "pytest" in text
    assert "ruff" in text
    assert "push" in text
    assert "pull_request" in text


def test_systemd_unit_is_hardened():
    unit = (REPO / "systemd" / "muse-mcp.service").read_text()
    for directive in (
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=",
        "ProtectHome=",
        "WorkingDirectory=",
        "Restart=on-failure",
    ):
        assert directive in unit, f"systemd unit missing {directive}"
    # Resource limits must be present and finite.
    assert re.search(r"MemoryMax=\d+[KMG]", unit)
    assert re.search(r"CPUQuota=\d+%", unit)
    # Must not run as root by default.
    assert re.search(r"^User=\S+", unit, re.M)


def test_dev_dependencies_declared():
    data = tomllib.loads((REPO / "pyproject.toml").read_text())
    dev = data.get("dependency-groups", {}).get("dev", [])
    text = " ".join(dev)
    assert "pytest" in text
    assert "ruff" in text


def test_key_file_modes_are_documented_consistently():
    """Review point 1: the two accepted modes must be stated the same
    way in README, SECURITY.md and the skill, with no 0640 claim for
    direct/client use."""
    for path in (
        REPO / "README.md",
        REPO / "SECURITY.md",
        REPO / "skill" / "muse-mcp" / "SKILL.md",
    ):
        text = path.read_text()
        assert "0600" in text, f"{path} must state the 0600 direct-use mode"
        assert "0640" in text, f"{path} must state the 0640 service mode"
        assert "muse-mcp" in text
    sec = (REPO / "SECURITY.md").read_text()
    assert "other group" in sec.lower() or "any other group" in sec.lower()


def test_systemd_unit_readwrite_paths_cover_run_dir():
    """Review point 3: ProtectSystem=strict must not lock the daemon
    out of its own run directory (socket + log), including the
    fallback /var/lib/muse-mcp/run used on host-owned VMs."""
    unit = (REPO / "systemd" / "muse-mcp.service").read_text()
    assert "ReadWritePaths=" in unit
    assert "run" in unit
    assert "ProtectHome=read-only" in unit
    assert "User=muse-mcp" in unit


def test_install_script_documents_every_permission_change():
    """Review point 4: install must not silently broaden permissions.
    The script must contain a permission-changes section and a
    --dry-run mode that prints planned changes without applying them."""
    script = (REPO / "scripts" / "muse-mcp-util.sh").read_text()
    assert "Permission changes" in script
    assert "dry-run" in script or "dry_run" in script
    # No blanket recursive world-readable chmod on the venv.
    assert "chmod -R o+rX" not in script
    assert "chmod -R o+r" not in script
