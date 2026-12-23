"""Static, unit, lint, and build verification driver with single-Gradle-build lock."""

from __future__ import annotations

import ctypes
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from testbench.proc_util import run_with_timeout


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lock_holder_alive(lock_file: Path) -> bool:
    try:
        raw = lock_file.read_text(encoding="utf-8").strip()
        if not raw.isdigit():
            return False
        return _pid_is_alive(int(raw))
    except OSError:
        return False


@contextmanager
def gradle_build_lock(lock_file: Path, poll_sec: float = 1.0, max_wait_sec: float = 900.0) -> Iterator[None]:
    """Enforce strictly one Gradle build at a time on this workstation (reclaiming stale locks)."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + max_wait_sec
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
        except FileExistsError:
            if not _lock_holder_alive(lock_file):
                try:
                    lock_file.unlink(missing_ok=True)
                    continue
                except OSError:
                    pass
            if time.time() > deadline:
                raise TimeoutError(f"Timed out waiting for Gradle lock: {lock_file}")
            time.sleep(poll_sec)
    try:
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_shell_command(cmd: str) -> str:
    """On Windows, route `bash ...` through Git Bash and `./gradlew` (start or after &&/;) through `gradlew.bat`."""
    stripped = cmd.lstrip()
    if os.name == "nt":
        if stripped.startswith("bash "):
            git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
            if git_bash.exists():
                return f'"{git_bash}" ' + stripped[5:]
        return re.sub(r"(^|(?:&&|;)\s*)\./gradlew(?=\s|$)", r"\1gradlew.bat", stripped)
    return cmd


def run_static_command(
    cmd: str,
    cwd: Path,
    lock_file: Path,
    needs_gradle_lock: bool = False,
    timeout_sec: int = 300,
) -> tuple[bool, str, str]:
    """Run a shell/Gradle/Python verification command quietly and return (ok, stdout, error)."""
    resolved_cmd = _resolve_shell_command(cmd)

    def _exec() -> tuple[bool, str, str]:
        rc, out, err_s, timed_out = run_with_timeout(
            resolved_cmd,
            cwd=cwd,
            shell=True,
            timeout_sec=timeout_sec,
        )
        if timed_out:
            return False, "", f"Command timed out after {timeout_sec}s: {cmd}"
        ok = rc == 0
        combined = (out + "\n" + err_s).strip()
        tail = "\n".join(combined.splitlines()[-60:])
        err = "" if ok else (tail or f"Command exited with code {rc}")
        return ok, tail, err

    if needs_gradle_lock:
        with gradle_build_lock(lock_file):
            return _exec()
    return _exec()
