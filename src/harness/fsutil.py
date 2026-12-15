"""File-system helpers that also work on Windows.

Git marks its object files read-only; on Windows shutil.rmtree then fails with
PermissionError [WinError 5]. rmtree_force clears the read-only bit and retries,
and waits briefly for files another process is still closing.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path


def _on_error(func, path, _exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass  # handled by the retry loop below


def rmtree_force(path: str | Path, attempts: int = 5) -> None:
    p = Path(path)
    for i in range(attempts):
        if not p.exists():
            return
        if sys.version_info >= (3, 12):
            shutil.rmtree(p, onexc=lambda f, q, e: _on_error(f, q, e))
        else:
            shutil.rmtree(p, onerror=_on_error)
        if not p.exists():
            return
        time.sleep(0.5 * (i + 1))  # a process may still be closing a file (Windows)
    if p.exists():
        raise PermissionError(f"could not delete {p}; is a process still using it?")


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a process and every process it started (product apps started by the harness)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        subprocess.run(["pkill", "-TERM", "-P", str(proc.pid)], capture_output=True)  # its product apps
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
