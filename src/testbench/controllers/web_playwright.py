"""Playwright Web & Mobile-PWA controller with native video, screenshots, and console/network logs."""

from __future__ import annotations

import http.server
import os
import re
import socketserver
import threading
import time
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Browser, expect, sync_playwright

from testbench.audit.a11y_audit import audit_web_page, merge_a11y_results
from testbench.models import A11yAuditResult, FlowStep, WebConfig


class _LocalStaticServer:
    """Lightweight static file server for testing local web builds (e.g. portfolio)."""

    def __init__(self, directory: Path, port: int) -> None:
        self.directory = directory
        self.port = port
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> str:
        if not self.directory.is_dir():
            raise FileNotFoundError(f"Static serve directory not found: {self.directory}")
        dir_str = str(self.directory)

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=dir_str, **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        class _ThreadedServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = os.name != "nt"
            daemon_threads = True
            request_queue_size = 128

            def handle_error(self, request: Any, client_address: Any) -> None:
                # Ignore benign client aborts when browser cancels media/range requests during navigation
                pass

        self._httpd = _ThreadedServer(("127.0.0.1", self.port), QuietHandler)
        actual_port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{actual_port}"

    def __exit__(self, *_: Any) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


def resolve_storage_state(root_dir: Path, value: str | None) -> Path | None:
    """`storage_state: deskdeck` -> config/auth/deskdeck.json; a path with a suffix is taken as written."""
    if not value:
        return None
    given = Path(value)
    return root_dir / given if given.suffix else root_dir / "config" / "auth" / f"{value}.json"


def save_storage_state(
    web: WebConfig,
    project_root: Path,
    out_path: Path,
    wait_for_user: Callable[[], object],
) -> None:
    """Open a visible browser, let the user sign in by hand, then save cookies + localStorage."""

    def _login(base_url: str) -> None:
        with sync_playwright() as pw:
            browser = _launch_browser(pw, 1366, 860, headless=False)
            context = browser.new_context(ignore_https_errors=web.ignore_https_errors, no_viewport=True)
            context.new_page().goto(base_url, wait_until="domcontentloaded")
            wait_for_user()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(out_path))
            browser.close()

    if web.local_serve_dir and web.local_port:
        with _LocalStaticServer(project_root / web.local_serve_dir, web.local_port) as local_url:
            _login(local_url)
    else:
        _login(web.base_url)


