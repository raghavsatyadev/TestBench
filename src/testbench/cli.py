"""TestBench CLI (`tb`): devices, session-check, build-install, run, audit, report, serve (home Wi-Fi), and mobly-paired."""

from __future__ import annotations

import sys

# Windows consoles default to cp1252: never crash on the arrows, bullets and app names TestBench prints
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from testbench.capture.privacy import quarantine_artifacts_dir
from testbench.cli_commands import register_secondary_commands, serve_loop
from testbench.config_loader import load_config, load_flows_checked
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.mobly_android import (
    SafeAndroidController,
    discover_devices,
    shutdown_headless_emulator,
    start_headless_emulator,
)
from testbench.drivers.build_driver import build_and_install_project
from testbench.drivers.journey_runner import JourneyRunner
from testbench.git_scope import detect_changed_projects_checked
from testbench.models import DiscoveredDevice, FlowRunResult, SuiteRunSummary
from testbench.reporting.html_report import generate_reports
from testbench.session import (
    apply_phase_c,
    compute_run_exit_code,
    make_error_flow_result,
    reaudit_saved_run,
    redact_summary_copy,
    run_session_check,
    save_summary_json,
    withhold_unredacted_flows,
)

app = typer.Typer(help="TestBench — Multi-method E2E test orchestrator across Important Projects.")
console = Console()
register_secondary_commands(app, console)


def _variant_bucket(variant: str) -> str:
    return "dev" if "dev" in variant.lower() else "prod"


def _select_target_devices(
    all_devs: list[DiscoveredDevice], device: str | None
) -> list[DiscoveredDevice]:
    if not device:
        return [d for d in all_devs if not d.ignored and d.state == "device"]
    wanted = [s.strip() for s in device.split(",") if s.strip()]
    wanted_set = set(wanted)
    selected = [d for d in all_devs if d.serial in wanted_set and d.state == "device"]
    online = {d.serial for d in selected}
    missing = [s for s in wanted if s not in online]
    if missing:
        console.print(f"[red]Requested device serial(s) not connected or not ready: {', '.join(missing)}[/]")
        raise typer.Exit(code=1)
    return selected


@app.command()
def devices(show_ignored: bool = typer.Option(False, "--all", help="Include ignored devices")) -> None:
    """List connected phones & emulators with safety policies and lock status."""
    cfg = load_config()
    aw = AndroidWorldClient(cfg.tools.adb)
    art = ArtemisBridge(cfg.workspace_root, cfg.tools.artemis_dir)
    devs = discover_devices(cfg, include_ignored=show_ignored)

    table = Table(title="Connected Devices & Backends")
    for col in ("Serial", "Name", "Role", "State", "Locked?", "Destructive OK?"):
        table.add_column(col)
    for d in devs:
        table.add_row(
            d.serial,
            d.display_name + (" [IGNORED]" if d.ignored else ""),
            d.role,
            d.state,
            "Yes" if d.locked else ("No" if d.locked is False else "?"),
            "Yes" if d.allow_destructive else "No (Protected)",
        )
    console.print(table)
    console.print(f"AndroidWorld MCP: [{'green' if aw.is_available() else 'yellow'}]{'CONNECTED' if aw.is_available() else 'ADB fallback'}[/]")
    console.print(f"Artemis Server:   [{'green' if art.is_running() else 'yellow'}]{'RUNNING' if art.is_running() else 'CLI fallback'}[/]")


