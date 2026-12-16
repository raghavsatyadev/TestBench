"""Unified atomic flow runner coordinating Mobly, AndroidWorld, Maestro, Artemis, CUA, and Playwright."""

from __future__ import annotations

import subprocess
import time
from datetime import datetime
from pathlib import Path

from testbench.capture.artifact_validator import validate_flow_artifacts
from testbench.capture.logs import ComponentLogCollector
from testbench.capture.perf import collect_android_perf_metrics, reset_gfxinfo
from testbench.capture.privacy import blur_sensitive_regions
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
    A11yAuditResult,
    BenchConfig,
    DiscoveredDevice,
    DriverKind,
    FlowRunResult,
    FlowSpec,
    Precondition,
    ProjectConfig,
    SelectorHealSuggestion,
    StepRecord,
    Verdict,
)


class JourneyRunner:
    """Executes one atomic FlowSpec with isolated video, screenshots, and component logs."""

    def __init__(self, cfg: BenchConfig, privacy_blur_all: bool = False) -> None:
        self.cfg = cfg
        self.privacy_blur_all = privacy_blur_all
        self.aw = AndroidWorldClient(adb_path=cfg.tools.adb)
        self.cua = DesktopCuaController(cfg)
        self.artemis = ArtemisBridge(cfg.workspace_root)
        self.servers = ServerFixtureManager(cfg.workspace_root)
        self.lock_file = cfg.root_dir / "tmp" / "gradle.lock"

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
        last_result: FlowRunResult | None = None

        for pass_idx in range(1, max_passes + 1):
            attempt_dir = artifacts_dir if pass_idx == 1 else artifacts_dir / f"pass_{pass_idx}"
            res = self._run_once(project, flow, attempt_dir, device)
            res.attempts = pass_idx
            if res.final_verdict == Verdict.SKIPPED:
                return res

            capture_passes += 1
            res.artifact_audit = validate_flow_artifacts(
                flow, res, ffmpeg_bin=self.cfg.tools.ffmpeg, capture_attempts=capture_passes
            )
            last_result = res

            artifacts_clean = res.artifact_audit.status == "OK"
            if res.runner_verdict == Verdict.PASS:
                if flake_retries_used > 0:
                    res.final_verdict = Verdict.FLAKY
                if artifacts_clean or capture_passes > capture_retries:
                    return res
                continue

            # Failing test: retry for flake (non-static) or recording defect (up to capture_retries extra passes)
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
                now = datetime.now()
                return FlowRunResult(
                    flow_id=flow.id,
                    project_id=project.id,
                    project_name=project.name,
                    flow_name=flow.name,
                    journey=flow.journey,
                    driver=flow.driver.value,
                    device_serial=dev_serial,
                    device_name=dev_name,
                    started_at=started,
                    finished_at=now,
                    duration_sec=0.0,
                    runner_verdict=Verdict.SKIPPED,
                    final_verdict=Verdict.SKIPPED,
                    error_message="Skipped destructive/fresh-install flow on physical logged-in phone (runs on emulator only).",
                )

        if flow.driver == DriverKind.STATIC_CMD:
            return self._run_static(project, flow, artifacts_dir, started)
        if flow.driver == DriverKind.WEB_PLAYWRIGHT:
            return self._run_web(project, flow, artifacts_dir, started)
        if flow.driver == DriverKind.DESKTOP_CUA:
            return self._run_desktop(project, flow, artifacts_dir, started)
        return self._run_android(project, flow, artifacts_dir, device, started)

    def _run_static(
        self,
        project: ProjectConfig,
        flow: FlowSpec,
        artifacts_dir: Path,
        started: datetime,
    ) -> FlowRunResult:
        proj_dir = resolve_project_dir(self.cfg.workspace_root, project.path)
        cwd = proj_dir / project.gradle_dir if (project.gradle_dir and "gradlew" in (flow.command or "")) else proj_dir
        needs_lock = "gradlew" in (flow.command or "")
        ok, stdout, err = run_static_command(
            cmd=flow.command or "echo no-op",
            cwd=cwd,
            lock_file=self.lock_file,
            needs_gradle_lock=needs_lock,
            timeout_sec=flow.timeout_sec,
        )
        collector = ComponentLogCollector(self.cfg.tools.adb)
        log_lines = [f"[STATIC] exit={'0' if ok else '1'} cmd={flow.command or 'no-op'}", *stdout.splitlines()]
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
            now = datetime.now()
            return FlowRunResult(
                flow_id=flow.id,
                project_id=project.id,
                project_name=project.name,
                flow_name=flow.name,
                journey=flow.journey,
                driver=flow.driver.value,
                device_serial="web-server",
                device_name="Web Server Fixture",
                started_at=started,
                finished_at=now,
                duration_sec=round((now - started).total_seconds(), 2),
                runner_verdict=verdict,
                final_verdict=verdict,
                error_message=srv_msg,
            )

        srv_mark = self.servers.mark_start(project.id)
        mobile = "mobile" in flow.id.lower() or "pwa" in flow.id.lower()
        out = run_web_flow(
            web=project.web,
            project_root=resolve_project_dir(self.cfg.workspace_root, project.path),
            steps=flow.steps,
            artifacts_dir=artifacts_dir,
            mobile_viewport=mobile,
            storage_state=state,
        )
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
            device_name="Playwright Mobile (412x916)" if mobile else "Playwright Desktop (1366x860)",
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
            now = datetime.now()
            return FlowRunResult(
                flow_id=flow.id,
                project_id=project.id,
                project_name=project.name,
                flow_name=flow.name,
                journey=flow.journey,
                driver=flow.driver.value,
                device_serial="none",
                device_name="No Android Device Available",
                started_at=started,
                finished_at=now,
                duration_sec=0.0,
                runner_verdict=Verdict.SKIPPED,
                final_verdict=Verdict.SKIPPED,
                error_message="No compatible Android device or emulator available.",
            )

        ctrl = SafeAndroidController(self.cfg, device.serial)
        ready, ready_msg = ctrl.prepare_for_test()
        if not ready:
            now = datetime.now()
            return FlowRunResult(
                flow_id=flow.id,
                project_id=project.id,
                project_name=project.name,
                flow_name=flow.name,
                journey=flow.journey,
                driver=flow.driver.value,
                device_serial=device.serial,
                device_name=device.display_name,
                started_at=started,
                finished_at=now,
                duration_sec=0.0,
                runner_verdict=Verdict.SKIPPED,
                final_verdict=Verdict.SKIPPED,
                error_message=ready_msg,
            )

        app_id = project.android.app_id_dev if flow.variant == "dev" else project.android.app_id_prod
        if not ctrl.is_app_installed(app_id):
            # Fallback to the other installed variant if requested variant isn't present
            alt = project.android.app_id_prod if flow.variant == "dev" else project.android.app_id_dev
            if ctrl.is_app_installed(alt):
                app_id = alt
            else:
                now = datetime.now()
                return FlowRunResult(
                    flow_id=flow.id,
                    project_id=project.id,
                    project_name=project.name,
                    flow_name=flow.name,
                    journey=flow.journey,
                    driver=flow.driver.value,
                    device_serial=device.serial,
                    device_name=device.display_name,
                    started_at=started,
                    finished_at=now,
                    duration_sec=0.0,
                    runner_verdict=Verdict.SKIPPED,
                    final_verdict=Verdict.SKIPPED,
                    error_message=f"App {app_id} is not installed on {device.display_name}. Build/install first.",
                )

        if flow.precondition == Precondition.DESKTOP_SERVER_READY and project.desktop:
            srv_ok, srv_msg = self.cua.ensure_app_ready(project.desktop)
            if not srv_ok:
                now = datetime.now()
                return FlowRunResult(
                    flow_id=flow.id,
                    project_id=project.id,
                    project_name=project.name,
                    flow_name=flow.name,
                    journey=flow.journey,
                    driver=flow.driver.value,
                    device_serial=device.serial,
                    device_name=device.display_name,
                    started_at=started,
                    finished_at=now,
                    duration_sec=0.0,
                    runner_verdict=Verdict.SKIPPED,
                    final_verdict=Verdict.SKIPPED,
                    error_message=f"Paired Desktop server not ready: {srv_msg}",
                )

        if flow.precondition == Precondition.FRESH_INSTALL:
            try:
                ctrl.clear_app_data(app_id)
            except DeviceSafetyError as exc:
                now = datetime.now()
                return FlowRunResult(
                    flow_id=flow.id,
                    project_id=project.id,
                    project_name=project.name,
                    flow_name=flow.name,
                    journey=flow.journey,
                    driver=flow.driver.value,
                    device_serial=device.serial,
                    device_name=device.display_name,
                    started_at=started,
                    finished_at=now,
                    duration_sec=0.0,
                    runner_verdict=Verdict.SKIPPED,
                    final_verdict=Verdict.SKIPPED,
                    error_message=str(exc),
                )

        collector = ComponentLogCollector(self.cfg.tools.adb, self.aw)
        collector.mark_start(device.serial)
        reset_gfxinfo(self.cfg.tools.adb, device.serial, app_id)
        recorder = AndroidVideoRecorder(device.serial, artifacts_dir / "recording.mp4", self.cfg.tools.scrcpy, self.cfg.tools.adb)
        recorder.start()
        flow_t0 = time.monotonic()

        shots: list[str] = []
        stdout = ""
        err = ""
        ok = True
        metrics: dict[str, object] = {"app_id": app_id}

        try:
            if flow.driver == DriverKind.MAESTRO and flow.maestro_flow:
                flow_path = self._resolve_maestro_path(project, flow.maestro_flow)
                ok, stdout, err = run_maestro_flow(
                    self.cfg.tools.maestro, device.serial, flow_path, app_id, ctrl.policy, flow.timeout_sec
                )
            elif flow.driver == DriverKind.ARTEMIS and flow.artemis_goal:
                self.aw.open_app(device.serial, app_id)
                time.sleep(2.0)
                res = self.artemis.run_goal(device.serial, flow.artemis_goal, flow.timeout_sec)
                ok, stdout, err = bool(res["ok"]), str(res["stdout"]), str(res["error"])
            else:
                # AndroidWorld + Mobly native step execution (fast & reliable, works on MIUI + Samsung + Emulator)
                ok, stdout, err, step_shots, step_metrics = run_androidworld_steps(
                    self.aw, ctrl, app_id, flow, artifacts_dir / "screenshots", cfg=self.cfg, flow_t0=flow_t0
                )
                shots.extend(step_shots)
                metrics.update(step_metrics)
        finally:
            final_shot = artifacts_dir / "screenshots" / "final_screen.png"
            if self.aw.screenshot(device.serial, final_shot):
                shots.append(str(final_shot))
            metrics.update(collect_android_perf_metrics(self.cfg.tools.adb, device.serial, app_id))
            ui_dump_path = artifacts_dir / "ui_dump.xml"
            self.aw.get_ui_dump(device.serial, ui_dump_path)
            vid = recorder.stop()
            ctrl.disable_auto_rotate()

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
        return FlowRunResult(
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
            ui_dump_file=str(ui_dump_path),
            metrics=metrics,
            step_records=step_records,
            healed_selectors=healed,
        )

    def _resolve_maestro_path(self, project: ProjectConfig, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        in_repo = resolve_project_dir(self.cfg.workspace_root, project.path) / raw_path
        if in_repo.exists():
            return in_repo
        return self.cfg.root_dir / raw_path
