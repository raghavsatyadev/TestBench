"""TestBench CLI (`tb`): devices, session-check, build-install, run, audit, report, serve (home Wi-Fi), and mobly-paired."""

from __future__ import annotations

import sys

# Windows consoles default to cp1252: never crash on the arrows, bullets and app names TestBench prints
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

import json
import subprocess
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from testbench.config_loader import load_config, load_flows, repo_root
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.server_fixture import ServerFixtureManager
from testbench.controllers.web_playwright import resolve_storage_state, save_storage_state
from testbench.controllers.mobly_android import (
    discover_devices,
    ensure_headless_emulator,
    shutdown_headless_emulators,
)
from testbench.drivers.build_driver import build_and_install_project
from testbench.drivers.journey_runner import JourneyRunner
from testbench.drivers.release_check import run_safe_release_check
from testbench.git_scope import detect_changed_projects
from testbench.models import DiscoveredDevice, FlowRunResult, SuiteRunSummary, Verdict
from testbench.reporting.html_report import generate_reports, rebuild_date_index
from testbench.reporting.lan_server import ensure_windows_firewall_rule, serve_reports_lan
from testbench.session import apply_phase_c, reaudit_saved_run, run_session_check
from testbench.settings_store import bootstrap_local_config, resolve_project_dir

app = typer.Typer(help="TestBench — Multi-method E2E test orchestrator across Important Projects.")
console = Console()


@app.command()
def devices(show_ignored: bool = typer.Option(False, "--all", help="Include ignored devices")) -> None:
    """List connected phones & emulators with safety policies and lock status."""
    cfg = load_config()
    aw = AndroidWorldClient(cfg.tools.adb)
    art = ArtemisBridge(cfg.workspace_root)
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