@app.command("session-check")
@app.command("preflight")
def session_check() -> None:
    """Consolidated readiness check for logged-in Desktop apps, Web servers, Mobile apps, Devices, and Ollama."""
    cfg = load_config()
    data = run_session_check(cfg)

    t_desk = Table(title="Desktop Apps & Local Servers")
    for col in ("Project", "Window / URL", "Needs Login", "Status"):
        t_desk.add_column(col)
    for row in data["desktop_rows"]:
        style = "green" if "READY" in row["status"] else "yellow"
        t_desk.add_row(row["project"], row["surface"], row["login"], f"[{style}]{row['status']}[/]")
    console.print(t_desk)

    if data["mobile_rows"]:
        t_mob = Table(title="Logged-In Mobile Apps on Connected Devices")
        for col in ("Device", "Project", "Installed Variants", "Status"):
            t_mob.add_column(col)
        for row in data["mobile_rows"]:
            style = "green" if row["status"] == "INSTALLED" else "yellow"
            t_mob.add_row(row["device"], row["project"], row["variants"], f"[{style}]{row['status']}[/]")
        console.print(t_mob)

    console.print(f"AndroidWorld MCP: [{'green' if data['androidworld_mcp'] else 'yellow'}]{'CONNECTED' if data['androidworld_mcp'] else 'ADB fallback'}[/]")
    console.print(f"Ollama Local AI:  [{'green' if data['ollama_ok'] else 'red'}]{', '.join(data['ollama_models'][:5]) if data['ollama_ok'] else 'OFFLINE'}[/]")


@app.command("list-flows")
def list_flows(
    project: Optional[str] = typer.Option(None, "-p", "--project", help="Comma-separated project ids"),
    tier: Optional[str] = typer.Option(None, "-t", "--tier", help="smoke | nightly | full_release"),
    journey: Optional[str] = typer.Option(None, "-j", "--journey", help="Filter by journey"),
) -> None:
    """List atomic user-journey flows discovered from each project's `.testbench/` directory."""
    cfg = load_config()
    pids = [x.strip() for x in project.split(",") if x.strip()] if project else None
    try:
        flows, load_errors = load_flows_checked(cfg, project_ids=pids, tier=tier, journey=journey)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=1)
    for err in load_errors:
        console.print(f"[red]Flow config error ({err['project_id']}) in {err['file']}: {escape(err['error'])}[/]")
    table = Table(title=f"Registered Atomic Flows ({len(flows)})")
    for col in ("Project", "Flow ID", "Journey", "Driver", "Surface", "Config Source"):
        table.add_column(col)
    for f in flows:
        src = Path(f.source_file).name if f.source_file else "-"
        if f.source_file:
            try:
                src = Path(f.source_file).relative_to(cfg.workspace_root).as_posix()
            except ValueError:
                src = f.source_file
        table.add_row(f.project_id, f.id, f.journey, f.driver.value, f.target_surface, src)
    console.print(table)
    if load_errors:
        raise typer.Exit(code=1)


@app.command("build-install")
def build_install(
    project: str = typer.Option(..., "-p", "--project", help="Comma-separated Android project ids"),
    variants: str = typer.Option("DevDebug", "-v", "--variants", help="Comma-separated: DevDebug,ProdRelease,GitRelease"),
    device: Optional[str] = typer.Option(None, "-d", "--device", help="Target ADB serial(s), comma-separated"),
) -> None:
    """Phase A: Build Android APKs sequentially (single Gradle lock) and install safely on target devices."""
    cfg = load_config()
    pids = [x.strip() for x in project.split(",") if x.strip()]
    vlist = [x.strip() for x in variants.split(",") if x.strip()]
    devs = discover_devices(cfg, include_ignored=bool(device))
    serials = [d.serial for d in _select_target_devices(devs, device)]

    had_failure = False
    shared_ctrls: dict[str, SafeAndroidController] = {}
    for pid in pids:
        proj = cfg.projects.get(pid)
        if not proj:
            console.print(f"[red]Unknown project id: {escape(pid)}[/]")
            had_failure = True
            continue
        if not proj.android:
            console.print(f"[yellow]Skipping {pid} (no Android module).[/]")
            continue
        console.print(f"[bold cyan]Building {proj.name}[/] ({', '.join(vlist)})...")
        rows = build_and_install_project(cfg, proj, serials, vlist, controllers=shared_ctrls)
        for row in rows:
            color = "green" if row["build_ok"] else "red"
            if not row["build_ok"]:
                had_failure = True
            console.print(f"  [{color}]{row['variant']}: {row['build_msg']}[/]")
            for inst in row["installs"]:  # type: ignore[union-attr]
                ic = "green" if inst["ok"] else "red"
                if not inst["ok"]:
                    had_failure = True
                console.print(f"    → {inst['device']}: [{ic}]{'OK' if inst['ok'] else inst['msg']}[/]")
    if had_failure:
        raise typer.Exit(code=1)


