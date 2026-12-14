"""protobuf must stay on a patched release even though librespot pins 3.20.1.

librespot 0.0.10 declares protobuf==3.20.1 (PYSEC-2026-899/-1805/-1806), so it is
installed with --no-deps from requirements-nodeps.txt and its generated _pb2
modules run on the pure-Python backend.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([^\s;#]+)", line.strip())
        if m:
            pins[m.group(1).lower()] = m.group(2)
    return pins


def test_protobuf_pinned_to_patched_release() -> None:
    pins = _pins(ROOT / "requirements-tier0.txt")
    assert pins.get("protobuf") == "6.33.5"
    assert "librespot" not in pins, "librespot must be installed --no-deps, not resolved"
    assert "protobuf" not in _pins(ROOT / "requirements.txt"), "daemon image must not carry the Tier0 protobuf stack"


def test_librespot_installed_without_deps_with_its_runtime_deps_pinned() -> None:
    nodeps = _pins(ROOT / "requirements-nodeps.txt")
    assert nodeps == {"librespot": "0.0.10"}
    pins = _pins(ROOT / "requirements-tier0.txt")
    for dep in ("defusedxml", "pycryptodomex", "pyogg", "websocket-client", "zeroconf"):
        assert dep in pins, f"librespot runtime dep {dep} not pinned"


def test_tier0_image_installs_nodeps_and_uses_pure_python_protobuf() -> None:
    dockerfile = (ROOT / "Dockerfile.daemon").read_text()
    assert "pip install --no-cache-dir --no-deps -r requirements-nodeps.txt" in dockerfile
    assert "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python" in dockerfile


def test_daemon_image_respects_the_pinned_ytdlp_version() -> None:
    dockerfile = (ROOT / "Dockerfile.daemon").read_text()
    pins = _pins(ROOT / "requirements.txt")
    assert pins.get("yt-dlp") == "2026.11.23"
    assert "pip install --no-cache-dir --upgrade yt-dlp" not in dockerfile


def test_publish_workflow_verifies_ytdlp_pin_in_built_production_image() -> None:
    workflow = (ROOT / ".github/workflows/docker-publish.yml").read_text()
    assert "Verify pinned yt-dlp version in production image" in workflow
    assert 'importlib.metadata.version("yt-dlp")' in workflow
    assert 're.match(r"^yt-dlp(?:\\[[^]]+\\])?==([^;\\s#]+)", line)' in workflow


def test_ci_audits_the_installed_environment_and_tests_with_librespot() -> None:
    # `pip-audit -r` would resolve librespot's declared protobuf==3.20.1 pin;
    # audit what is actually installed instead.
    audit = (ROOT / ".github/workflows/dependency-audit.yml").read_text()
    assert "pip install --no-deps -r requirements-nodeps.txt" in audit
    assert "pip-audit -r requirements.txt" not in audit
    tests = (ROOT / ".github/workflows/python-tests.yml").read_text()
    assert tests.count("pip install --no-deps -r requirements-nodeps.txt") == tests.count("pip install -r requirements.txt")
    assert "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION: python" in tests


def test_librespot_import_forces_pure_python_protobuf() -> None:
    import subprocess
    import sys

    code = (
        "import os; os.environ.pop('PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION', None)\n"
        "from src.ingestion import downloader\n"
        "downloader._ensure_librespot_available()\n"
        "print(os.environ.get('PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION'))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                         env={**__import__("os").environ, "SKIP_BACKGROUND_STARTUP": "1"})
    assert out.stdout.strip().splitlines()[-1] == "python", out.stderr[-500:]
