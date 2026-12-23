"""Shared subprocess helpers with reliable process-tree termination on Windows and POSIX."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path


def kill_process_tree(pid: int) -> None:
    """Terminate a process and all of its children (works for cmd.exe / shell=True on Windows)."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            os.killpg(pid, signal.SIGKILL)
        except Exception:
            pass


def run_with_timeout(
    cmd: str | list[str],
    *,
    cwd: Path | str | None = None,
    shell: bool = False,
    timeout_sec: int | float = 300,
) -> tuple[int, str, str, bool]:
    """Run a command and return (returncode, stdout, stderr, timed_out), killing the whole tree on timeout."""
    kwargs: dict[str, object] = {
        "cwd": str(cwd) if cwd is not None else None,
        "shell": shell,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode or 0, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired:
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except Exception:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except Exception:
            stdout, stderr = "", ""
        return -1, stdout or "", stderr or "", True
    except BaseException:
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        raise
