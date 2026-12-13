from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from src.process_utils import run_with_timeout


@pytest.mark.skipif(os.name != "posix", reason="process-group termination is POSIX-specific")
def test_timeout_terminates_child_processes(tmp_path):
    child_marker = tmp_path / "child-survived"
    child_code = (
        "import pathlib,time; time.sleep(1.5); "
        f"pathlib.Path({str(child_marker)!r}).touch(); time.sleep(10)"
    )
    parent_code = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(10)"
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_with_timeout([sys.executable, "-c", parent_code], timeout=0.1)

    time.sleep(1.6)
    assert not child_marker.exists()


def test_timeout_preserves_partial_output_for_diagnostics(monkeypatch):
    import src.process_utils as process

    captured = {}

    class _TimedOutProcess:
        pid = 12345
        returncode = -9

        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired(["fake"], timeout, output=b"partial")
            return b"partial", b"terminated"

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(process.subprocess, "Popen", lambda *args, **kwargs: _TimedOutProcess())
    monkeypatch.setattr(process, "terminate_process_tree", lambda proc, **kwargs: captured.setdefault("proc", proc))

    with pytest.raises(subprocess.TimeoutExpired) as exc:
        run_with_timeout(["fake"], timeout=0.1, capture_output=True)

    assert exc.value.output == b"partial"
    assert exc.value.stderr == b"terminated"
    assert "proc" in captured