@app.command()
def run(
    project: Optional[str] = typer.Option(None, "-p", "--project", help="Comma-separated project ids (default: all)"),
    changed: bool = typer.Option(False, "--changed", help="Only run projects changed in git since last green run"),
    tier: str = typer.Option("smoke", "-t", "--tier", help="smoke | nightly | full_release"),
    journey: Optional[str] = typer.Option(None, "-j", "--journey", help="Filter by journey (onboarding, pairing, etc.)"),
    device: Optional[str] = typer.Option(None, "-d", "--device", help="Specific ADB serial(s), comma-separated"),
    build: bool = typer.Option(False, "--build", help="Run Phase A APK build+install before E2E"),
    variants: str = typer.Option("DevDebug", "--variants", help="Variants for --build (e.g. DevDebug,ProdRelease)"),
    start_emulator: bool = typer.Option(False, "--start-emulator", help="Auto-start headless P10P emulator if needed"),
    stop_emulator_before_audit: bool = typer.Option(True, "--stop-emu-before-audit/--keep-emu", help="Free RAM before AI audit"),
    audit_video: bool = typer.Option(True, "--audit-video/--no-audit-video", help="Run independent blind video check"),
    escalate_cloud: bool = typer.Option(False, "--escalate-cloud", help="Use Gemini cloud vision 2nd opinion on DISPUTED/FAIL"),
    explain_failures: bool = typer.Option(True, "--explain/--no-explain", help="Generate plain-English failure cards"),
    update_baselines: bool = typer.Option(False, "--update-baselines", help="Save current screenshots as visual baselines"),
    privacy_blur: bool = typer.Option(False, "--privacy-blur", help="Blur central screen region in saved report screenshots"),
    privacy_blur_video: bool = typer.Option(False, "--privacy-blur-video", help="Also blur video recordings"),
    retries: int = typer.Option(1, "--retries", help="Flake retry count on failed flows"),
    serve: bool = typer.Option(False, "--serve", help="Start home Wi-Fi report server after finishing"),
    port: int = typer.Option(8787, "--port", help="Port for --serve"),
    host: str = typer.Option("0.0.0.0", "--host", help="Address to listen on; 127.0.0.1 keeps reports on this PC, for use behind an HTTPS proxy"),
    export_showcase: bool = typer.Option(False, "--export-showcase", help="Export compressed Portfolio/README media"),
) -> None:
    """Run Phase A (optional build), Phase B (isolated E2E + video/logs), Phase C (blind video audit + layman HTML)."""
    cfg = load_config()
    started = datetime.now()
    run_date = started.strftime("%Y-%m-%d")
    run_id = f"run-{started.strftime('%H%M%S')}"
    reports_root = cfg.root_dir / "reports"
    run_dir = reports_root / run_date / run_id

    if changed and not project:
        changed_map, missing_dirs = detect_changed_projects_checked(cfg, reports_root)
        if missing_dirs:
            console.print(f"[red]Missing {len(missing_dirs)} configured project folder(s) (check workspace_root / config/project_paths.yaml):[/]")
            for mpid, mpath in missing_dirs[:10]:
                console.print(f"  [red]- {escape(mpid)}: {escape(str(mpath))}[/]")
            if len(missing_dirs) > 10:
                console.print(f"  [red]... and {len(missing_dirs) - 10} more[/]")
            raise typer.Exit(code=1)
        if not changed_map:
            console.print("[green]All Important Projects are clean since the last green run![/]")
            raise typer.Exit(code=0)
        pids: list[str] | None = list(changed_map.keys())
        console.print(f"[cyan]Changed projects ({len(pids)}):[/] {', '.join(pids)}")
    else:
        pids = [x.strip() for x in project.split(",") if x.strip()] if project else None

    try:
        flows, load_errors = load_flows_checked(cfg, project_ids=pids, tier=tier, journey=journey)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(code=1)

    for err in load_errors:
        console.print(f"[red]Flow config error ({err['project_id']}) in {err['file']}: {escape(err['error'])}[/]")

    if not flows and not load_errors:
        console.print("[yellow]No flows matched the given filters.[/]")
        raise typer.Exit(code=1)
    if not flows and load_errors:
        raise typer.Exit(code=1)

    all_devs = discover_devices(cfg, include_ignored=bool(device))
    target_devs = _select_target_devices(all_devs, device)

    needs_android = any(f.target_surface in ("android", "paired") for f in flows)
    emu_serial: str | None = None
    started_emu_serial: str | None = None
    emu_stopped = False
    phase_b_completed = False
    flow_lookup = {(f.project_id, f.id): f for f in flows}
    results: list[FlowRunResult] = []
    summary: SuiteRunSummary | None = None
    active_blur_target: tuple[str, Path] | None = None

    try:
        try:
            if needs_android and start_emulator and not any(d.role == "emulator" for d in target_devs):
                avd = next((cfg.projects[f.project_id].android.emulator_avd for f in flows if cfg.projects[f.project_id].android), "P10P")
                console.print(f"[cyan]Starting headless emulator ({avd})...[/]")
                emu_serial, started_here = start_headless_emulator(cfg, avd)
                if not emu_serial:
                    console.print(f"[red]Failed to start headless emulator ({escape(avd)}).[/]")
                    raise typer.Exit(code=1)
                if started_here:
                    started_emu_serial = emu_serial

            if emu_serial:
                new_dev = next((d for d in discover_devices(cfg) if d.serial == emu_serial and d.state == "device"), None)
                if new_dev is None:
                    console.print(f"[red]Started emulator {escape(emu_serial)} did not become ready.[/]")
                    raise typer.Exit(code=1)
                if all(d.serial != new_dev.serial for d in target_devs):
                    target_devs.append(new_dev)

            failed_installs: dict[tuple[str, str, str], str] = {}
            if build and needs_android:
                vlist = [v.strip() for v in variants.split(",") if v.strip()]
                android_pids = sorted({f.project_id for f in flows if cfg.projects[f.project_id].android})
                build_ctrls: dict[str, SafeAndroidController] = {}
                for pid in android_pids:
                    console.print(f"[cyan]Phase A Build+Install:[/] {cfg.projects[pid].name} ({', '.join(vlist)})")
                    rows = build_and_install_project(
                        cfg, cfg.projects[pid], [d.serial for d in target_devs], vlist, controllers=build_ctrls
                    )
                    failed = [r for r in rows if not r["build_ok"]]
                    if failed:
                        for r in failed:
                            console.print(f"  [red]BUILD FAILED ({r['variant']}): {escape(str(r['build_msg']))}[/]")
                        raise typer.Exit(code=1)
                    for r in rows:
                        v_bucket = _variant_bucket(str(r["variant"]))
                        for inst in r["installs"]:  # type: ignore[union-attr]
                            if not inst["ok"]:
                                failed_installs[(pid, str(inst["serial"]), v_bucket)] = f"{r['variant']}: {inst['msg']}"
                                console.print(f"  [red]INSTALL FAILED ({r['variant']} @ {inst['device']}): {escape(str(inst['msg']))}[/]")

            run_dir.mkdir(parents=True, exist_ok=True)
            runner = JourneyRunner(cfg)
            results = [
                make_error_flow_result(
                    flow_id="config_error", project_id=err["project_id"],
                    project_name=cfg.projects[err["project_id"]].name if err["project_id"] in cfg.projects else err["project_id"],
                    flow_name=f"Flow YAML error ({Path(err['file']).name})", journey="config", driver="config",
                    device_serial="host", device_name="Windows Host", error_message=f"{err['file']}: {err['error']}",
                )
                for err in load_errors
            ]
            console.print(f"[bold cyan]TestBench {run_date}/{run_id}[/] — running {len(flows)} atomic flow(s)...")

            try:
                for flow in flows:
                    proj = cfg.projects[flow.project_id]
                    devs_for_flow: list[DiscoveredDevice | None] = (
                        list(target_devs) if (flow.target_surface in ("android", "paired") and target_devs) else [None]
                    )
                    flow_will_blur = privacy_blur or privacy_blur_video or flow.privacy_blur or flow.privacy_blur_video
                    for dev in devs_for_flow:
                        dev_tag = (dev.policy_id or dev.serial) if dev else flow.target_surface
                        safe_tag = "".join(c if c.isalnum() or c in "-_" else "_" for c in dev_tag)
                        art_dir = run_dir / "artifacts" / proj.id / flow.id / safe_tag
                        console.print(f"  ▸ [bold]{proj.name}[/] / {flow.name} [dim]({flow.driver.value} @ {safe_tag})[/]")
                        install_key = (proj.id, dev.serial, flow.variant) if dev else None
                        active_blur_target = (f"{proj.id}_{flow.id}_interrupted", art_dir) if flow_will_blur else None
                        if dev and install_key in failed_installs:
                            res = make_error_flow_result(
                                flow_id=flow.id, project_id=proj.id, project_name=proj.name,
                                flow_name=flow.name, journey=flow.journey, driver=flow.driver.value,
                                device_serial=dev.serial, device_name=dev.display_name,
                                error_message=f"Install failed: {failed_installs[install_key]}",
                            )
                        else:
                            try:
                                res = runner.run_flow(proj, flow, art_dir, device=dev, retries=retries)
                            except Exception as exc:
                                err_msg = f"Runner exception: {exc}"
                                q_failed: list[Path] = []
                                if flow_will_blur:
                                    q_failed = quarantine_artifacts_dir(
                                        art_dir, cfg.root_dir / "tmp" / "unredacted", f"{proj.id}_{flow.id}_error"
                                    )
                                    err_msg = f"Runner exception ({type(exc).__name__}); details withheld for privacy."
                                res = make_error_flow_result(
                                    flow_id=flow.id, project_id=proj.id, project_name=proj.name,
                                    flow_name=flow.name, journey=flow.journey, driver=flow.driver.value,
                                    device_serial=dev.serial if dev else flow.target_surface,
                                    device_name=dev.display_name if dev else f"Windows Host ({flow.target_surface})",
                                    error_message=err_msg,
                                )
                                if flow_will_blur:
                                    res.privacy_blurred = True
                                    res.video_privacy_blurred = True
                                    res.artifact_audit.status = "ISSUES_FOUND"
                                    res.artifact_audit.issues.append(
                                        f"Runner exception ({type(exc).__name__}); all unredacted artifacts withheld."
                                    )
                                    if q_failed:
                                        res.artifact_audit.issues.append(
                                            f"Quarantine failed for {len(q_failed)} locked file(s): "
                                            + ", ".join(p.name for p in q_failed[:5])
                                        )
                        active_blur_target = None
                        results.append(res)
                        color = {"PASS": "green", "FLAKY": "yellow", "SKIPPED": "dim"}.get(res.final_verdict.value, "red")
                        console.print(f"    → [{color}]{res.final_verdict.value}[/] ({res.duration_sec}s)")
                phase_b_completed = True
            finally:
                runner.servers.stop_non_persistent(cfg.projects)
        finally:
            if started_emu_serial and not emu_stopped and (not phase_b_completed or stop_emulator_before_audit):
                if phase_b_completed:
                    console.print(f"[dim]Stopping headless emulator ({started_emu_serial}) before Phase C local AI video audit...[/]")
                else:
                    console.print(f"[dim]Stopping headless emulator ({started_emu_serial}) after interrupted/failed run...[/]")
                shutdown_headless_emulator(started_emu_serial)
                emu_stopped = True

        summary = SuiteRunSummary(
            run_id=run_id, run_date=run_date, started_at=started, finished_at=datetime.now(),
            duration_sec=round((datetime.now() - started).total_seconds(), 2),
            tier=tier, devices_seen=target_devs, results=results, report_dir=str(run_dir),
        )
        # Persist Phase B results immediately (with private flows redacted on a copy) so a crash in Phase C never leaks or loses the run
        save_summary_json(
            run_dir,
            redact_summary_copy(
                summary,
                flow_lookup,
                privacy_blur=privacy_blur,
                privacy_blur_video=privacy_blur_video,
            ),
        )

        console.print("[bold cyan]Phase C:[/] Independent video audit, visual diff & plain-English summary...")
        apply_phase_c(
            cfg, summary, flow_lookup,
            audit_video=audit_video, escalate_cloud=escalate_cloud,
            explain_failures=explain_failures, update_baselines=update_baselines,
            privacy_blur=privacy_blur, privacy_blur_video=privacy_blur_video, export_showcase=export_showcase,
        )
    except BaseException as exc:
        if active_blur_target is not None:
            quarantine_artifacts_dir(active_blur_target[1], cfg.root_dir / "tmp" / "unredacted", active_blur_target[0])
        if results:
            withhold_unredacted_flows(
                cfg, run_dir, results, flow_lookup,
                privacy_blur=privacy_blur, privacy_blur_video=privacy_blur_video,
                reason=str(exc) or type(exc).__name__,
            )
            if summary is not None and (run_dir / "summary.json").exists():
                save_summary_json(run_dir, summary)
        raise
    summary.finished_at = datetime.now()
    summary.duration_sec = round((summary.finished_at - started).total_seconds(), 2)

    run_html, master_html = generate_reports(reports_root, summary)
    c = summary.counts
    console.print(
        f"\n[bold]Done![/] PASS={c['PASS']}  FAIL={c['FAIL']}  ERROR={c['ERROR']}  "
        f"FALSE_GREEN={c['FALSE_GREEN']}  FLAKY={c['FLAKY']}  SKIP={c['SKIPPED']}"
    )
    console.print(f"Run Report:  {run_html}")
    console.print(f"All Dates:   {master_html}")

    exit_code = compute_run_exit_code(summary)
    if serve:
        serve_loop(console, reports_root, port, host=host)
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


