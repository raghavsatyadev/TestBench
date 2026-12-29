"""One-command Safe Release Check: build, headless smoke test, then install on phones only if green."""

from __future__ import annotations

import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from testbench.controllers.mobly_android import (
    SafeAndroidController,
    discover_devices,
    shutdown_headless_emulator,
    start_headless_emulator,
)
from testbench.drivers.build_driver import build_android_apk, select_apk_for_device
from testbench.drivers.journey_runner import JourneyRunner
from testbench.models import (
    BenchConfig,
    DiscoveredDevice,
    DriverKind,
    FlowRunResult,
    FlowSpec,
    FlowStep,
    ProjectConfig,
    SuiteRunSummary,
    Verdict,
)
from testbench.reporting.html_report import generate_reports
from testbench.session import apply_phase_c


FLOW_ID = "release_check_smoke"
_TASK_MISSING = re.compile(r"task\b.*\bnot found|cannot locate tasks", re.IGNORECASE)


class _CrashTrackingRunner(JourneyRunner):
    """Remembers a crash from any attempt, so a clean retry cannot hide it."""

    crashed = False

    def _run_once(self, *args: Any, **kwargs: Any) -> FlowRunResult:
        res = super()._run_once(*args, **kwargs)
        self.crashed = self.crashed or res.crash_detected
        return res


def _smoke_flow(project_id: str) -> FlowSpec:
    actions = ("launch", "assert_foreground", "swipe_up", "swipe_down", "assert_foreground")
    return FlowSpec(
        id=FLOW_ID,
        project_id=project_id,
        name="Release launch + scroll smoke",
        journey="release_smoke",
        driver=DriverKind.ANDROIDWORLD,
        variant="prod",
        steps=[FlowStep(action=a) for a in actions],
    )


def _build(cfg: BenchConfig, project: ProjectConfig, variant: str) -> tuple[dict[str, Any], Path | None]:
    ok, apk, msg = build_android_apk(cfg, project, variant=variant, timeout_sec=1200)
    return {"variant": variant, "ok": ok, "apk": str(apk) if apk else None, "msg": msg}, apk


def _find_emulator(cfg: BenchConfig) -> DiscoveredDevice | None:
    return next(
        (d for d in discover_devices(cfg) if d.role == "emulator" and d.state == "device"),
        None,
    )


def _stop_emulator(serial: str) -> None:
    """Stop only the emulator this check started, leaving any others running."""
    shutdown_headless_emulator(serial)


def _install_on_phones(cfg: BenchConfig, apk: Path) -> list[dict[str, Any]]:
    installs: list[dict[str, Any]] = []
    for dev in discover_devices(cfg):
        if dev.role != "physical" or dev.state != "device" or dev.ignored:
            continue
        try:
            ctrl = SafeAndroidController(cfg, dev.serial)
            ok, msg = ctrl.install_apk(select_apk_for_device(apk, ctrl))
        except (OSError, subprocess.SubprocessError) as exc:
            ok, msg = False, str(exc)
        installs.append({"serial": dev.serial, "device": dev.display_name, "ok": ok, "msg": msg[-300:]})
    return installs


def _error_result(project: ProjectConfig, started: datetime, message: str) -> FlowRunResult:
    """Report row for a check that failed before the smoke test could run."""
    now = datetime.now()
    return FlowRunResult(
        flow_id=FLOW_ID,
        project_id=project.id,
        project_name=project.name,
        flow_name="Safe release check",
        journey="release_smoke",
        driver=DriverKind.ANDROIDWORLD.value,
        device_serial="host",
        device_name="Windows Host",
        started_at=started,
        finished_at=now,
        duration_sec=round((now - started).total_seconds(), 2),
        runner_verdict=Verdict.ERROR,
        final_verdict=Verdict.ERROR,
        error_message=message,
    )


