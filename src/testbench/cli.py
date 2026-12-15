"""TestBench CLI (`tb`): discover devices, run preflight/session checks, execute atomic flows, audit videos, and generate date-wise HTML reports."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from testbench.audit.layman_explainer import LaymanExplainer
from testbench.audit.video_auditor import IndependentVideoAuditor, apply_independent_verdict
from testbench.config_loader import load_config, load_flows
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.controllers.mobly_android import (
    discover_devices,
    ensure_headless_emulator,
    shutdown_headless_emulators,
)
from testbench.drivers.journey_runner import JourneyRunner
from testbench.models import DiscoveredDevice, FlowRunResult, SuiteRunSummary, Verdict
from testbench.reporting.html_report import generate_reports

app = typer.Typer(help="TestBench — Multi-method E2E test orchestrator across Important Projects.")
console = Console()


@app.command()
def devices(show_ignored: bool = typer.Option(False, "--all", help="Include ignored devices like Pixel/TV")) -> None:
    """List available physical phones & emulators with safety policies and lock status."""
    cfg = load_config()
    aw = AndroidWorldClient(cfg.tools.adb)
    art = ArtemisBridge(cfg.workspace_root)
    devs = discover_devices(cfg, include_ignored=show_ignored)

    table = Table(title="TestBench Connected Devices & Backends")
    table.add_column("Serial")
    table.add_column("Name")
    table.add_column("Role")
    table.add_column("State")
    table.add_column("Locked?")
    table.add_column("Destructive OK?")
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


@app.command("list-flows")
def list_flows(
    project: Optional[str] = typer.Option(None, "-p", "--project", help="Filter by project id (comma-separated)"),
    tier: Optional[str] = typer.Option(None, "-t", "--tier", help="smoke | nightly | full_release"),
    journey: Optional[str] = typer.Option(None, "-j", "--journey", help="Filter by journey name"),
) -> None:
    """List all atomic user-journey flows registered across the 18 Important Projects."""
    cfg = load_config()
    pids = [x.strip() for x in project.split(",")] if project else None
    flows = load_flows(cfg, project_ids=pids, tier=tier, journey=journey)
    table = Table(title=f"Registered Atomic Flows ({len(flows)})")
    table.add_column("Project")
    table.add_column("Flow ID")
    table.add_column("Journey")
    table.add_column("Driver")
    table.add_column("Surface")
    table.add_column("Precondition")
    table.add_column("Tier")
    for f in flows:
        table.add_row(f.project_id, f.id, f.journey, f.driver.value, f.target_surface, f.precondition.value, f.tier)
    console.print(table)


@app.command()
def preflight() -> None:
    """Check session readiness for desktop servers, logged-in apps, devices, and local AI models."""
    cfg = load_config()
    cua = DesktopCuaController(cfg)
    windows = cua.list_windows()
    titles = [str(w.get("title", "")) for w in windows]

    table = Table(title="Desktop & Paired Session Readiness")
    table.add_column("Project")
    table.add_column("Requires Login")
    table.add_column("Desktop Window / Server")
    table.add_column("Status")
    for proj in cfg.projects.values():
        if proj.desktop:
            found = any(proj.desktop.window_title.lower() in t.lower() for t in titles)
            table.add_row(
                proj.name,
                "Yes" if proj.desktop.requires_login else "No",
                proj.desktop.window_title,
                "[green]READY (Running)[/]" if found else "[yellow]CLOSED (Will launch on demand)[/]",
            )
        elif proj.web and proj.web.requires_login:
            table.add_row(proj.name, "Yes", proj.web.base_url, "[cyan]Web/PWA Server[/]")
    console.print(table)


@app.command()
def run(
    project: Optional[str] = typer.Option(None, "-p", "--project", help="Comma-separated project ids (default: all)"),
    tier: str = typer.Option("smoke", "-t", "--tier", help="smoke | nightly | full_release"),
    journey: Optional[str] = typer.Option(None, "-j", "--journey", help="Run only one journey type (e.g. onboarding, pairing)"),
    device: Optional[str] = typer.Option(None, "-d", "--device", help="Specific ADB serial(s), comma-separated"),
    start_emulator: bool = typer.Option(False, "--start-emulator", help="Auto-start headless P10P emulator if none connected"),
    stop_emulator_before_audit: bool = typer.Option(True, "--stop-emu-before-audit/--keep-emu", help="Free RAM before Ollama video audit"),
    audit_video: bool = typer.Option(True, "--audit-video/--no-audit-video", help="Run independent blind video verification"),
    explain_failures: bool = typer.Option(True, "--explain/--no-explain", help="Generate plain-English failure explanations"),
    retries: int = typer.Option(1, "--retries", help="Flake retry count on failed flows"),
) -> None:
    """Execute atomic flows (Phase A/B), run blind video audit & layman diagnosis (Phase C), and build date-wise HTML report."""
    cfg = load_config()
    started = datetime.now()
    run_date = started.strftime("%Y-%m-%d")
    run_id = f"run-{started.strftime('%H%M%S')}"
    reports_root = cfg.root_dir / "reports"
    run_dir = reports_root / run_date / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    pids = [x.strip() for x in project.split(",")] if project else None
    flows = load_flows(cfg, project_ids=pids, tier=tier, journey=journey)
    if not flows:
        console.print("[yellow]No flows matched the given filters.[/]")
        raise typer.Exit(code=1)

    # Discover devices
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
        emu_serial = ensure_headless_emulator(cfg, "P10P")
        if emu_serial:
            started_emu_here = True
            target_devs = [d for d in discover_devices(cfg) if not d.ignored and d.state == "device"]

    runner = JourneyRunner(cfg)
    results: list[FlowRunResult] = []
    flow_map: dict[tuple[str, str], object] = {}

    console.print(f"[bold cyan]TestBench {run_date}/{run_id}[/] — executing {len(flows)} flow spec(s)...")

    # Phase A & B: Run flows & capture video + component logs (no heavy LLM loaded yet)
    for flow in flows:
        proj = cfg.projects[flow.project_id]
        if flow.target_surface in ("android", "paired"):
            devs_for_flow: list[DiscoveredDevice | None] = list(target_devs) if target_devs else [None]
        else:
            devs_for_flow = [None]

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
                    flow_id=flow.id,
                    project_id=proj.id,
                    project_name=proj.name,
                    flow_name=flow.name,
                    journey=flow.journey,
                    driver=flow.driver.value,
                    device_serial=dev.serial if dev else flow.target_surface,
                    device_name=dev.display_name if dev else f"Windows Host ({flow.target_surface})",
                    started_at=now,
                    finished_at=now,
                    duration_sec=0.0,
                    runner_verdict=Verdict.ERROR,
                    final_verdict=Verdict.ERROR,
                    error_message=f"Runner exception: {exc}",
                )
            results.append(res)
            flow_map[(res.project_id, res.flow_id)] = (flow, art_dir)
            color = {"PASS": "green", "FLAKY": "yellow", "SKIPPED": "dim"}.get(res.final_verdict.value, "red")
            console.print(f"    → [{color}]{res.final_verdict.value}[/] ({res.duration_sec}s)")

    # RAM Guardrail: shut down emulators we started before loading local Ollama VLM/LLM
    if started_emu_here and stop_emulator_before_audit:
        console.print("[dim]Stopping headless emulator before Phase C local AI video audit...[/]")
        shutdown_headless_emulators()

    # Phase C: Independent Blind Video Audit + Layman Failure Diagnosis
    auditor = IndependentVideoAuditor(cfg, use_vlm=audit_video)
    explainer = LaymanExplainer(cfg, use_llm=explain_failures)

    console.print("[bold cyan]Phase C:[/] Independent blind video verification & layman diagnosis...")
    for res in results:
        flow, art_dir = flow_map[(res.project_id, res.flow_id)]  # type: ignore[misc]
        audit = auditor.audit_result(flow, res, art_dir)  # type: ignore[arg-type]
        apply_independent_verdict(res, audit)
        if res.final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            res.diagnosis = explainer.explain(flow, res)  # type: ignore[arg-type]

    finished = datetime.now()
    summary = SuiteRunSummary(
        run_id=run_id,
        run_date=run_date,
        started_at=started,
        finished_at=finished,
        duration_sec=round((finished - started).total_seconds(), 2),
        tier=tier,
        devices_seen=target_devs,
        results=results,
        report_dir=str(run_dir),
    )

    run_html, master_html = generate_reports(reports_root, summary)
    counts = summary.counts
    console.print(
        f"\n[bold]Done![/] PASS={counts['PASS']}  FAIL={counts['FAIL']}  "
        f"FALSE_GREEN={counts['FALSE_GREEN']}  FLAKY={counts['FLAKY']}  SKIP={counts['SKIPPED']}"
    )
    console.print(f"Run HTML Report:    {run_html}")
    console.print(f"Date-Wise Archive:  {master_html}")


@app.command()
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
    proc = subprocess.run(["python", str(suite), "-c", str(tb_cfg)], cwd=str(cfg.root_dir))
    raise typer.Exit(code=proc.returncode)


if __name__ == "__main__":
    app()
