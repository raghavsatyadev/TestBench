"""Component-targeted log collector for Android (logcat + AppKit diagnostics), Desktop, and Web."""

from __future__ import annotations

import re
import subprocess
from datetime import datetime
from pathlib import Path

from testbench.controllers.android_world import AndroidWorldClient

_REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(token|password|secret|api[_-]?key|auth)\s*[:=]\s*[^\s,;\"']+", re.IGNORECASE), r"\1=[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[EMAIL_REDACTED]"),
]


def redact_sensitive(text: str) -> str:
    """Apply LogRedactor-compatible scrubbing so secrets/emails never leak into HTML reports."""
    out = text
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


class ComponentLogCollector:
    """Captures time-windowed, component-scoped logs for a single flow."""

    def __init__(self, adb_path: str, android_world: AndroidWorldClient | None = None) -> None:
        self.adb = adb_path
        self.aw = android_world
        self._start_ts: str | None = None

    def mark_start(self, serial: str | None = None) -> None:
        """Record exact device clock timestamp so only this flow's logs are collected."""
        if serial:
            try:
                proc = subprocess.run(
                    [self.adb, "-s", serial, "shell", "date '+%m-%d %H:%M:%S.000'"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                ts = (proc.stdout or "").strip()
                if proc.returncode == 0 and re.match(r"^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3}$", ts):
                    self._start_ts = ts
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        self._start_ts = datetime.now().strftime("%m-%d %H:%M:%S.000")

    def collect_android_logs(
        self,
        serial: str,
        package: str,
        component_tags: list[str],
        out_path: Path,
    ) -> dict[str, int | bool | str]:
        """Pull time-windowed logcat filtered by app PID + component tags + crashes + AppKit diagnostics."""
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [self.adb, "-s", serial, "logcat", "-d", "-v", "threadtime"]
        if self._start_ts:
            cmd.extend(["-T", self._start_ts])
        else:
            cmd.extend(["-t", "600"])

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
            raw_lines = (proc.stdout or "").splitlines()
        except (OSError, subprocess.SubprocessError):
            raw_lines = []

        try:
            pid_proc = subprocess.run(
                [self.adb, "-s", serial, "shell", "pidof", package],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            pids = set((pid_proc.stdout or "").strip().split())
        except (OSError, subprocess.SubprocessError):
            pids = set()

        pkg_low = package.lower()
        pkg_re = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(pkg_low)}(?![A-Za-z0-9_.])")
        needles = [t.lower() for t in component_tags if t]
        needles.extend([pkg_low, "androidruntime", "fatal exception", "anr in", "strictmode"])

        kept: list[str] = []
        error_count = 0
        crash_detected = False

        for idx, line in enumerate(raw_lines):
            low = line.lower()
            pid_match = any(f" {pid} " in line for pid in pids) if pids else False
            tag_match = any(n in low for n in needles)
            if pid_match or tag_match:
                kept.append(line)
                if " e " in low or " f " in low or "fatal exception" in low or "androidruntime" in low:
                    error_count += 1
                if "fatal exception" in low:
                    # Only count FATAL EXCEPTION if it belongs to this package (check PID or next line's Process:)
                    next_low = raw_lines[idx + 1].lower() if idx + 1 < len(raw_lines) else ""
                    if pid_match or pkg_re.search(low) or (
                        "process:" in next_low and bool(pkg_re.search(next_low))
                    ):
                        crash_detected = True
                elif "androidruntime" in low and "process:" in low and pkg_re.search(low):
                    crash_detected = True

        # Also check crash buffer scoped to this flow's start timestamp
        crash_dump = self.aw.get_last_crash(serial, package, since_ts=self._start_ts) if self.aw else ""
        crash_low = crash_dump.lower()
        has_real_crash = bool(
            crash_dump.strip()
            and "no crash" not in crash_low
            and any(k in crash_low for k in ("fatal", "exception", "sigsegv", "sigabrt", "backtrace", "process:"))
            and pkg_re.search(crash_low)
        )
        if has_real_crash:
            crash_detected = True
            kept.append("\n=== CRASH BUFFER (AndroidWorld / logcat -b crash) ===")
            kept.extend(crash_dump.splitlines())

        # Attempt to pull AppKit diagnostics-core logs on debug builds (safe no-op on release builds)
        diag_lines = self._pull_appkit_diagnostics(serial, package)
        if diag_lines:
            kept.append("\n=== APPKIT DIAGNOSTICS LOGS ===")
            kept.extend(diag_lines)

        final_text = redact_sensitive("\n".join(kept[-1200:]))
        out_path.write_text(final_text, encoding="utf-8")
        return {
            "path": str(out_path),
            "lines": len(kept),
            "error_count": error_count,
            "crash_detected": crash_detected,
        }

    def _pull_appkit_diagnostics(self, serial: str, package: str) -> list[str]:
        """Pull AppKit DiagnosticsManager logs from debug app files/diagnostics directory."""
        if not package.endswith(".debug"):
            return []
        try:
            proc = subprocess.run(
                [
                    self.adb, "-s", serial, "shell",
                    f"run-as {package} sh -c 'ls -t files/diagnostics/*.log 2>/dev/null | head -n 1 | xargs -r tail -n 120'",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.splitlines()
        return []

    def write_text_logs(self, lines: list[str], out_path: Path) -> dict[str, int | bool | str]:
        """Save Web/Desktop/Static component logs with consistent redaction and error counting."""
        out_path.parent.mkdir(parents=True, exist_ok=True)
        text = redact_sensitive("\n".join(lines[-1200:]))
        out_path.write_text(text, encoding="utf-8")
        err_count = sum(1 for l in lines if any(k in l.lower() for k in ("[error]", "[pageerror]", "[http 5", "[http 4", "exception", "traceback")))
        return {
            "path": str(out_path),
            "lines": len(lines),
            "error_count": err_count,
            "crash_detected": any("traceback" in l.lower() or "pageerror" in l.lower() for l in lines),
        }
