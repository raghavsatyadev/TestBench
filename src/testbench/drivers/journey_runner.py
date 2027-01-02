"""Unified atomic flow runner coordinating Mobly, AndroidWorld, Maestro, Artemis, CUA, and Playwright."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from typing import Any

from testbench.capture.artifact_validator import validate_flow_artifacts
from testbench.capture.logs import ComponentLogCollector
from testbench.capture.perf import collect_android_perf_metrics, reset_gfxinfo
from testbench.capture.recorder import AndroidVideoRecorder, transcode_to_mp4
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.controllers.mobly_android import DeviceSafetyError, SafeAndroidController
from testbench.controllers.server_fixture import ServerFixtureManager
from testbench.controllers.web_playwright import resolve_storage_state, run_web_flow
from testbench.drivers.android_steps import run_androidworld_steps
from testbench.drivers.desktop_runner import run_desktop_flow
from testbench.drivers.maestro_driver import run_maestro_flow
from testbench.drivers.static_driver import run_static_command
from testbench.settings_store import resolve_project_dir
from testbench.models import (
    A11yAuditResult, BenchConfig, DiscoveredDevice, DriverKind, FlowRunResult,
    FlowSpec, Precondition, ProjectConfig, SelectorHealSuggestion, StepRecord, Verdict,
)


class JourneyRunner:
    """Executes one atomic FlowSpec with isolated video, screenshots, and component logs."""

    def __init__(self, cfg: BenchConfig, privacy_blur_all: bool = False) -> None:
        self.cfg = cfg
        self.privacy_blur_all = privacy_blur_all
        self.aw = AndroidWorldClient(adb_path=cfg.tools.adb)
        self.cua = DesktopCuaController(cfg)
        self.artemis = ArtemisBridge(cfg.workspace_root, cfg.tools.artemis_dir)
        self.servers = ServerFixtureManager(cfg.workspace_root)
        self.lock_file = cfg.root_dir / "tmp" / "gradle.lock"
        self._android_ctrls: dict[str, SafeAndroidController] = {}

    def _get_android_ctrl(self, serial: str) -> SafeAndroidController:
        if serial not in self._android_ctrls:
            self._android_ctrls[serial] = SafeAndroidController(self.cfg, serial)
        return self._android_ctrls[serial]

    def _quick_result(
        self, project: ProjectConfig, flow: FlowSpec, started: datetime,
        verdict: Verdict, message: str, device_serial: str, device_name: str,
    ) -> FlowRunResult:
        now = datetime.now()
        return FlowRunResult(
            flow_id=flow.id,
            project_id=project.id,
            project_name=project.name,
            flow_name=flow.name,
            journey=flow.journey,
            driver=flow.driver.value,
            device_serial=device_serial,
            device_name=device_name,
            started_at=started,
            finished_at=now,
            duration_sec=round((now - started).total_seconds(), 2),
            runner_verdict=verdict,
            final_verdict=verdict,
            error_message=message,
        )

    def run_flow(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        device: DiscoveredDevice | None = None,
        retries: int = 1,
        capture_retries: int = 2,
    ) -> FlowRunResult:
        """Run a flow (1x flake retry on failure) and review artifacts with up to 2 extra capture passes."""
        max_passes = 1 + max(retries, capture_retries)
        capture_passes = 0
        flake_retries_used = 0
        had_failure = False
        first_failure: FlowRunResult | None = None
        last_result: FlowRunResult | None = None

        for pass_idx in range(1, max_passes + 1):
            attempt_dir = artifacts_dir if pass_idx == 1 else artifacts_dir / f"pass_{pass_idx}"
            res = self._run_once(project, flow, attempt_dir, device)
            res.attempts = pass_idx
            if res.final_verdict in (Verdict.SKIPPED, Verdict.ERROR):
                if last_result is not None and last_result.runner_verdict == Verdict.PASS:
                    last_result.attempts = pass_idx
                    note = f"Capture retry pass {pass_idx} {res.final_verdict.value}: {res.error_message}"
                    last_result.artifact_audit.issues.append(note)
                    last_result.metrics["capture_retry_note"] = note
                    return last_result
                if had_failure and first_failure is not None:
                    first_failure.attempts = pass_idx
                    first_failure.error_message = (
                        (first_failure.error_message + "\n" if first_failure.error_message else "")
                        + f"Retry pass {pass_idx} {res.final_verdict.value}: {res.error_message}"
                    )
                    return first_failure
                return res

            capture_passes += 1
            res.artifact_audit = validate_flow_artifacts(
                flow, res, ffmpeg_bin=self.cfg.tools.ffmpeg, capture_attempts=capture_passes
            )
            last_result = res

            artifacts_clean = res.artifact_audit.status == "OK"
            if res.runner_verdict == Verdict.PASS:
                if had_failure:
                    res.final_verdict = Verdict.FLAKY
                if artifacts_clean or capture_passes > capture_retries:
                    return res
                continue

            # Failing test: any retry after a FAIL counts toward flake detection
            had_failure = True
            if first_failure is None:
                first_failure = res
            if not artifacts_clean and capture_passes <= capture_retries:
                continue
            if flow.driver != DriverKind.STATIC_CMD and flake_retries_used < retries:
                flake_retries_used += 1
                continue
            return res

        assert last_result is not None
        return last_result

    def _run_once(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        device: DiscoveredDevice | None,
    ) -> FlowRunResult:
        started = datetime.now()
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        shots_dir = artifacts_dir / "screenshots"
        shots_dir.mkdir(parents=True, exist_ok=True)

        dev_serial = device.serial if device else flow.target_surface
        dev_name = device.display_name if device else f"Windows Host ({flow.target_surface})"

        # Guardrail: never run destructive / fresh_install flows on physical logged-in phones
        if device and (flow.destructive or flow.precondition == Precondition.FRESH_INSTALL):
            if not device.allow_destructive:
                return self._quick_result(
                    project, flow, started, Verdict.SKIPPED,
                    "Skipped destructive/fresh-install flow on physical logged-in phone (runs on emulator only).",
                    dev_serial, dev_name,
                )

        if flow.driver == DriverKind.STATIC_CMD:
            return self._run_static(project, flow, artifacts_dir, started)
        if flow.driver == DriverKind.WEB_PLAYWRIGHT:
            return self._run_web(project, flow, artifacts_dir, started)
        if flow.driver == DriverKind.DESKTOP_CUA:
            return self._run_desktop(project, flow, artifacts_dir, started)
        if flow.driver in (DriverKind.MAESTRO, DriverKind.ARTEMIS, DriverKind.ANDROIDWORLD):
            return self._run_android(project, flow, artifacts_dir, device, started)
        return self._quick_result(
            project, flow, started, Verdict.ERROR,
            f"Driver '{flow.driver.value}' has no executor in journey_runner (use 'tb mobly-paired' for mobly_paired).",
            dev_serial, dev_name,
        )

    def _run_static(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        started: datetime,
    ) -> FlowRunResult:
        cmd = (flow.command or "").strip()
        if not cmd:
            return self._quick_result(
                project, flow, started, Verdict.ERROR, "Static flow is missing a command.", "host", "Windows Host"
            )
        proj_dir = resolve_project_dir(self.cfg.workspace_root, project.path)
        cwd = proj_dir / project.gradle_dir if (project.gradle_dir and "gradlew" in cmd) else proj_dir
        needs_lock = "gradlew" in cmd
        ok, stdout, err = run_static_command(
            cmd=cmd,
            cwd=cwd,
            lock_file=self.lock_file,
            needs_gradle_lock=needs_lock,
            timeout_sec=flow.timeout_sec,
        )
        collector = ComponentLogCollector(self.cfg.tools.adb)
        log_lines = [f"[STATIC] exit={'0' if ok else '1'} cmd={cmd}", *stdout.splitlines()]
        log_info = collector.write_text_logs(log_lines, artifacts_dir / "component.log")
        finished = datetime.now()
        verdict = Verdict.PASS if ok else Verdict.FAIL
        return FlowRunResult(
            flow_id=flow.id,
            project_id=project.id,
            project_name=project.name,
            flow_name=flow.name,
            journey=flow.journey,
            driver=flow.driver.value,
            device_serial="host",
            device_name="Windows Host",
            started_at=started,
            finished_at=finished,
            duration_sec=round((finished - started).total_seconds(), 2),
            runner_verdict=verdict,
            final_verdict=verdict,
            error_message=err,
            runner_stdout=stdout,
            component_log_file=str(log_info["path"]),
            component_log_lines=int(log_info["lines"]),
            error_log_count=int(log_info["error_count"]),
            crash_detected=bool(log_info["crash_detected"]),
        )

    def _run_web(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        started: datetime,
    ) -> FlowRunResult:
        assert project.web is not None
        state = resolve_storage_state(self.cfg.root_dir, flow.storage_state)
        if state and not state.exists():
            srv_ok, srv_msg = False, f"No saved sign-in at {state}. Run `uv run tb web-login -p {project.id}`."
        else:
            srv_ok, srv_msg = self.servers.ensure_web_server(project)
        if not srv_ok:
            verdict = Verdict.SKIPPED if state and not state.exists() else Verdict.FAIL
            return self._quick_result(project, flow, started, verdict, srv_msg, "web-server", "Web Server Fixture")

        srv_mark = self.servers.mark_start(project.id)
        mobile = (
            flow.viewport == "mobile"
            if flow.viewport is not None
            else ("mobile" in flow.id.lower() or "pwa" in flow.id.lower())
        )
        out = run_web_flow(
            web=project.web,
            project_root=resolve_project_dir(self.cfg.workspace_root, project.path),
            steps=flow.steps,
            artifacts_dir=artifacts_dir,
            mobile_viewport=mobile,
            storage_state=state,
            viewport_size=flow.viewport_size,
        )
        vp = out.get("viewport") or ({"width": 412, "height": 916} if mobile else {"width": 1366, "height": 860})
        video_file: str | None = None
        if out.get("video_file"):
            mp4 = transcode_to_mp4(Path(out["video_file"]), artifacts_dir / "recording.mp4", self.cfg.tools.ffmpeg)
            video_file = str(mp4)

        srv_logs = self.servers.collect_logs(project.id, srv_mark)
        all_logs = [
            f"=== SERVER FIXTURE ===\n{srv_msg}",
            *srv_logs,
            "\n=== CONSOLE ===",
            *out["console_logs"],
            "\n=== NETWORK >=400 ===",
            *out["network_errors"],
        ]
        collector = ComponentLogCollector(self.cfg.tools.adb)
        log_info = collector.write_text_logs(all_logs, artifacts_dir / "component.log")
        finished = datetime.now()
        verdict = Verdict.PASS if out["ok"] else Verdict.FAIL
        return FlowRunResult(
            flow_id=flow.id,
            project_id=project.id,
            project_name=project.name,
            flow_name=flow.name,
            journey=flow.journey,
            driver=flow.driver.value,
            device_serial="web-mobile" if mobile else "web-desktop",
            device_name=f"Playwright {'Mobile' if mobile else 'Desktop'} ({vp['width']}x{vp['height']})",
            started_at=started,
            finished_at=finished,
            duration_sec=round((finished - started).total_seconds(), 2),
            runner_verdict=verdict,
            final_verdict=verdict,
            error_message=out["error"],
            runner_stdout=out["stdout"],
            component_log_file=str(log_info["path"]),
            component_log_lines=int(log_info["lines"]),
            error_log_count=int(log_info["error_count"]),
            crash_detected=bool(log_info["crash_detected"]),
            video_file=video_file,
            screenshots=out["screenshots"],
            step_records=[StepRecord.model_validate(s) for s in out.get("step_records", [])],
            a11y_audit=A11yAuditResult.model_validate(out["a11y_audit"]) if out.get("a11y_audit") else A11yAuditResult(),
        )

    def _run_desktop(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        started: datetime,
    ) -> FlowRunResult:
        return run_desktop_flow(self.cfg, self.cua, project, flow, artifacts_dir, started)

    def _run_android(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        device: DiscoveredDevice | None,
        started: datetime,
    ) -> FlowRunResult:
        assert project.android is not None
        if device is None:
            return self._quick_result(
                project, flow, started, Verdict.SKIPPED,
                "No compatible Android device or emulator available.", "none", "No Android Device Available",
            )

        ctrl = self._get_android_ctrl(device.serial)
        ready, ready_msg = ctrl.prepare_for_test()
        if not ready:
            return self._quick_result(
                project, flow, started, Verdict.SKIPPED, ready_msg, device.serial, device.display_name
            )

        result: FlowRunResult | None = None
        try:
            app_id = project.android.app_id_dev if flow.variant == "dev" else project.android.app_id_prod
            if not ctrl.is_app_installed(app_id):
                return self._quick_result(
                    project, flow, started, Verdict.SKIPPED,
                    f"Variant '{flow.variant}' ({app_id}) is not installed on {device.display_name}. Build/install first.",
                    device.serial, device.display_name,
                )

            if flow.precondition == Precondition.DESKTOP_SERVER_READY and project.desktop:
                srv_ok, srv_msg = self.cua.ensure_app_ready(project.desktop)
                if not srv_ok:
                    return self._quick_result(
                        project, flow, started, Verdict.SKIPPED,
                        f"Paired Desktop server not ready: {srv_msg}", device.serial, device.display_name,
                    )

            if flow.precondition == Precondition.FRESH_INSTALL:
                try:
                    ctrl.clear_app_data(app_id)
                except DeviceSafetyError as exc:
                    return self._quick_result(
                        project, flow, started, Verdict.SKIPPED, str(exc), device.serial, device.display_name
                    )

            collector = ComponentLogCollector(self.cfg.tools.adb, self.aw)
            collector.mark_start(device.serial)
            reset_gfxinfo(self.cfg.tools.adb, device.serial, app_id)
            recorder = AndroidVideoRecorder(
                device.serial, artifacts_dir / "recording.mp4", self.cfg.tools.scrcpy, self.cfg.tools.adb, self.cfg.tools.ffmpeg
            )
            flow_t0 = time.monotonic()

            shots: list[str] = []
            stdout = ""
            err = ""
            ok = True
            metrics: dict[str, Any] = {"app_id": app_id}
            vid: Path | None = None
            ui_dump_path = artifacts_dir / "ui_dump.xml"

            try:
                try:
                    # Otherwise the video opens on whatever app was left on screen and the audit reports it.
                    ctrl.go_home()
                    recorder.start()
                    flow_t0 = time.monotonic()
                    if flow.driver == DriverKind.MAESTRO:
                        if not flow.maestro_flow:
                            ok, err = False, "Maestro flow is missing 'maestro_flow'."
                        else:
                            flow_path = self._resolve_maestro_path(project, flow.maestro_flow)
                            ok, stdout, err = run_maestro_flow(
                                self.cfg.tools.maestro, device.serial, flow_path, app_id, ctrl.policy,
                                flow.timeout_sec, adb_bin=self.cfg.tools.adb,
                            )
                    elif flow.driver == DriverKind.ARTEMIS:
                        if not flow.artemis_goal:
                            ok, err = False, "Artemis flow is missing 'artemis_goal'."
                        elif not self.aw.open_app(device.serial, app_id):
                            ok, err = False, f"Failed to launch {app_id} for Artemis goal."
                        else:
                            time.sleep(2.0)
                            res = self.artemis.run_goal(device.serial, flow.artemis_goal, flow.timeout_sec)
                            ok, stdout, err = bool(res["ok"]), str(res["stdout"]), str(res["error"])
                    elif flow.driver == DriverKind.ANDROIDWORLD:
                        ok, stdout, err, step_shots, step_metrics = run_androidworld_steps(
                            self.aw, ctrl, app_id, flow, artifacts_dir / "screenshots", cfg=self.cfg, flow_t0=flow_t0
                        )
                        shots.extend(step_shots)
                        metrics.update(step_metrics)
                    else:
                        ok, err = False, f"Unsupported Android driver '{flow.driver.value}'."
                finally:
                    try:
                        vid = recorder.stop()
                    except Exception as exc:
                        vid = None
                        metrics.setdefault("capture_warnings", []).append(f"recorder.stop: {exc}")
                    if recorder.truncation_note:
                        metrics["recording_note"] = recorder.truncation_note
            finally:
                try:
                    final_shot = artifacts_dir / "screenshots" / "final_screen.png"
                    if self.aw.screenshot(device.serial, final_shot):
                        shots.append(str(final_shot))
                except Exception as exc:
                    metrics.setdefault("capture_warnings", []).append(f"final_screenshot: {exc}")
                try:
                    metrics.update(collect_android_perf_metrics(self.cfg.tools.adb, device.serial, app_id))
                except Exception as exc:
                    metrics.setdefault("capture_warnings", []).append(f"perf_metrics: {exc}")
                try:
                    self.aw.get_ui_dump(device.serial, ui_dump_path)
                except Exception as exc:
                    metrics.setdefault("capture_warnings", []).append(f"ui_dump: {exc}")

            step_records = [StepRecord.model_validate(s) for s in metrics.pop("_step_records", [])]
            healed = [SelectorHealSuggestion.model_validate(s) for s in metrics.pop("_healed_selectors", [])]
            log_info = collector.collect_android_logs(
                serial=device.serial,
                package=app_id,
                component_tags=flow.component_tags or project.component_tags,
                out_path=artifacts_dir / "component.log",
            )
            if log_info["crash_detected"]:
                ok = False
                err = (err + "\n" if err else "") + f"Fatal crash detected in {app_id} logs."

            finished = datetime.now()
            verdict = Verdict.PASS if ok else Verdict.FAIL
            final_verdict = Verdict.FLAKY if (verdict == Verdict.PASS and healed) else verdict
            ui_dump_file = str(ui_dump_path) if ui_dump_path.is_file() else None
            result = FlowRunResult(
                flow_id=flow.id,
                project_id=project.id,
                project_name=project.name,
                flow_name=flow.name,
                journey=flow.journey,
                driver=flow.driver.value,
                device_serial=device.serial,
                device_name=device.display_name,
                started_at=started,
                finished_at=finished,
                duration_sec=round((finished - started).total_seconds(), 2),
                runner_verdict=verdict,
                final_verdict=final_verdict,
                error_message=err,
                runner_stdout=stdout,
                component_log_file=str(log_info["path"]),
                component_log_lines=int(log_info["lines"]),
                error_log_count=int(log_info["error_count"]),
                crash_detected=bool(log_info["crash_detected"]),
                video_file=str(vid) if vid else None,
                screenshots=shots,
                ui_dump_file=ui_dump_file,
                metrics=metrics,
                step_records=step_records,
                healed_selectors=healed,
            )
            return result
        finally:
            try:
                ctrl.restore_auto_rotate()
            except Exception as exc:
                if result is not None:
                    result.metrics.setdefault("capture_warnings", []).append(f"restore_auto_rotate: {exc}")

    def _resolve_maestro_path(self, project: ProjectConfig, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        in_repo = resolve_project_dir(self.cfg.workspace_root, project.path) / raw_path
        if in_repo.exists():
            return in_repo
        return self.cfg.root_dir / raw_path
