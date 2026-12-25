"""Secondary TestBench CLI commands (setup, serve, report, release-check, web-login, mobly-paired)."""

from __future__ import annotations

import json
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape

from testbench.config_loader import load_config, repo_root
from testbench.controllers.mobly_android import discover_devices
from testbench.controllers.server_fixture import ServerFixtureManager
from testbench.controllers.web_playwright import resolve_storage_state, save_storage_state
from testbench.drivers.release_check import run_safe_release_check
from testbench.reporting.html_report import rebuild_date_index
from testbench.reporting.lan_server import ensure_windows_firewall_rule, serve_reports_lan
from testbench.settings_store import bootstrap_local_config, resolve_project_dir


def serve_loop(console: Console, reports_root: Path, port: int, open_url: str | None = None, host: str = "0.0.0.0") -> None:
    try:
        httpd, url = serve_reports_lan(reports_root, host=host, port=port)
    except OSError as exc:
        console.print(f"[yellow]Could not listen on port {port} ({exc}). Reports may already be served at http://127.0.0.1:{port}/[/]")
        if open_url:
            webbrowser.open(open_url)
        return
    where = "Home Wi-Fi" if host == "0.0.0.0" else host
    console.print(f"\n[bold green]TestBench Reports live on {where}:[/]  [bold cyan]{url}[/]")
    console.print(
        f"[dim]Localhost: http://127.0.0.1:{port}/  |  Supports mobile MP4 seeking (HTTP 206)  |  Ctrl+C to stop[/]"
    )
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


def register_secondary_commands(app: typer.Typer, console: Console) -> None:
    """Register setup, release-check, web-login, report, serve, and mobly-paired commands on `app`."""

    @app.command("setup")
    @app.command("start")
    def setup_command(
        port: int = typer.Option(8787, "--port", help="TCP port for the Home Wi-Fi Dashboard & Settings UI"),
        host: str = typer.Option("0.0.0.0", "--host", help="Address to listen on; 127.0.0.1 keeps reports on this PC, for use behind an HTTPS proxy"),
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
        if host == "0.0.0.0":
            ok, fw_msg = ensure_windows_firewall_rule(port)
            console.print(f"[{'green' if ok else 'yellow'}]{fw_msg}[/]")

        if not serve_now:
            host_flag = f" --host {host}" if host != "0.0.0.0" else ""
            console.print(f"[green]Setup complete.[/] Run `uv run tb serve{host_flag} --port {port}` to launch the dashboard.")
            return

        open_host = "127.0.0.1" if host in ("", "0.0.0.0") else (f"[{host}]" if ":" in host and not host.startswith("[") else host)
        serve_loop(console, reports_root, port, open_url=f"http://{open_host}:{port}/" if open_browser else None, host=host)

    @app.command("release-check")
    def release_check(
        project: str = typer.Option(..., "-p", "--project", help="Android project id"),
        release_variant: str = typer.Option("ProdRelease", "--release-variant", help="Release build variant"),
        avd: str = typer.Option("P10P", "--avd", help="Emulator used for the release smoke test"),
        keep_emulator: bool = typer.Option(False, "--keep-emulator", help="Leave the started emulator running"),
        allow_no_phones: bool = typer.Option(False, "--allow-no-phones", help="Allow green exit when no physical phone is connected"),
    ) -> None:
        """Build Dev + Release, smoke the release on an emulator, install on phones only when green."""
        cfg = load_config()
        res = run_safe_release_check(
            cfg, project, release_variant=release_variant, avd_name=avd,
            keep_emulator=keep_emulator, allow_no_phones=allow_no_phones,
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
        host: str = typer.Option("0.0.0.0", "--host", help="Address to listen on; 127.0.0.1 keeps reports on this PC, for use behind an HTTPS proxy"),
        check_firewall: bool = typer.Option(True, "--firewall/--no-firewall", help="Check/configure Private Wi-Fi firewall rule"),
    ) -> None:
        """Serve all date-wise HTML reports & MP4 videos over home Wi-Fi to phones, tablets, and laptops."""
        cfg = load_config()
        reports_root = cfg.root_dir / "reports"
        rebuild_date_index(reports_root)
        if check_firewall and host == "0.0.0.0":
            ok, fw_msg = ensure_windows_firewall_rule(port)
            console.print(f"[{'green' if ok else 'yellow'}]{fw_msg}[/]")
        serve_loop(console, reports_root, port, host=host)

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
        if not devs:
            console.print("[red]No usable Android devices connected for mobly-paired.[/]")
            raise typer.Exit(code=1)
        tb_cfg.write_text(
            json.dumps(
                {"TestBeds": [{"Name": f"Paired_{project}", "Controllers": {"AndroidDevice": devs}, "TestParams": {"project_id": project}}]},
                indent=2,
            ),
            encoding="utf-8",
        )
        proc = subprocess.run([sys.executable, str(suite), "-c", str(tb_cfg)], cwd=str(cfg.root_dir))
        raise typer.Exit(code=proc.returncode)
