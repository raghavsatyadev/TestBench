"""Playwright Web & Mobile-PWA controller with native video, screenshots, and console/network logs."""

from __future__ import annotations

import http.server
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, sync_playwright

from testbench.models import FlowStep, WebConfig


class _LocalStaticServer:
    """Lightweight static file server for testing local web builds (e.g. portfolio)."""

    def __init__(self, directory: Path, port: int) -> None:
        self.directory = directory
        self.port = port
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> str:
        dir_str = str(self.directory)

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=dir_str, **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        socketserver.TCPServer.allow_reuse_address = True
        self._httpd = socketserver.TCPServer(("127.0.0.1", self.port), QuietHandler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self.port}"

    def __exit__(self, *_: Any) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


def _launch_browser(pw: Any, width: int, height: int) -> Browser:
    """Launch Playwright Chromium, falling back to system Chrome or Edge with exact 1x scale & window size."""
    launch_args = [
        "--force-device-scale-factor=1",
        f"--window-size={width},{height}",
        "--hide-scrollbars",
    ]
    for kwargs in (
        {"headless": True, "args": launch_args},
        {"headless": True, "channel": "chrome", "args": launch_args},
        {"headless": True, "channel": "msedge", "args": launch_args},
    ):
        try:
            return pw.chromium.launch(**kwargs)
        except Exception:
            continue
    raise RuntimeError("No Playwright browser or system Chrome/Edge found. Run `playwright install chromium`.")


def run_web_flow(
    web: WebConfig,
    project_root: Path,
    steps: list[FlowStep],
    artifacts_dir: Path,
    mobile_viewport: bool = False,
) -> dict[str, Any]:
    """Execute a Playwright flow, recording video, screenshots, console & failed network logs."""
    shots_dir = artifacts_dir / "screenshots"
    video_dir = artifacts_dir / "video_raw"
    shots_dir.mkdir(parents=True, exist_ok=True)
    video_dir.mkdir(parents=True, exist_ok=True)

    console_logs: list[str] = []
    network_errors: list[str] = []
    screenshots: list[str] = []
    trace_lines: list[str] = []
    video_path: str | None = None
    ok = True
    error_msg = ""

    def _execute(base_url: str) -> None:
        nonlocal ok, error_msg, video_path
        # Use even dimensions for libx264 yuv420p and force 1x scale so screencast never pads grey canvas
        viewport = {"width": 412, "height": 916} if mobile_viewport else {"width": 1366, "height": 860}
        with sync_playwright() as pw:
            browser = _launch_browser(pw, viewport["width"], viewport["height"])
            context = browser.new_context(
                viewport=viewport,
                device_scale_factor=1,
                is_mobile=mobile_viewport,
                has_touch=mobile_viewport,
                ignore_https_errors=web.ignore_https_errors,
                record_video_dir=str(video_dir),
                record_video_size=viewport,
            )
            page = context.new_page()
            page.on("console", lambda m: console_logs.append(f"[{m.type.upper()}] {m.text}"))
            page.on("pageerror", lambda e: console_logs.append(f"[PAGEERROR] {e}"))
            page.on(
                "response",
                lambda r: network_errors.append(f"[HTTP {r.status}] {r.url}") if r.status >= 400 else None,
            )

            try:
                for idx, step in enumerate(steps, start=1):
                    act = step.action.lower()
                    timeout_ms = step.timeout_sec * 1000
                    if act == "goto":
                        target = step.target or "/"
                        url = target if target.startswith("http") else base_url.rstrip("/") + "/" + target.lstrip("/")
                        page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                        page.wait_for_timeout(700)
                        trace_lines.append(f"Step {idx}: goto {url}")
                    elif act == "assert_visible":
                        locator = page.locator(step.target or "body").first
                        locator.wait_for(state="visible", timeout=timeout_ms)
                        trace_lines.append(f"Step {idx}: visible {step.target}")
                    elif act == "assert_text":
                        body = page.inner_text("body")
                        needle = step.value or ""
                        if needle.lower() not in body.lower():
                            raise AssertionError(f"Expected text '{needle}' not found on page")
                        trace_lines.append(f"Step {idx}: text '{needle}' found")
                    elif act == "click":
                        page.locator(step.target or "").first.click(timeout=timeout_ms)
                        page.wait_for_timeout(400)
                        trace_lines.append(f"Step {idx}: click {step.target}")
                    elif act == "scroll":
                        page.evaluate("window.scrollBy(0, 600)")
                        page.wait_for_timeout(350)
                        trace_lines.append(f"Step {idx}: scroll +600px")
                    elif act == "assert_no_horizontal_overflow":
                        overflow = page.evaluate(
                            "document.documentElement.scrollWidth > document.documentElement.clientWidth + 2"
                        )
                        if overflow:
                            raise AssertionError("Horizontal overflow detected on viewport")
                        trace_lines.append(f"Step {idx}: zero horizontal overflow")
                    elif act == "wait":
                        time.sleep(float(step.value or 1.0))

                    if step.screenshot:
                        shot = shots_dir / f"step_{idx:02d}_{act}.png"
                        page.screenshot(path=str(shot), full_page=False)
                        screenshots.append(str(shot))
            except Exception as exc:
                ok = False
                error_msg = str(exc)
                fail_shot = shots_dir / "failure.png"
                try:
                    page.screenshot(path=str(fail_shot), full_page=False)
                    screenshots.append(str(fail_shot))
                except Exception:
                    pass
            finally:
                raw_vid = page.video.path() if page.video else None
                context.close()
                browser.close()
                if raw_vid and Path(raw_vid).exists():
                    video_path = str(raw_vid)

    if web.local_serve_dir and web.local_port:
        serve_path = project_root / web.local_serve_dir
        with _LocalStaticServer(serve_path, web.local_port) as local_url:
            _execute(local_url)
    else:
        _execute(web.base_url)

    return {
        "ok": ok,
        "error": error_msg,
        "stdout": "\n".join(trace_lines),
        "console_logs": console_logs,
        "network_errors": network_errors,
        "screenshots": screenshots,
        "video_file": video_path,
    }