@app.command("setup")
@app.command("start")
def setup_command(
    port: int = typer.Option(8787, "--port", help="TCP port for the Home Wi-Fi Dashboard & Settings UI"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open Dashboard in browser automatically"),
    serve_now: bool = typer.Option(True, "--serve/--no-serve", help="Start the live Home Wi-Fi Dashboard right away"),
) -> None:
    """One-line setup: auto-bootstrap local config, build dashboard, and open E2E Settings in browser."""
    root = repo_root()
    boot = bootstrap_local_config(root)
    if boot["created"]:
        for path in boot["created"]:
            console.print(f"[green]Initialized local config:[/] {path}")
    else:
        console.print("[dim]Local config already present (edit visually anytime in Dashboard -> E2E Settings).[/]")

    cfg = load_config(root)
    reports_root = cfg.root_dir / "reports"
    rebuild_date_index(reports_root)
    ok, fw_msg = ensure_windows_firewall_rule(port)
    console.print(f"[{'green' if ok else 'yellow'}]{fw_msg}[/]")

    if not serve_now:
        console.print(f"[green]Setup complete.[/] Run `uv run tb serve --port {port}` to launch the dashboard.")
        return

    _serve_loop(reports_root, port, open_url=f"http://127.0.0.1:{port}/" if open_browser else None)


@app.command("list-flows")
def list_flows(
    project: Optional[str] = typer.Option(None, "-p", "--project", help="Comma-separated project ids"),
    tier: Optional[str] = typer.Option(None, "-t", "--tier", help="smoke | nightly | full_release"),
    journey: Optional[str] = typer.Option(None, "-j", "--journey", help="Filter by journey"),
) -> None:
    """List atomic user-journey flows discovered from each project's `.testbench/` directory."""
    cfg = load_config()
    pids = [x.strip() for x in project.split(",")] if project else None
    flows = load_flows(cfg, project_ids=pids, tier=tier, journey=journey)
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
    if device:
        wanted = {s.strip() for s in device.split(",")}
        serials = [d.serial for d in devs if d.serial in wanted and d.state == "device"]
    else:
        serials = [d.serial for d in devs if not d.ignored and d.state == "device"]

    had_failure = False
    for pid in pids:
        proj = cfg.projects.get(pid)
        if not proj or not proj.android:
            console.print(f"[yellow]Skipping {pid} (no Android module).[/]")
            continue
        console.print(f"[bold cyan]Building {proj.name}[/] ({', '.join(vlist)})...")
        rows = build_and_install_project(cfg, proj, serials, vlist)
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
    export_showcase: bool = typer.Option(False, "--export-showcase", help="Export compressed Portfolio/README media"),
) -> None:
    """Run Phase A (optional build), Phase B (isolated E2E + video/logs), Phase C (blind video audit + layman HTML)."""
    cfg = load_config()
    started = datetime.now()
    run_date = started.strftime("%Y-%m-%d")
    run_id = f"run-{started.strftime('%H%M%S')}"
    reports_root = cfg.root_dir / "reports"
    run_dir = reports_root / run_date / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    if changed and not project:
        changed_map = detect_changed_projects(cfg, reports_root)
        if not changed_map:
            console.print("[green]All Important Projects are clean since the last green run![/]")
            raise typer.Exit(code=0)
        pids: list[str] | None = list(changed_map.keys())
        console.print(f"[cyan]Changed projects ({len(pids)}):[/] {', '.join(pids)}")
    else:
        pids = [x.strip() for x in project.split(",")] if project else None

    flows = load_flows(cfg, project_ids=pids, tier=tier, journey=journey)
    if not flows:
        console.print("[yellow]No flows matched the given filters.[/]")
        raise typer.Exit(code=1)

    all_devs = discover_devices(cfg, include_ignored=bool(device))
    if device:
        wanted = {s.strip() for s in device.split(",")}
        target_devs = [d for d in all_devs if d.serial in wanted and d.state == "device"]
    else:
        target_devs = [d for d in all_devs if not d.ignored and d.state == "device"]

    needs_android = any(f.target_surface in ("android", "paired") for f in flows)
    started_emu_here = False
    if needs_android and start_emulator and not any(d.role == "emulator" for d in target_devs):
        console.print("[cyan]Starting headless P10P emulator...[/]")
        if ensure_headless_emulator(cfg, "P10P"):
            started_emu_here = True
            target_devs = [d for d in discover_devices(cfg) if not d.ignored and d.state == "device"]

    if build and needs_android:
        vlist = [v.strip() for v in variants.split(",") if v.strip()]
        android_pids = sorted({f.project_id for f in flows if cfg.projects[f.project_id].android})
        for pid in android_pids:
            console.print(f"[cyan]Phase A Build+Install:[/] {cfg.projects[pid].name} ({', '.join(vlist)})")
            rows = build_and_install_project(cfg, cfg.projects[pid], [d.serial for d in target_devs], vlist)
            failed = [r for r in rows if not r["build_ok"]]
            if failed:
                for r in failed:
                    console.print(f"  [red]BUILD FAILED ({r['variant']}): {r['build_msg']}[/]")
                raise typer.Exit(code=1)

    runner = JourneyRunner(cfg)
    results: list[FlowRunResult] = []
    flow_lookup = {(f.project_id, f.id): f for f in flows}
    console.print(f"[bold cyan]TestBench {run_date}/{run_id}[/] — running {len(flows)} atomic flow(s)...")

    try:
        for flow in flows:
            proj = cfg.projects[flow.project_id]
            devs_for_flow: list[DiscoveredDevice | None] = (
                list(target_devs) if (flow.target_surface in ("android", "paired") and target_devs) else [None]
            )
            for dev in devs_for_flow:
                dev_tag = (dev.policy_id or dev.serial) if dev else flow.target_surface
                safe_tag = "".join(c if c.isalnum() or c in "-_" else "_" for c in dev_tag)
                art_dir = run_dir / "artifacts" / proj.id / flow.id / safe_tag
                console.print(f"  ▸ [bold]{proj.name}[/] / {flow.name} [dim]({flow.driver.value} @ {safe_tag})[/]")
                try:
                    res = runner.run_flow(proj, flow, art_dir, device=dev, retries=retries)
                except Exception as exc:
                    now = datetime.now()
                    res = FlowRunResult(
                        flow_id=flow.id, project_id=proj.id, project_name=proj.name,
                        flow_name=flow.name, journey=flow.journey, driver=flow.driver.value,
                        device_serial=dev.serial if dev else flow.target_surface,
                        device_name=dev.display_name if dev else f"Windows Host ({flow.target_surface})",
                        started_at=now, finished_at=now, duration_sec=0.0,
                        runner_verdict=Verdict.ERROR, final_verdict=Verdict.ERROR,
                        error_message=f"Runner exception: {exc}",
                    )
                results.append(res)
                color = {"PASS": "green", "FLAKY": "yellow", "SKIPPED": "dim"}.get(res.final_verdict.value, "red")
                console.print(f"    → [{color}]{res.final_verdict.value}[/] ({res.duration_sec}s)")
    finally:
        runner.servers.stop_non_persistent(cfg.projects)

    if started_emu_here and stop_emulator_before_audit:
        console.print("[dim]Stopping headless emulator before Phase C local AI video audit...[/]")
        shutdown_headless_emulators()

    summary = SuiteRunSummary(
        run_id=run_id, run_date=run_date, started_at=started, finished_at=datetime.now(),
        duration_sec=round((datetime.now() - started).total_seconds(), 2),
        tier=tier, devices_seen=target_devs, results=results, report_dir=str(run_dir),
    )

    console.print("[bold cyan]Phase C:[/] Independent video audit, visual diff & plain-English summary...")
    apply_phase_c(
        cfg, summary, flow_lookup,
        audit_video=audit_video, escalate_cloud=escalate_cloud,
        explain_failures=explain_failures, update_baselines=update_baselines,
        privacy_blur=privacy_blur, privacy_blur_video=privacy_blur_video, export_showcase=export_showcase,
    )
    summary.finished_at = datetime.now()
    summary.duration_sec = round((summary.finished_at - started).total_seconds(), 2)

    run_html, master_html = generate_reports(reports_root, summary)
    c = summary.counts
    console.print(f"\n[bold]Done![/] PASS={c['PASS']}  FAIL={c['FAIL']}  FALSE_GREEN={c['FALSE_GREEN']}  FLAKY={c['FLAKY']}  SKIP={c['SKIPPED']}")
    console.print(f"Run Report:  {run_html}")
    console.print(f"All Dates:   {master_html}")

    if serve:
        _serve_loop(reports_root, port)
    elif c.get("FAIL", 0) or c.get("FALSE_GREEN", 0) or c.get("ERROR", 0):
        raise typer.Exit(code=1)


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
    run_html, master_html = reaudit_saved_run(
        cfg, run_dir.resolve(),
        escalate_cloud=escalate_cloud, update_baselines=update_baselines, privacy_blur=privacy_blur,
        privacy_blur_video=privacy_blur_video, export_showcase=export_showcase,
    )
    console.print(f"[green]Re-audited offline![/]\nRun Report: {run_html}\nAll Dates:  {master_html}")


