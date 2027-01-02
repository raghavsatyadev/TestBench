"""Consolidated session-readiness checker (Desktop servers, logged-in Mobile apps, Ollama, MCP) & offline Phase C re-audit."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from testbench.audit.a11y_audit import audit_android_ui, audit_desktop_uia
from testbench.audit.layman_explainer import LaymanExplainer
from testbench.audit.perf_regression import evaluate_perf_regressions
from testbench.audit.video_auditor import IndependentVideoAuditor, apply_independent_verdict
from testbench.audit.visual_diff import compare_with_baseline
from testbench.capture.artifact_validator import validate_flow_artifacts
from testbench.capture.privacy import redact_flow_artifacts, redact_result_text, withhold_all_flow_artifacts
from testbench.config_loader import load_flows_checked
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.controllers.mobly_android import SafeAndroidController, discover_devices
from testbench.controllers.server_fixture import ServerFixtureManager
from testbench.models import BenchConfig, FlowSpec, SuiteRunSummary, Verdict, VideoVerdict
from testbench.reporting.html_report import generate_reports
from testbench.reporting.showcase_export import export_showcase_media


def check_ollama_models(cfg: BenchConfig) -> tuple[bool, list[str]]:
    try:
        with httpx.Client(timeout=4.0) as client:
            r = client.get(f"{cfg.tools.ollama_url.rstrip('/')}/api/tags")
        if r.status_code == 200:
            names = [m["name"] for m in r.json().get("models", [])]
            return True, names
    except Exception:
        pass
    return False, []


def run_session_check(cfg: BenchConfig) -> dict[str, Any]:
    """Produce a consolidated readiness report across Desktop, Web servers, Mobile apps, Devices, and AI models."""
    cua = DesktopCuaController(cfg)
    servers = ServerFixtureManager(cfg.workspace_root)
    aw = AndroidWorldClient(cfg.tools.adb)
    art = ArtemisBridge(cfg.workspace_root, cfg.tools.artemis_dir)
    devs = discover_devices(cfg)
    ollama_ok, ollama_models = check_ollama_models(cfg)

    windows = [str(w.get("title", "")) for w in cua.list_windows()]
    desktop_rows: list[dict[str, str]] = []
    for proj in cfg.projects.values():
        if proj.desktop:
            running = any(proj.desktop.window_title.lower() in t.lower() for t in windows)
            desktop_rows.append(
                {
                    "project": proj.name,
                    "surface": proj.desktop.window_title,
                    "login": "Yes" if proj.desktop.requires_login else "No",
                    "status": "READY (Open)" if running else "CLOSED (Launch/sign in if needed)",
                }
            )
        elif proj.web and proj.web.server_cmd:
            up = servers.probe_http(proj.web.base_url, ignore_https=proj.web.ignore_https_errors)
            desktop_rows.append(
                {
                    "project": proj.name,
                    "surface": proj.web.base_url,
                    "login": "Yes" if proj.web.requires_login else "No",
                    "status": "READY (Responding)" if up else "OFFLINE (Will auto-start)",
                }
            )

    mobile_rows: list[dict[str, str]] = []
    for d in devs:
        if d.state != "device":
            continue
        ctrl = SafeAndroidController(cfg, d.serial)
        for proj in cfg.projects.values():
            if not proj.android or not proj.android.requires_login:
                continue
            dev_inst = ctrl.is_app_installed(proj.android.app_id_dev)
            prod_inst = ctrl.is_app_installed(proj.android.app_id_prod)
            status = "INSTALLED" if (dev_inst or prod_inst) else "NOT INSTALLED"
            if d.locked:
                status += " (Device locked)"
            mobile_rows.append(
                {
                    "device": d.display_name,
                    "project": proj.name,
                    "variants": ",".join(v for v, ok in (("Dev", dev_inst), ("Prod/Git", prod_inst)) if ok) or "-",
                    "status": status,
                }
            )

    return {
        "devices": devs,
        "desktop_rows": desktop_rows,
        "mobile_rows": mobile_rows,
        "androidworld_mcp": aw.is_available(),
        "artemis_server": art.is_running(),
        "ollama_ok": ollama_ok,
        "ollama_models": ollama_models,
    }


def compute_run_exit_code(summary: SuiteRunSummary) -> int:
    """Return 1 if any flow failed/errored/false-greened or if nothing ran (all skipped / empty)."""
    c = summary.counts
    if c.get("FAIL", 0) or c.get("FALSE_GREEN", 0) or c.get("ERROR", 0):
        return 1
    executed = len(summary.results) - c.get("SKIPPED", 0)
    return 0 if executed > 0 else 1


def save_summary_json(run_dir: Path, summary: SuiteRunSummary) -> Path:
    """Persist summary.json to disk so Phase B results are never lost if Phase C fails."""
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / "summary.json"
    out.write_text(summary.model_dump_json(indent=2), encoding="utf-8")
    return out


def make_error_flow_result(
    *,
    flow_id: str,
    project_id: str,
    project_name: str,
    flow_name: str,
    journey: str,
    driver: str,
    device_serial: str,
    device_name: str,
    error_message: str,
) -> Any:
    """Create a zero-duration Verdict.ERROR FlowRunResult for load/install/runner errors."""
    from datetime import datetime
    from testbench.models import FlowRunResult

    now = datetime.now()
    return FlowRunResult(
        flow_id=flow_id,
        project_id=project_id,
        project_name=project_name,
        flow_name=flow_name,
        journey=journey,
        driver=driver,
        device_serial=device_serial,
        device_name=device_name,
        started_at=now,
        finished_at=now,
        duration_sec=0.0,
        runner_verdict=Verdict.ERROR,
        final_verdict=Verdict.ERROR,
        error_message=error_message,
    )


def redact_summary_copy(
    summary: SuiteRunSummary,
    flow_lookup: dict[tuple[str, str], FlowSpec],
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
) -> SuiteRunSummary:
    """Return a deep copy of `summary` with private flow text scrubbed for safe early persistence."""
    copied = summary.model_copy(deep=True)
    for res in copied.results:
        flow = flow_lookup.get((res.project_id, res.flow_id))
        will_blur = (
            privacy_blur
            or privacy_blur_video
            or res.privacy_blurred
            or res.video_privacy_blurred
            or (flow is not None and (flow.privacy_blur or flow.privacy_blur_video))
        )
        if will_blur:
            redact_result_text(res, allowed_expectations=flow.visual_expectations if flow else None)
    return copied


def withhold_unredacted_flows(
    cfg: BenchConfig,
    run_dir: Path,
    results: list[Any],
    flow_lookup: dict[tuple[str, str], FlowSpec],
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
    reason: str = "interrupted",
) -> None:
    """Withhold artifacts for all privacy-sensitive flows that have not been redacted yet."""
    quarantine_dir = cfg.root_dir / "tmp" / "unredacted"
    for res in results:
        flow = flow_lookup.get((res.project_id, res.flow_id))
        if flow is None:
            continue
        with_video = privacy_blur_video or flow.privacy_blur_video
        will_blur = privacy_blur or flow.privacy_blur or with_video or res.privacy_blurred
        if not will_blur:
            continue
        if res.privacy_blurred and (not with_video or res.video_privacy_blurred):
            continue
        art_dir = _artifact_dir_for_result(run_dir, res)
        withhold_all_flow_artifacts(
            res, art_dir, quarantine_dir, reason, allowed_expectations=flow.visual_expectations
        )


def apply_phase_c(
    cfg: BenchConfig,
    summary: SuiteRunSummary,
    flow_lookup: dict[tuple[str, str], FlowSpec],
    audit_video: bool = True,
    escalate_cloud: bool = False,
    explain_failures: bool = True,
    update_baselines: bool = False,
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
    export_showcase: bool = False,
) -> SuiteRunSummary:
    """Run Phase C (blind video audit, visual baseline diff, layman diagnosis, optional PII blur) on any SuiteRunSummary."""
    auditor = IndependentVideoAuditor(cfg, use_vlm=audit_video, escalate_cloud=escalate_cloud)
    explainer = LaymanExplainer(cfg, use_llm=explain_failures)
    baselines_root = cfg.root_dir / "baselines"
    quarantine_dir = cfg.root_dir / "tmp" / "unredacted"
    run_dir = Path(summary.report_dir)

    try:
        for res in summary.results:
            flow = flow_lookup.get((res.project_id, res.flow_id))
            if flow is None:
                continue
            art_dir = _artifact_dir_for_result(run_dir, res)
            with_video = privacy_blur_video or flow.privacy_blur_video
            will_blur = privacy_blur or flow.privacy_blur or with_video or res.privacy_blurred
            previous_audit = res.video_audit
            audit = previous_audit
            audit_threw = False
            diagnosis_is_private_safe = False
            try:
                # Always review recorded video, screenshots, and logs for EVERY passing and failing flow
                res.artifact_audit = validate_flow_artifacts(
                    flow,
                    res,
                    ffmpeg_bin=cfg.tools.ffmpeg,
                    capture_attempts=max(1, res.artifact_audit.capture_attempts or res.attempts),
                )
                audit = auditor.audit_result(flow, res, art_dir)
                apply_independent_verdict(res, audit)
                if not res.privacy_blurred:  # redacted screenshots can't be diffed or saved as baselines
                    can_update = update_baselines and res.final_verdict == Verdict.PASS
                    res.visual_diff = compare_with_baseline(
                        baselines_root, flow, res, art_dir, update_baselines=can_update
                    )
                if res.visual_diff.status == "REGRESSION" and res.final_verdict == Verdict.PASS:
                    res.error_message = (
                        (res.error_message + "\n" if res.error_message else "")
                        + f"Visual baseline regression: {res.visual_diff.diff_pct}% pixels changed (threshold {res.visual_diff.threshold_pct}%)."
                    )
                if res.final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
                    res.diagnosis = explainer.explain(flow, res, redact_logs=will_blur)
                    diagnosis_is_private_safe = will_blur

                if res.ui_dump_file and Path(res.ui_dump_file).exists() and res.a11y_audit.status == "SKIPPED":
                    dump_path = Path(res.ui_dump_file)
                    if dump_path.suffix.lower() == ".json":
                        res.a11y_audit = audit_desktop_uia(json.loads(dump_path.read_text(encoding="utf-8")))
                    else:
                        # A blurred screenshot would fake contrast issues, so re-audits of redacted runs go without one
                        shot = Path(res.screenshots[-1]) if res.screenshots and not res.privacy_blurred else None
                        res.a11y_audit = audit_android_ui(dump_path, shot)

                # Showcase media lands outside art_dir, where redaction never reaches: only export clean, unhealed PASS runs
                can_showcase = (
                    not will_blur
                    and res.final_verdict == Verdict.PASS
                    and res.visual_diff.status != "REGRESSION"
                    and not res.healed_selectors
                )
                if can_showcase:
                    res.showcase_export = export_showcase_media(
                        flow, res, cfg.root_dir / "reports" / "showcase", ffmpeg_bin=cfg.tools.ffmpeg, force=export_showcase
                    )
            except Exception as exc:
                audit_threw = True
                err_detail = type(exc).__name__ if will_blur else str(exc)
                res.video_audit.verdict = VideoVerdict.SKIPPED
                res.video_audit.summary = f"Audit failed: {err_detail}"
                res.error_message = (res.error_message + "\n" if res.error_message else "") + f"Phase C audit failed: {err_detail}"
                if res.final_verdict in (Verdict.PASS, Verdict.FLAKY):
                    res.final_verdict = Verdict.FAIL if audit_video else Verdict.ERROR
            except BaseException:
                audit_threw = True
                raise
            finally:
                # Apply PII blur & text scrubbing in finally so an earlier exception never publishes unredacted files/text
                if will_blur:
                    redact_result_text(
                        res,
                        allowed_expectations=flow.visual_expectations,
                        keep_safe_diagnosis=diagnosis_is_private_safe,
                    )
                    try:
                        redact_flow_artifacts(
                            res,
                            art_dir,
                            fresh_keyframes=(audit is not previous_audit) or audit_threw,
                            with_video=with_video,
                            quarantine_dir=quarantine_dir,
                            ffmpeg_bin=cfg.tools.ffmpeg,
                        )
                    except BaseException as blur_exc:
                        reason = type(blur_exc).__name__ if not isinstance(blur_exc, Exception) else (str(blur_exc) or type(blur_exc).__name__)
                        withhold_all_flow_artifacts(
                            res, art_dir, quarantine_dir, reason, allowed_expectations=flow.visual_expectations
                        )
                        res.error_message = (
                            (res.error_message + "\n" if res.error_message else "")
                            + f"Privacy redaction failed (artifacts withheld): {reason}"
                        )
                        if not isinstance(blur_exc, Exception):
                            raise
    except BaseException as outer_exc:
        withhold_unredacted_flows(
            cfg,
            run_dir,
            summary.results,
            flow_lookup,
            privacy_blur=privacy_blur,
            privacy_blur_video=privacy_blur_video,
            reason=str(outer_exc) or type(outer_exc).__name__,
        )
        raise
    try:
        evaluate_perf_regressions(cfg.root_dir / "reports", summary)
    except Exception as exc:
        warn = f"evaluate_perf_regressions: {exc}"
        for res in summary.results:
            res.metrics.setdefault("capture_warnings", []).append(warn)
    return summary


def _artifact_dir_for_result(run_dir: Path, res: Any) -> Path:
    if res.component_log_file:
        return Path(res.component_log_file).parent
    if res.video_file:
        return Path(res.video_file).parent
    if res.ui_dump_file:
        return Path(res.ui_dump_file).parent
    if res.screenshots:
        parent = Path(res.screenshots[0]).parent
        return parent.parent if parent.name == "screenshots" else parent
    if res.video_audit.contact_sheet:
        parent = Path(res.video_audit.contact_sheet).parent
        return parent.parent if parent.name == "video_audit" else parent
    if res.video_audit.keyframes:
        parent = Path(res.video_audit.keyframes[0]).parent
        return parent.parent if parent.name == "video_audit" else parent
    return run_dir / "artifacts" / res.project_id / res.flow_id / "unknown"


def reaudit_saved_run(
    cfg: BenchConfig,
    run_dir: Path,
    escalate_cloud: bool = False,
    update_baselines: bool = False,
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
    export_showcase: bool = False,
) -> tuple[Path, Path, SuiteRunSummary, list[dict[str, str]]]:
    """Re-run blind video audit + layman explainer + HTML generation offline from a saved run directory."""
    summary_file = run_dir / "summary.json"
    summary = SuiteRunSummary.model_validate(json.loads(summary_file.read_text(encoding="utf-8")))
    summary.report_dir = str(run_dir)
    flows, load_errors = load_flows_checked(cfg)
    flow_lookup = {(f.project_id, f.id): f for f in flows}
    # Never reset FALSE_GREEN, offline-model FAIL, or Phase-C-exception FAIL before auditing;
    # only revert if the new audit returns VERIFIED.
    was_false_green = {
        id(r)
        for r in summary.results
        if r.final_verdict == Verdict.FALSE_GREEN and (r.project_id, r.flow_id) in flow_lookup
    }
    was_offline_fail = {
        id(r)
        for r in summary.results
        if r.final_verdict == Verdict.FAIL
        and r.runner_verdict == Verdict.PASS
        and r.video_audit.model_used.startswith("offline:")
        and (r.project_id, r.flow_id) in flow_lookup
    }
    was_phase_c_fail = {
        id(r)
        for r in summary.results
        if r.final_verdict in (Verdict.FAIL, Verdict.ERROR)
        and r.runner_verdict in (Verdict.PASS, Verdict.FLAKY)
        and (
            "Phase C audit failed:" in (r.error_message or "")
            or r.video_audit.summary.startswith("Audit failed:")
        )
        and (r.project_id, r.flow_id) in flow_lookup
    }
    for r in summary.results:
        if (r.project_id, r.flow_id) not in flow_lookup:
            continue
        r.diagnosis = None
        if r.error_message:
            cleaned = [
                ln
                for ln in r.error_message.splitlines()
                if not ln.startswith("Visual baseline regression:")
                and not ln.startswith("Phase C audit failed:")
            ]
            r.error_message = "\n".join(cleaned)
    try:
        apply_phase_c(
            cfg,
            summary,
            flow_lookup,
            audit_video=True,
            escalate_cloud=escalate_cloud,
            explain_failures=True,
            update_baselines=update_baselines,
            privacy_blur=privacy_blur,
            privacy_blur_video=privacy_blur_video,
            export_showcase=export_showcase,
        )
    except BaseException:
        save_summary_json(run_dir, summary)
        raise
    for r in summary.results:
        still_offline = r.video_audit.verdict == VideoVerdict.FAILED and r.video_audit.model_used.startswith("offline:")
        if not still_offline and r.error_message:
            r.error_message = "\n".join(
                ln for ln in r.error_message.splitlines() if not ln.startswith("[VIDEO AUDIT FAILED]")
            )
        can_recover = id(r) in was_false_green or id(r) in was_offline_fail or id(r) in was_phase_c_fail
        had_new_phase_c_err = "Phase C audit failed:" in (r.error_message or "")
        if can_recover and r.video_audit.verdict == VideoVerdict.VERIFIED and not had_new_phase_c_err:
            r.final_verdict = Verdict.FLAKY if (r.attempts > 1 and r.runner_verdict == Verdict.PASS) else r.runner_verdict
            r.diagnosis = None
            if r.error_message:
                r.error_message = "\n".join(
                    ln
                    for ln in r.error_message.splitlines()
                    if not ln.startswith("[FALSE GREEN CAUGHT BY VIDEO AUDIT]")
                    and not ln.startswith("[VIDEO AUDIT FAILED]")
                    and not ln.startswith("Phase C audit failed:")
                )
    run_html, master_html = generate_reports(cfg.root_dir / "reports", summary)
    return run_html, master_html, summary, load_errors
