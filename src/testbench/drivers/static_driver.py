"""Static, unit, lint, and build verification driver with single-Gradle-build lock."""

from __future__ import annotations

import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def gradle_build_lock(lock_file: Path, poll_sec: float = 1.0, max_wait_sec: float = 900.0) -> Iterator[None]:
    """Enforce strictly one Gradle build at a time on this workstation."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + max_wait_sec
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
        except FileExistsError:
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
    """On Windows, route `bash ...` through Git Bash and `./gradlew ...` through `gradlew.bat`."""
    stripped = cmd.lstrip()
    if os.name == "nt":
        if stripped.startswith("bash "):
            git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
            if git_bash.exists():
                return f'"{git_bash}" ' + stripped[5:]
        if stripped.startswith("./gradlew "):
            return "gradlew.bat " + stripped[10:]
        if stripped == "./gradlew":
            return "gradlew.bat"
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
        try:
            proc = subprocess.run(
                resolved_cmd,
                cwd=str(cwd),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            ok = proc.returncode == 0
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            tail = "\n".join(combined.splitlines()[-60:])
            err = "" if ok else (tail or f"Command exited with code {proc.returncode}")
            return ok, tail, err
        except subprocess.TimeoutExpired:
            return False, "", f"Command timed out after {timeout_sec}s: {cmd}"

    if needs_gradle_lock:
        with gradle_build_lock(lock_file):
            return _exec()
    return _exec()