@app.command("release-check")
def release_check(
    project: str = typer.Option(..., "-p", "--project", help="Android project id"),
    release_variant: str = typer.Option("ProdRelease", "--release-variant", help="Release build variant"),
    avd: str = typer.Option("P10P", "--avd", help="Emulator used for the release smoke test"),
    keep_emulator: bool = typer.Option(False, "--keep-emulator", help="Leave the started emulator running"),
) -> None:
    """Build Dev + Release, smoke the release on an emulator, install on phones only when green."""
    cfg = load_config()
    res = run_safe_release_check(
        cfg, project, release_variant=release_variant, avd_name=avd, keep_emulator=keep_emulator
    )
    for label, build in (("Dev build", res["dev_build"]), ("Release build", res["release_build"])):
        if build:
            status = "[green]OK[/]" if build["ok"] else "[red]FAILED[/]"
            console.print(f"{label} ({build['variant']}): {status}")
        else:
            console.print(f"{label}: [dim]not run[/]")

    smoke = res["smoke_result"]
    verdict = smoke["final_verdict"] if smoke else "not run"
    green = bool(smoke) and verdict in ("PASS", "FLAKY") and not smoke["crash_detected"]
    console.print(f"{escape(avd)} smoke: [{'green' if green else 'red'}]{verdict}[/]")

    for inst in res["phone_installs"]:
        outcome = "[green]installed[/]" if inst["ok"] else f"[red]{escape(inst['msg'])}[/]"
        console.print(f"Phone {escape(inst['device'])}: {outcome}")
    if not res["phone_installs"]:
        console.print("Phones: none connected" if green else "Phones: [yellow]gated, untouched[/]")

    if res["error"]:
        console.print(f"[red]{escape(res['error'])}[/]")
    if res["report_html"]:
        console.print(f"Report: {escape(res['report_html'])}")
    raise typer.Exit(code=0 if res["ok"] else 1)


