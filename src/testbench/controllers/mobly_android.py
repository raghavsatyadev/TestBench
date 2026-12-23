"""Mobly-backed SafeAndroidController with hardware guardrails (MIUI, Samsung, headless emu)."""

from __future__ import annotations

import re
import shlex
import subprocess
import time
from pathlib import Path

from mobly.controllers import android_device

from testbench.models import BenchConfig, DevicePolicy, DiscoveredDevice
from testbench.proc_util import run_with_timeout


class DeviceSafetyError(RuntimeError):
    """Raised when an operation violates a physical device safety guardrail."""


def discover_devices(
    cfg: BenchConfig, include_ignored: bool = False, raise_on_error: bool = False
) -> list[DiscoveredDevice]:
    """Run `adb devices -l` and attach DevicePolicy rules + lock status."""
    try:
        proc = subprocess.run(
            [cfg.tools.adb, "devices", "-l"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        if raise_on_error:
            raise
        return []
    if proc.returncode != 0:
        if raise_on_error:
            raise RuntimeError(f"adb devices failed (exit {proc.returncode}): {(proc.stderr or '').strip()}")
        return []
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
    try:
        proc = subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "window"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    out = proc.stdout or ""
    if "mDreamingLockscreen=true" in out or "isStatusBarKeyguard=true" in out or "mShowingLockscreen=true" in out:
        return True
    try:
        proc2 = subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "power"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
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
        self._saved_auto_rotate: str | None = None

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
        if self._saved_auto_rotate is None:
            try:
                proc = subprocess.run(
                    [self.adb, "-s", self.serial, "shell", "settings", "get", "system", "accelerometer_rotation"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                val = (proc.stdout or "").strip()
                if proc.returncode == 0 and val in ("0", "1"):
                    self._saved_auto_rotate = val
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            subprocess.run(
                [self.adb, "-s", self.serial, "shell", "settings", "put", "system", "accelerometer_rotation", "0"],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def restore_auto_rotate(self) -> None:
        """Restore the device's original accelerometer_rotation value saved before testing."""
        if self._saved_auto_rotate is None:
            return
        val = self._saved_auto_rotate
        self._saved_auto_rotate = None
        try:
            subprocess.run(
                [self.adb, "-s", self.serial, "shell", "settings", "put", "system", "accelerometer_rotation", val],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def go_home(self) -> None:
        try:
            subprocess.run([self.adb, "-s", self.serial, "shell", "input", "keyevent", "KEYCODE_HOME"], capture_output=True, timeout=8)
            time.sleep(0.8)
        except (OSError, subprocess.SubprocessError):
            pass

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

        cmd = (
            [_git_bash(), str(self.cfg.miui_install_script), self.serial, str(apk_path)]
            if self.policy.use_miui_install
            else [self.adb, "-s", self.serial, "install", "-r", "-t", str(apk_path)]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._install_failed = True
            return False, f"Install failed/timed out: {exc}"
        ok = proc.returncode == 0
        if not ok:
            self._install_failed = True
        return ok, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()

    def is_app_installed(self, package: str) -> bool:
        try:
            proc = subprocess.run(
                [self.adb, "-s", self.serial, "shell", "pm", "path", package],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            return "package:" in (proc.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return False

    def type_text_safe(self, text: str) -> None:
        """Word-by-word typing with KEYCODE_SPACE for Samsung Gboard; shell-quoted input elsewhere."""
        if not self.policy.gboard_word_by_word:
            escaped = shlex.quote(text.replace(" ", "%s"))
            subprocess.run([self.adb, "-s", self.serial, "shell", f"input text {escaped}"], timeout=15, check=True)
            return
        words = text.split(" ")
        for idx, word in enumerate(words):
            if word:
                quoted = shlex.quote(word)
                subprocess.run([self.adb, "-s", self.serial, "shell", f"input text {quoted}"], timeout=10, check=True)
            if idx < len(words) - 1:
                subprocess.run([self.adb, "-s", self.serial, "shell", "input", "keyevent", "KEYCODE_SPACE"], timeout=5, check=True)

    def measure_launch_ms_checked(self, package: str, component: str) -> tuple[bool, int | None, str]:
        """Start activity via `am start -W`, checking for errors and returning (ok, total_ms, msg)."""
        try:
            proc = subprocess.run(
                [self.adb, "-s", self.serial, "shell", "am", "start", "-W", "-n", component],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, None, f"am start timed out/failed for {component}: {exc}"
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        low = combined.lower()
        if proc.returncode != 0 or "error:" in low or "exception" in low or "does not exist" in low:
            return False, None, f"Failed to launch {component}: {combined[:300]}"
        m = re.search(r"TotalTime:\s*(\d+)", proc.stdout or "")
        return True, (int(m.group(1)) if m else None), combined

    def measure_launch_ms(self, package: str, component: str) -> int | None:
        """Start activity via `am start -W` and return TotalTime in milliseconds."""
        ok, ms, _ = self.measure_launch_ms_checked(package, component)
        return ms if ok else None


def _emu_cmd() -> str:
    emu_script = Path.home() / ".headless-emu" / "emu"
    if emu_script.exists():
        return f'"{emu_script.as_posix()}"'
    return "emu"


def _emulator_avd_name(adb: str, serial: str) -> str | None:
    """Return the AVD name for a running emulator serial, or None if unavailable."""
    for cmd in (
        [adb, "-s", serial, "shell", "getprop", "ro.boot.qemu.avd_name"],
        [adb, "-s", serial, "emu", "avd", "name"],
    ):
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8
            )
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip() and ln.strip() != "OK"]
            if lines:
                return lines[0]
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _wait_boot_completed(adb: str, serial: str, timeout_sec: int = 90) -> bool:
    """Wait until Android `sys.boot_completed` equals 1."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            proc = subprocess.run(
                [adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if (proc.stdout or "").strip() == "1":
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(2)
    return False


def _parse_emu_serial(stdout: str | None) -> str | None:
    """Extract the emulator serial printed by `emu up <avd>` (e.g. 'emulator-5554')."""
    matched: str | None = None
    for raw_line in (stdout or "").splitlines():
        tok = raw_line.strip()
        if re.fullmatch(r"emulator-\d+", tok):
            matched = tok
    return matched


def _stop_new_emulator(
    cfg: BenchConfig,
    avd_name: str,
    before_serials: set[str],
    hinted_serial: str | None = None,
) -> None:
    """Stop any emulator newly spawned by this start_headless_emulator call (never pre-existing ones)."""
    stopped: set[str] = set()
    if hinted_serial and hinted_serial not in before_serials:
        shutdown_headless_emulator(hinted_serial)
        stopped.add(hinted_serial)
    try:
        current = discover_devices(cfg, include_ignored=True)
    except Exception:
        current = []
    for d in current:
        is_emu = d.role in ("emulator", "wear_emulator") or d.serial.startswith("emulator-")
        if not is_emu or d.serial in before_serials or d.serial in stopped:
            continue
        running_avd = _emulator_avd_name(cfg.tools.adb, d.serial) if d.state == "device" else None
        if running_avd and running_avd.lower() == avd_name.lower():
            shutdown_headless_emulator(d.serial)
            stopped.add(d.serial)


def start_headless_emulator(cfg: BenchConfig, avd_name: str = "P10P") -> tuple[str | None, bool]:
    """Return (serial, started_here) for `avd_name`, reusing a matching running AVD or starting one."""
    try:
        initial_devices = discover_devices(cfg, include_ignored=True, raise_on_error=True)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None, False
    all_before = [
        d
        for d in initial_devices
        if d.role in ("emulator", "wear_emulator") or d.serial.startswith("emulator-")
    ]
    before_serials = {d.serial for d in all_before}
    for d in all_before:
        if d.state != "device":
            continue
        running_avd = _emulator_avd_name(cfg.tools.adb, d.serial)
        if running_avd and running_avd.lower() == avd_name.lower():
            return d.serial, False

    spawned_serial: str | None = None
    try:
        try:
            rc, stdout, _stderr, timed_out = run_with_timeout(
                [_git_bash(), "-lc", f"{_emu_cmd()} up {shlex.quote(avd_name)}"],
                timeout_sec=240,
            )
        except OSError:
            return None, False

        spawned_serial = _parse_emu_serial(stdout)
        if timed_out or rc != 0:
            _stop_new_emulator(cfg, avd_name, before_serials, hinted_serial=spawned_serial)
            return None, False

        if spawned_serial:
            started_here = spawned_serial not in before_serials
            if _wait_boot_completed(cfg.tools.adb, spawned_serial, timeout_sec=90):
                return spawned_serial, started_here
            if started_here:
                shutdown_headless_emulator(spawned_serial)
            return None, False

        # Fallback if a custom `emu up` succeeded (exit 0) without printing the serial:
        # only accept a device whose confirmed AVD name matches, and never kill unconfirmed serials.
        for _ in range(15):
            for d in discover_devices(cfg, include_ignored=True):
                is_emu = d.role in ("emulator", "wear_emulator") or d.serial.startswith("emulator-")
                if not is_emu or d.state != "device":
                    continue
                running_avd = _emulator_avd_name(cfg.tools.adb, d.serial)
                if not running_avd or running_avd.lower() != avd_name.lower():
                    continue
                started_here = d.serial not in before_serials
                if _wait_boot_completed(cfg.tools.adb, d.serial, timeout_sec=90):
                    return d.serial, started_here
                if started_here:
                    shutdown_headless_emulator(d.serial)
                return None, False
            time.sleep(2)

        _stop_new_emulator(cfg, avd_name, before_serials)
        return None, False
    except BaseException:
        _stop_new_emulator(cfg, avd_name, before_serials, hinted_serial=spawned_serial)
        raise


def ensure_headless_emulator(cfg: BenchConfig, avd_name: str = "P10P") -> str | None:
    """Return an active emulator serial matching `avd_name`, starting `emu up <avd>` if needed."""
    serial, _ = start_headless_emulator(cfg, avd_name)
    return serial


def shutdown_headless_emulator(serial: str) -> None:
    """Stop only the specified headless emulator serial."""
    try:
        subprocess.run(
            [_git_bash(), "-lc", f"{_emu_cmd()} down {shlex.quote(serial)}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        pass