@app.command()
def audit(
    run_dir: Path = typer.Argument(..., help="Path to saved run folder (e.g. reports/2026-12-16/run-042600)"),
    escalate_cloud: bool = typer.Option(False, "--escalate-cloud", help="Cloud vision 2nd opinion on DISPUTED/FAIL"),
    update_baselines: bool = typer.Option(False, "--update-baselines", help="Save screenshots as visual baselines"),
    privacy_blur: bool = typer.Option(False, "--privacy-blur", help="Blur central PII region in screenshots"),
    privacy_blur_video: bool = typer.Option(False, "--privacy-blur-video", help="Also blur video recordings"),
    export_showcase: bool = typer.Option(False, "--export-showcase", help="Export compressed Portfolio/README media"),
) -> None:
    """Re-run blind video audit, visual baseline diff, and plain-English diagnosis offline from saved recordings."""
    cfg = load_config()
    run_html, master_html, summary, load_errors = reaudit_saved_run(
        cfg, run_dir.resolve(),
        escalate_cloud=escalate_cloud, update_baselines=update_baselines, privacy_blur=privacy_blur,
        privacy_blur_video=privacy_blur_video, export_showcase=export_showcase,
    )
    for err in load_errors:
        console.print(f"[red]Flow config error ({err['project_id']}) in {err['file']}: {escape(err['error'])}[/]")
    console.print(f"[green]Re-audited offline![/]\nRun Report: {run_html}\nAll Dates:  {master_html}")
    exit_code = 1 if load_errors else compute_run_exit_code(summary)
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