def run_safe_release_check(
    cfg: BenchConfig,
    project_id: str,
    release_variant: str = "ProdRelease",
    avd_name: str = "P10P",
    keep_emulator: bool = False,
    allow_no_phones: bool = False,
) -> dict[str, Any]:
    """Build DevDebug + release, smoke the release APK on an emulator, install on phones only on green."""
    out: dict[str, Any] = {
        "ok": False,
        "project_id": project_id,
        "dev_build": None,
        "release_build": None,
        "smoke_result": None,
        "phone_installs": [],
        "report_html": None,
        "error": None,
    }
    project = cfg.projects.get(project_id)
    if project is None or project.android is None:
        out["error"] = (
            f"Unknown project '{project_id}'." if project is None else f"{project.name} has no Android module."
        )
        return out

    started = datetime.now()
    run_date = started.strftime("%Y-%m-%d")
    run_id = f"release-check-{project_id}-{started.strftime('%H%M%S')}"
    reports_root = cfg.root_dir / "reports"
    run_dir = reports_root / run_date / run_id

    smoke: FlowRunResult | None = None
    devices_seen: list[DiscoveredDevice] = []
    started_serial: str | None = None

    try:
        # 1. Build both variants before touching any device
        out["dev_build"], _ = _build(cfg, project, "DevDebug")
        if not out["dev_build"]["ok"]:
            raise RuntimeError(f"DevDebug build failed: {out['dev_build']['msg']}")
        out["release_build"], apk = _build(cfg, project, release_variant)
        if (
            release_variant == "ProdRelease"
            and not out["release_build"]["ok"]
            and _TASK_MISSING.search(out["release_build"]["msg"])
        ):
            release_variant = "GitRelease"
            out["release_build"], apk = _build(cfg, project, release_variant)
        if not out["release_build"]["ok"] or apk is None:
            raise RuntimeError(f"{release_variant} build failed: {out['release_build']['msg']}")

        # 2. Headless emulator + release install
        emulator = _find_emulator(cfg)
        if emulator is None:
            emu_serial, started_here = start_headless_emulator(cfg, avd_name)
            if started_here:
                started_serial = emu_serial
            emulator = (
                next((d for d in discover_devices(cfg) if d.serial == emu_serial and d.state == "device"), None)
                if emu_serial
                else _find_emulator(cfg)
            )
            if emulator is None:
                raise RuntimeError(
                    f"No phone emulator available after starting {avd_name} "
                    "(a running Wear emulator blocks auto-start; stop it and retry)."
                )
        devices_seen.append(emulator)
        ctrl = SafeAndroidController(cfg, emulator.serial)
        ok, msg = ctrl.install_apk(select_apk_for_device(apk, ctrl))
        if not ok:
            raise RuntimeError(f"Release APK install failed on emulator: {msg[-600:]}")
        # The runner falls back to the dev app if prod is missing, which would smoke the wrong APK
        if not ctrl.is_app_installed(project.android.app_id_prod):
            raise RuntimeError(f"Release APK did not install package {project.android.app_id_prod}.")

        # 3. Launch + scroll zero-crash smoke test
        smoke_flow = _smoke_flow(project_id)
        runner = _CrashTrackingRunner(cfg)
        smoke = runner.run_flow(project, smoke_flow, run_dir / "artifacts", device=emulator)
        if runner.crashed and smoke.final_verdict in (Verdict.PASS, Verdict.FLAKY):
            smoke.final_verdict = Verdict.FAIL
            smoke.crash_detected = True
            smoke.error_message = "An earlier smoke attempt crashed."

        # Free RAM by stopping the emulator we started before running Phase C blind video audit
        if started_serial and not keep_emulator:
            try:
                _stop_emulator(started_serial)
            except (OSError, subprocess.SubprocessError):
                pass
            started_serial = None

        phase_c_summary = SuiteRunSummary(
            run_id=run_id,
            run_date=run_date,
            started_at=started,
            finished_at=datetime.now(),
            duration_sec=smoke.duration_sec,
            tier="full_release",
            devices_seen=devices_seen,
            results=[smoke],
            report_dir=str(run_dir),
        )
        apply_phase_c(cfg, phase_c_summary, {(project_id, smoke_flow.id): smoke_flow}, audit_video=True, explain_failures=True)
        out["smoke_result"] = smoke.model_dump(mode="json")

        # 4. Strict PASS gate (no FLAKY, no crash, no FALSE_GREEN), then install on phones
        if smoke.final_verdict != Verdict.PASS or smoke.crash_detected:
            reason = smoke.error_message or smoke.final_verdict.value
            raise RuntimeError(f"Smoke test not green, phones untouched: {reason}")
        out["phone_installs"] = _install_on_phones(cfg, apk)
        devices_seen.extend(
            d for d in discover_devices(cfg) if d.serial in {i["serial"] for i in out["phone_installs"]}
        )
        failed = [i["device"] for i in out["phone_installs"] if not i["ok"]]
        if failed:
            out["error"] = f"Smoke passed, but install failed on: {', '.join(failed)}"
        elif not out["phone_installs"] and not allow_no_phones:
            out["error"] = "Smoke passed, but no physical phone is connected (pass --allow-no-phones to allow)."
        else:
            out["ok"] = True
    except Exception as exc:  # any failure must still stop the emulator and produce a report
        out["error"] = str(exc)
    finally:
        if started_serial and not keep_emulator:
            try:
                _stop_emulator(started_serial)
            except (OSError, subprocess.SubprocessError):
                pass

    finished = datetime.now()
    report_results: list[FlowRunResult] = [
        smoke or _error_result(project, started, out["error"] or "Release check failed.")
    ]
    for inst in out["phone_installs"]:
        iv = Verdict.PASS if inst["ok"] else Verdict.ERROR
        report_results.append(
            FlowRunResult(
                flow_id="release_check_install",
                project_id=project.id,
                project_name=project.name,
                flow_name=f"Release APK install ({release_variant})",
                journey="release_smoke",
                driver=DriverKind.ANDROIDWORLD.value,
                device_serial=str(inst["serial"]),
                device_name=str(inst["device"]),
                started_at=started,
                finished_at=finished,
                duration_sec=0.0,
                runner_verdict=iv,
                final_verdict=iv,
                error_message="" if inst["ok"] else f"Install failed: {inst['msg']}",
            )
        )
    if smoke and not out["phone_installs"] and not allow_no_phones and out["error"]:
        report_results.append(_error_result(project, started, out["error"]))
    summary = SuiteRunSummary(
        run_id=run_id,
        run_date=run_date,
        started_at=started,
        finished_at=finished,
        duration_sec=round((finished - started).total_seconds(), 2),
        tier="full_release",
        devices_seen=devices_seen,
        results=report_results,
        report_dir=str(run_dir),
    )
    run_html, _ = generate_reports(reports_root, summary)
    out["report_html"] = str(run_html)
    return out