def _launch_browser(pw: Any, width: int, height: int, headless: bool = True) -> Browser:
    """Launch Playwright Chromium, falling back to system Chrome or Edge with exact 1x scale & window size."""
    launch_args = [
        "--force-device-scale-factor=1",
        f"--window-size={width},{height}",
    ]
    if headless:
        launch_args.append("--hide-scrollbars")
    for kwargs in (
        {"headless": headless, "args": launch_args},
        {"headless": headless, "channel": "chrome", "args": launch_args},
        {"headless": headless, "channel": "msedge", "args": launch_args},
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
    storage_state: Path | None = None,
    viewport_size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Execute a Playwright flow, recording video, screenshots, console & failed network logs."""
    if not steps:
        return {
            "ok": False,
            "error": "Web flow has no steps to run.",
            "stdout": "",
            "console_logs": [],
            "network_errors": [],
            "screenshots": [],
            "video_file": None,
            "step_records": [],
            "a11y_audit": A11yAuditResult().model_dump(),
        }

    shots_dir = artifacts_dir / "screenshots"
    video_dir = artifacts_dir / "video_raw"
    shots_dir.mkdir(parents=True, exist_ok=True)
    video_dir.mkdir(parents=True, exist_ok=True)

    console_logs: list[str] = []
    network_errors: list[str] = []
    screenshots: list[str] = []
    trace_lines: list[str] = []
    step_records: list[dict[str, Any]] = []
    a11y = A11yAuditResult()
    video_path: str | None = None
    ok = True
    error_msg = ""

    if viewport_size:
        resolved_viewport = {"width": int(viewport_size[0]), "height": int(viewport_size[1])}
    else:
        resolved_viewport = {"width": 412, "height": 916} if mobile_viewport else {"width": 1366, "height": 860}

    def _execute(base_url: str) -> None:
        nonlocal ok, error_msg, video_path, a11y
        # Use even dimensions for libx264 yuv420p and force 1x scale so screencast never pads grey canvas
        viewport = resolved_viewport
        video_size = {
            "width": viewport["width"] + (viewport["width"] % 2),
            "height": viewport["height"] + (viewport["height"] % 2),
        }
        with sync_playwright() as pw:
            browser = _launch_browser(pw, viewport["width"], viewport["height"])
            ctx_kwargs: dict[str, Any] = {
                "viewport": viewport,
                "device_scale_factor": 1,
                "is_mobile": mobile_viewport,
                "has_touch": mobile_viewport,
                "ignore_https_errors": web.ignore_https_errors,
                "storage_state": str(storage_state) if storage_state else None,
            }
            context = browser.new_context(
                **ctx_kwargs,
                record_video_dir=str(video_dir),
                record_video_size=video_size,
            )
            try:
                page = context.new_page()
            except Exception as exc:
                if "ffmpeg" in str(exc).lower() and "executable doesn't exist" in str(exc).lower():
                    context.close()
                    context = browser.new_context(**ctx_kwargs)
                    page = context.new_page()
                else:
                    raise
            t0 = time.monotonic()  # video recording starts with the page
            page.on("console", lambda m: console_logs.append(f"[{m.type.upper()}] {m.text}"))
            page.on("pageerror", lambda e: console_logs.append(f"[PAGEERROR] {e}"))
            page.on(
                "response",
                lambda r: network_errors.append(f"[HTTP {r.status}] {r.url}") if r.status >= 400 else None,
            )
            audited_states: set[str] = set()
            page_audits: list[A11yAuditResult] = []

            def _sample_a11y(force: bool = False) -> None:
                try:
                    if page.is_closed() or page.url == "about:blank":
                        return
                    theme = page.evaluate("document.documentElement?.getAttribute('data-theme') || ''")
                    key = f"{page.url}#{theme}"
                    if not force and key in audited_states:
                        return
                    audited_states.add(key)
                    page_audits.append(audit_web_page(page))
                except Exception:
                    pass

            try:
                for idx, step in enumerate(steps, start=1):
                    act = step.action.lower()
                    timeout_ms = step.timeout_sec * 1000
                    # Stamped at step start so the report can seek the video there
                    record: dict[str, Any] = {
                        "index": idx,
                        "action": act,
                        "target": step.target or "",
                        "timestamp_sec": round(time.monotonic() - t0, 2),
                        "screenshot_path": None,
                        "note": "",
                    }
                    step_records.append(record)
                    if act == "goto":
                        target = step.target or "/"
                        url = target if target.startswith("http") else base_url.rstrip("/") + "/" + target.lstrip("/")
                        resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                        if resp is not None and resp.status >= 400 and not step.allow_http_error:
                            raise AssertionError(f"Navigation to {url} returned HTTP {resp.status}")
                        try:
                            page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 4000))
                        except Exception:
                            pass
                        page.wait_for_timeout(700)
                        _sample_a11y()
                        trace_lines.append(f"Step {idx}: goto {url}")
                    elif act == "reload":
                        resp = page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                        if resp is not None and resp.status >= 400 and not step.allow_http_error:
                            raise AssertionError(f"Reload of {page.url} returned HTTP {resp.status}")
                        try:
                            page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 4000))
                        except Exception:
                            pass
                        page.wait_for_timeout(600)
                        _sample_a11y()
                        trace_lines.append(f"Step {idx}: reload {page.url}")
                    elif act == "go_back":
                        page.go_back(wait_until="domcontentloaded", timeout=timeout_ms)
                        page.wait_for_timeout(500)
                        _sample_a11y()
                        trace_lines.append(f"Step {idx}: browser go_back -> {page.url}")
                    elif act == "assert_visible":
                        locator = page.locator(step.target or "body").first
                        locator.wait_for(state="visible", timeout=timeout_ms)
                        trace_lines.append(f"Step {idx}: visible {step.target}")
                    elif act in ("assert_hidden", "assert_not_visible"):
                        locator = page.locator(step.target or "").first
                        locator.wait_for(state="hidden", timeout=timeout_ms)
                        trace_lines.append(f"Step {idx}: hidden {step.target}")
                    elif act in ("assert_text", "assert_text_any"):
                        needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
                        if not needles:
                            raise AssertionError(f"{act} requires a non-empty value")
                        pattern = re.compile("|".join(re.escape(n) for n in needles), re.IGNORECASE)
                        expect(page.locator("body")).to_contain_text(pattern, timeout=timeout_ms, use_inner_text=True)
                        trace_lines.append(f"Step {idx}: text matched {needles}")
                    elif act == "assert_attr":
                        loc = page.locator(step.target or "html").first
                        spec = step.value or ""
                        if "!=" in spec:
                            attr, unwanted = spec.split("!=", 1)
                            actual = loc.get_attribute(attr.strip())
                            if actual == unwanted.strip():
                                raise AssertionError(f"Attr {attr.strip()} unexpectedly equals '{unwanted.strip()}'")
                        elif "=" in spec:
                            attr, expected = spec.split("=", 1)
                            actual = loc.get_attribute(attr.strip())
                            if actual != expected.strip():
                                raise AssertionError(
                                    f"Attr {attr.strip()} expected '{expected.strip()}', got '{actual}'"
                                )
                        else:
                            actual = loc.get_attribute(spec.strip())
                            if actual is None:
                                raise AssertionError(f"Attr '{spec.strip()}' missing on {step.target}")
                        trace_lines.append(f"Step {idx}: verified attr {spec} on {step.target}")
                    elif act == "assert_url_contains":
                        needle = step.value or ""
                        if needle not in page.url:
                            raise AssertionError(f"Expected URL to contain '{needle}', got '{page.url}'")
                        trace_lines.append(f"Step {idx}: URL contains '{needle}'")
                    elif act == "assert_no_console_errors":
                        errs = [c for c in console_logs if c.startswith("[ERROR]") or c.startswith("[PAGEERROR]")]
                        if errs:
                            raise AssertionError(f"Console/page errors detected: {errs[:3]}")
                        trace_lines.append(f"Step {idx}: zero console/page errors")
                    elif act == "click":
                        page.locator(step.target or "").first.click(timeout=timeout_ms)
                        page.wait_for_timeout(450)
                        _sample_a11y()
                        trace_lines.append(f"Step {idx}: click {step.target}")
                    elif act == "click_optional":
                        loc = page.locator(step.target or "").first
                        try:
                            loc.wait_for(state="visible", timeout=min(timeout_ms, 3000))
                            loc.click(timeout=min(timeout_ms, 3000))
                            page.wait_for_timeout(400)
                            _sample_a11y()
                            trace_lines.append(f"Step {idx}: optional click {step.target}")
                        except Exception:
                            record["note"] = "skipped (not visible)"
                            trace_lines.append(f"Step {idx}: optional click {step.target} skipped (not visible)")
                    elif act == "fill":
                        page.locator(step.target or "").first.fill(step.value or "", timeout=timeout_ms)
                        page.wait_for_timeout(250)
                        trace_lines.append(f"Step {idx}: fill {step.target}")
                    elif act == "press":
                        key = step.value or "Escape"
                        if step.target:
                            page.locator(step.target).first.press(key, timeout=timeout_ms)
                        else:
                            page.keyboard.press(key)
                        page.wait_for_timeout(400)
                        trace_lines.append(f"Step {idx}: press {key}")
                    elif act == "scroll_to":
                        page.locator(step.target or "body").first.scroll_into_view_if_needed(timeout=timeout_ms)
                        page.wait_for_timeout(350)
                        trace_lines.append(f"Step {idx}: scroll_to {step.target}")
                    elif act == "scroll":
                        delta = int(float(step.value or 600))
                        page.evaluate(
                            """(d) => {
                                const canScroll = el => Boolean(el)
                                    && el.scrollHeight > el.clientHeight + 1
                                    && !['hidden', 'clip'].includes(getComputedStyle(el).overflowY);
                                const se = document.scrollingElement;
                                const el = canScroll(se) ? se : (canScroll(document.body) ? document.body : (se || document.body));
                                if (el) el.scrollBy(0, d);
                            }""",
                            delta,
                        )
                        page.wait_for_timeout(350)
                        trace_lines.append(f"Step {idx}: scroll +{delta}px")
                    elif act == "assert_no_horizontal_overflow":
                        overflow = page.evaluate(
                            """() => {
                                const de = document.documentElement;
                                const b = document.body;
                                return (Boolean(de) && de.scrollWidth > de.clientWidth + 2)
                                    || (Boolean(b) && b.scrollWidth > b.clientWidth + 2);
                            }"""
                        )
                        if overflow:
                            raise AssertionError("Horizontal overflow detected on viewport")
                        trace_lines.append(f"Step {idx}: zero horizontal overflow")
                    elif act == "wait":
                        time.sleep(float(step.value or 1.0))
                        trace_lines.append(f"Step {idx}: wait {step.value or 1.0}s")
                    else:
                        raise ValueError(f"Unknown web step action '{step.action}'")

                    if step.screenshot:
                        shot = shots_dir / f"step_{idx:02d}_{act}.png"
                        page.screenshot(path=str(shot), full_page=False)
                        screenshots.append(str(shot))
                        record["screenshot_path"] = str(shot)
            except Exception as exc:
                ok = False
                error_msg = str(exc)
                if step_records:
                    step_records[-1]["note"] = error_msg
                fail_shot = shots_dir / "failure.png"
                try:
                    page.screenshot(path=str(fail_shot), full_page=False)
                    screenshots.append(str(fail_shot))
                    if step_records:
                        step_records[-1]["screenshot_path"] = str(fail_shot)
                except Exception:
                    pass
            finally:
                _sample_a11y(force=not page_audits)
                a11y = merge_a11y_results(page_audits)
                raw_vid = page.video.path() if page.video else None
                context.close()
                browser.close()
                if raw_vid and Path(raw_vid).exists():
                    video_path = str(raw_vid)

    if web.local_serve_dir is not None and web.local_port is not None:
        serve_path = project_root / web.local_serve_dir
        try:
            with _LocalStaticServer(serve_path, web.local_port) as local_url:
                _execute(local_url)
        except OSError as exc:
            ok = False
            error_msg = f"Local static server failed ({serve_path} on port {web.local_port}): {exc}"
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
        "step_records": step_records,
        "a11y_audit": a11y.model_dump(),
        "viewport": resolved_viewport,
    }