@app.command("web-login")
def web_login(
    project: str = typer.Option(..., "-p", "--project", help="Web project id (e.g. deskdeck)"),
    name: Optional[str] = typer.Option(None, "--name", help="storage_state name (default: project id)"),
) -> None:
    """Sign in by hand once and save the browser session for flows with `storage_state: <name>`."""
    cfg = load_config()
    proj = cfg.projects.get(project)
    if proj is None or proj.web is None:
        console.print(f"[red]'{project}' is not a web project.[/]")
        raise typer.Exit(code=1)
    servers = ServerFixtureManager(cfg.workspace_root)
    ok, msg = servers.ensure_web_server(proj)
    if not ok:
        console.print(f"[red]{msg}[/]")
        raise typer.Exit(code=1)
    out = resolve_storage_state(cfg.root_dir, name or project)
    try:
        save_storage_state(
            proj.web,
            resolve_project_dir(cfg.workspace_root, proj.path),
            out,
            wait_for_user=lambda: console.input("Sign in in the browser window, then press Enter here... "),
        )
    finally:
        servers.stop_non_persistent(cfg.projects)
    console.print(f"[green]Saved session (contains cookies, gitignored):[/] {out}")


@app.command()
def report() -> None:
    """Rebuild the master date-wise dashboard, trends, and flake watchlist from saved runs."""
    cfg = load_config()
    master = rebuild_date_index(cfg.root_dir / "reports")
    console.print(f"[green]Rebuilt date-wise report dashboard:[/] {master}")


@app.command()
def serve(
    port: int = typer.Option(8787, "--port", help="TCP port to serve reports over home Wi-Fi"),
    check_firewall: bool = typer.Option(True, "--firewall/--no-firewall", help="Check/configure Private Wi-Fi firewall rule"),
) -> None:
    """Serve all date-wise HTML reports & MP4 videos over home Wi-Fi to phones, tablets, and laptops."""
    cfg = load_config()
    reports_root = cfg.root_dir / "reports"
    rebuild_date_index(reports_root)
    if check_firewall:
        ok, fw_msg = ensure_windows_firewall_rule(port)
        console.print(f"[{'green' if ok else 'yellow'}]{fw_msg}[/]")
    _serve_loop(reports_root, port)


def _serve_loop(reports_root: Path, port: int, open_url: str | None = None) -> None:
    httpd, url = serve_reports_lan(reports_root, host="0.0.0.0", port=port)
    console.print(f"\n[bold green]TestBench Reports live on Home Wi-Fi:[/]  [bold cyan]{url}[/]")
    console.print(f"[dim]Localhost: http://127.0.0.1:{port}/  |  Supports mobile MP4 seeking (HTTP 206)  |  Ctrl+C to stop[/]")
    if open_url:
        try:
            webbrowser.open(open_url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()
        console.print("\n[dim]Stopped Wi-Fi report server.[/]")


@app.command("mobly-paired")
def mobly_paired(
    project: str = typer.Option("phonebackup", "-p", "--project", help="Paired project: phonebackup | jobfinder"),
) -> None:
    """Run the Google Mobly multi-device / Desktop+Phone paired suite directly."""
    cfg = load_config()
    suite = cfg.root_dir / "tests" / "mobly_paired_suite.py"
    tb_cfg = cfg.root_dir / "tmp" / "mobly_testbed.yaml"
    tb_cfg.parent.mkdir(parents=True, exist_ok=True)
    devs = [d.serial for d in discover_devices(cfg) if not d.ignored and d.state == "device"]
    tb_cfg.write_text(
        json.dumps(
            {
                "TestBeds": [
                    {
                        "Name": f"Paired_{project}",
                        "Controllers": {"AndroidDevice": devs if devs else "*"},
                        "TestParams": {"project_id": project},
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    proc = subprocess.run([sys.executable, str(suite), "-c", str(tb_cfg)], cwd=str(cfg.root_dir))
    raise typer.Exit(code=proc.returncode)


if __name__ == "__main__":
    app()
