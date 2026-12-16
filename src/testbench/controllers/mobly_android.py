"""Mobly-backed SafeAndroidController with hardware guardrails (MIUI, Samsung, headless emu)."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from mobly.controllers import android_device

from testbench.models import BenchConfig, DevicePolicy, DiscoveredDevice


class DeviceSafetyError(RuntimeError):
    """Raised when an operation violates a physical device safety guardrail."""


def discover_devices(cfg: BenchConfig, include_ignored: bool = False) -> list[DiscoveredDevice]:
    """Run `adb devices -l` and attach DevicePolicy rules + lock status."""
    proc = subprocess.run(
        [cfg.tools.adb, "devices", "-l"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    found: list[DiscoveredDevice] = []
    for raw_line in (proc.stdout or "").splitlines()[1:]:
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        ignored = any(re.match(pat, serial) for pat in cfg.ignored_serial_patterns)
        if ignored and not include_ignored:
            continue

        matched_policy: DevicePolicy | None = None
        for policy in cfg.devices.values():
            if re.match(policy.serial_match, serial):
                matched_policy = policy
                break

        locked = is_device_locked(cfg.tools.adb, serial) if state == "device" else None
        found.append(
            DiscoveredDevice(
                serial=serial,
                state=state,
                model=meta.get("model", "unknown"),
                product=meta.get("product", "unknown"),
                policy_id=matched_policy.id if matched_policy else None,
                display_name=matched_policy.display_name if matched_policy else f"{meta.get('model', serial)}",
                role=matched_policy.role if matched_policy else ("emulator" if serial.startswith("emulator-") else "physical"),
                allow_destructive=matched_policy.allow_destructive if matched_policy else serial.startswith("emulator-"),
                ignored=ignored,
                locked=locked,
            )
        )
    return found


def is_device_locked(adb: str, serial: str) -> bool:
    """Return True if the device's keyguard / lockscreen is currently showing."""
    proc = subprocess.run(
        [adb, "-s", serial, "shell", "dumpsys", "window"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    out = proc.stdout or ""
    if "mDreamingLockscreen=true" in out or "isStatusBarKeyguard=true" in out or "mShowingLockscreen=true" in out:
        return True
    proc2 = subprocess.run(
        [adb, "-s", serial, "shell", "dumpsys", "power"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if "mWakefulness=Asleep" in (proc2.stdout or "") or "Display Power: state=OFF" in (proc2.stdout or ""):
        return True
    return False


def _git_bash() -> str:
    gb = Path("C:/Program Files/Git/bin/bash.exe")
    return str(gb) if gb.exists() else "bash"


class SafeAndroidController:
    """Wraps Mobly's AndroidDevice with strict MIUI, Samsung, and emulator safety rules."""

    def __init__(self, cfg: BenchConfig, serial: str, policy: DevicePolicy | None = None) -> None:
        self.cfg = cfg
        self.serial = serial
        self.policy = policy or self._match_policy(serial)
        self.adb = cfg.tools.adb
        self._mobly_ad: android_device.AndroidDevice | None = None
        self._install_failed = False

    def _match_policy(self, serial: str) -> DevicePolicy:
        for pol in self.cfg.devices.values():
            if re.match(pol.serial_match, serial):
                return pol
        return DevicePolicy(
            id="ad_hoc",
            serial_match=re.escape(serial),
            display_name=serial,
            role="emulator" if serial.startswith("emulator-") else "physical",
            allow_destructive=serial.startswith("emulator-"),
            allow_uninstall=serial.startswith("emulator-"),
        )

    @property
    def mobly_device(self) -> android_device.AndroidDevice:
        """Lazily bind a real Google Mobly AndroidDevice controller."""
        if self._mobly_ad is None:
            self._mobly_ad = android_device.AndroidDevice(self.serial)
        return self._mobly_ad

    def prepare_for_test(self) -> tuple[bool, str]:
        """Unlock Mi 11X Pro automatically or verify Samsung is unlocked; keep rotation off."""
        if self.policy.auto_unlock_script and is_device_locked(self.adb, self.serial):
            script = Path(self.policy.auto_unlock_script)
            if script.exists():
                subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                    capture_output=True,
                    timeout=30,
                )
                time.sleep(1.5)

        if self.policy.require_unlocked_screen and is_device_locked(self.adb, self.serial):
            return False, f"{self.policy.display_name} is locked — unlock it before running physical flows."

        if self.policy.role in ("emulator", "wear_emulator"):
            for sh_cmd in (
                ["svc", "power", "stayon", "true"],
                ["input", "keyevent", "KEYCODE_WAKEUP"],
                ["wm", "dismiss-keyguard"],
            ):
                try:
                    subprocess.run([self.adb, "-s", self.serial, "shell", *sh_cmd], capture_output=True, timeout=8)
                except Exception:
                    pass

        self.disable_auto_rotate()
        return True, "ready"

    def disable_auto_rotate(self) -> None:
        subprocess.run(
            [self.adb, "-s", self.serial, "shell", "settings", "put", "system", "accelerometer_rotation", "0"],
            capture_output=True,
            timeout=10,
        )

    def clear_app_data(self, package: str) -> None:
        """Clear app data ONLY on emulators (hard-blocked on logged-in physical phones)."""
        if not self.policy.allow_destructive:
            raise DeviceSafetyError(
                f"Blocked destructive pm clear on {self.policy.display_name} ({self.serial}); "
                "fresh-install flows only run on emulators."
            )
        subprocess.run([self.adb, "-s", self.serial, "shell", "pm", "clear", package], check=True, timeout=15)

    def install_apk(self, apk_path: Path) -> tuple[bool, str]:
        """Install an APK safely (miui-install.sh for Mi 11X Pro, adb install -r -t elsewhere)."""
        if self.policy.stop_after_install_failure and self._install_failed:
            return False, f"Halted installs on {self.policy.display_name} after prior failure (MIUI safety)."

        if self.policy.use_miui_install:
            proc = subprocess.run(
                [_git_bash(), str(self.cfg.miui_install_script), self.serial, str(apk_path)],
                capture_output=True,
                text=True,
                timeout=90,
            )
        else:
            proc = subprocess.run(
                [self.adb, "-s", self.serial, "install", "-r", "-t", str(apk_path)],
                capture_output=True,
                text=True,
                timeout=90,
            )
        ok = proc.returncode == 0
        if not ok:
            self._install_failed = True
        return ok, (proc.stdout + "\n" + proc.stderr).strip()

    def is_app_installed(self, package: str) -> bool:
        proc = subprocess.run(
            [self.adb, "-s", self.serial, "shell", "pm", "path", package],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return "package:" in (proc.stdout or "")

    def type_text_safe(self, text: str) -> None:
        """Word-by-word typing with KEYCODE_SPACE for Samsung Gboard; normal input elsewhere."""
        if not self.policy.gboard_word_by_word:
            escaped = text.replace(" ", "%s")
            subprocess.run([self.adb, "-s", self.serial, "shell", "input", "text", escaped], timeout=15)
            return
        words = text.split(" ")
        for idx, word in enumerate(words):
            if word:
                subprocess.run([self.adb, "-s", self.serial, "shell", "input", "text", word], timeout=10)
            if idx < len(words) - 1:
                subprocess.run([self.adb, "-s", self.serial, "shell", "input", "keyevent", "KEYCODE_SPACE"], timeout=5)

    def measure_launch_ms(self, package: str, component: str) -> int | None:
        """Start activity via `am start -W` and return TotalTime in milliseconds."""
        proc = subprocess.run(
            [self.adb, "-s", self.serial, "shell", "am", "start", "-W", "-n", component],
            capture_output=True,
            text=True,
            timeout=25,
        )
        m = re.search(r"TotalTime:\s*(\d+)", proc.stdout or "")
        return int(m.group(1)) if m else None


def _emu_cmd() -> str:
    emu_script = Path.home() / ".headless-emu" / "emu"
    if emu_script.exists():
        return f'"{emu_script.as_posix()}"'
    return "emu"


def ensure_headless_emulator(cfg: BenchConfig, avd_name: str = "P10P") -> str | None:
    """Return an active emulator serial, starting `emu up <avd>` if none is running."""
    for d in discover_devices(cfg):
        if d.role in ("emulator", "wear_emulator") and d.state == "device":
            return d.serial
    subprocess.run([_git_bash(), "-lc", f"{_emu_cmd()} up {avd_name}"], capture_output=True, text=True, timeout=180)
    for _ in range(15):
        for d in discover_devices(cfg):
            if d.role in ("emulator", "wear_emulator") and d.state == "device":
                return d.serial
        time.sleep(2)
    return None


def shutdown_headless_emulators() -> None:
    """Stop all running headless emulators to free RAM before Phase C local LLM auditing."""
    subprocess.run(
        [_git_bash(), "-lc", f'for s in $({_emu_cmd()} ls 2>/dev/null | awk "{{print \\$1}}" | grep "^emulator-"); do {_emu_cmd()} down "$s"; done'],
        capture_output=True,
        text=True,
        timeout=60,
    )
