"""Phase A Gradle APK builder & safe device installer (DevDebug / ProdRelease / GitRelease)."""

from __future__ import annotations

from pathlib import Path
import subprocess

from testbench.controllers.mobly_android import SafeAndroidController
from testbench.drivers.static_driver import run_static_command
from testbench.models import BenchConfig, ProjectConfig
from testbench.settings_store import resolve_project_dir


VARIANT_TASKS = {
    "DevDebug": ("assembleDevDebug", "dev/debug"),
    "ProdRelease": ("assembleProdRelease", "prod/release"),
    "GitRelease": ("assembleGitRelease", "git/release"),
}


def find_built_apk(gradle_root: Path, module: str, variant: str) -> Path | None:
    """Locate the assembled APK for a module + variant (strictly matched to the requested variant)."""
    mod_dir = gradle_root / module.lstrip(":").replace(":", "/")
    apk_root = mod_dir / "build" / "outputs" / "apk"
    if not apk_root.exists():
        return None
    _, sub = VARIANT_TASKS.get(variant, ("", ""))
    if sub:
        candidate_dir = apk_root / Path(sub)
        if candidate_dir.exists():
            apks = sorted(candidate_dir.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
            if apks:
                return apks[0]
        # Never silently fall back to another variant's folder when a known variant folder is missing
        return None
    # Custom variant name: match against relative path under apk_root
    v_low = variant.lower()
    for p in sorted(apk_root.rglob("*.apk"), key=lambda x: x.stat().st_mtime, reverse=True):
        rel = p.relative_to(apk_root).as_posix().lower().replace("/", "").replace("-", "").replace("_", "")
        if v_low in rel:
            return p
    return None


_KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")


def select_apk_for_device(apk: Path, ctrl: SafeAndroidController) -> Path:
    """Pick the ABI-matching sibling APK for a device when Gradle produced ABI splits."""
    siblings = sorted(apk.parent.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
    if len(siblings) <= 1:
        return apk
    abis: list[str] = []
    for prop in ("ro.product.cpu.abilist", "ro.product.cpu.abi"):
        try:
            proc = subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "getprop", prop],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                abis = [a.strip().lower() for a in proc.stdout.strip().split(",") if a.strip()]
                if abis:
                    break
        except (OSError, subprocess.SubprocessError):
            continue
    for abi in abis:
        for candidate in siblings:
            if abi in candidate.name.lower():
                return candidate
    for candidate in siblings:
        low = candidate.name.lower()
        if "universal" in low or not any(k in low for k in _KNOWN_ABIS):
            return candidate
    return apk


def build_android_apk(
    cfg: BenchConfig,
    project: ProjectConfig,
    variant: str = "DevDebug",
    timeout_sec: int = 600,
) -> tuple[bool, Path | None, str]:
    """Build an Android APK quietly under the single-Gradle-build lock (no detached daemons)."""
    if not project.android:
        return False, None, f"{project.name} has no Android module configured."
    task_name, _ = VARIANT_TASKS.get(variant, (f"assemble{variant}", ""))
    gradle_root = resolve_project_dir(cfg.workspace_root, project.path) / (project.gradle_dir or ".")
    gradlew = "./gradlew" if (gradle_root / "gradlew").exists() else "gradlew.bat"
    cmd = (
        f"{gradlew} {project.android.module}:{task_name} "
        "--no-daemon -Pkotlin.compiler.execution.strategy=in-process -q"
    )
    ok, stdout, err = run_static_command(
        cmd=cmd,
        cwd=gradle_root,
        lock_file=cfg.root_dir / "tmp" / "gradle.lock",
        needs_gradle_lock=True,
        timeout_sec=timeout_sec,
    )
    if not ok:
        return False, None, err or stdout
    apk = find_built_apk(gradle_root, project.android.module, variant)
    if not apk:
        return False, None, f"Build succeeded but APK not found under {gradle_root}/{project.android.module}/build/outputs/apk"
    return True, apk, f"Built {apk.name}"


def build_and_install_project(
    cfg: BenchConfig,
    project: ProjectConfig,
    serials: list[str],
    variants: list[str],
    controllers: dict[str, SafeAndroidController] | None = None,
) -> list[dict[str, object]]:
    """Build requested variants sequentially and install safely on each target device."""
    ctrls = controllers if controllers is not None else {}
    report: list[dict[str, object]] = []
    for variant in variants:
        ok, apk, msg = build_android_apk(cfg, project, variant=variant)
        entry: dict[str, object] = {
            "project": project.name,
            "variant": variant,
            "build_ok": ok,
            "apk": str(apk) if apk else None,
            "build_msg": msg,
            "installs": [],
        }
        if ok and apk:
            for serial in serials:
                ctrl = ctrls.setdefault(serial, SafeAndroidController(cfg, serial))
                i_ok, i_msg = ctrl.install_apk(select_apk_for_device(apk, ctrl))
                entry["installs"].append(  # type: ignore[union-attr]
                    {"serial": serial, "device": ctrl.policy.display_name, "ok": i_ok, "msg": i_msg[:220]}
                )
        report.append(entry)
    return report
