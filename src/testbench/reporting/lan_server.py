"""Home Wi-Fi LAN report server with HTTP 206 Range MP4 streaming and live E2E Settings API."""

from __future__ import annotations

import http.server
import json
import mimetypes
import re
import socket
import socketserver
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from testbench.config_loader import load_config, repo_root
from testbench.settings_store import (
    inspect_devices_settings,
    inspect_project_paths,
    save_devices_settings,
    save_project_paths,
)


def detect_lan_ipv4() -> str:
    """Return this machine's active LAN Wi-Fi/Ethernet IPv4 address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return "127.0.0.1"


def _make_range_handler(root_dir: Path, bench_root: Path) -> type[http.server.SimpleHTTPRequestHandler]:
    root_str = str(root_dir.resolve())

    class RangeHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
        """Serves static HTML reports, HTTP 206 MP4 byte ranges, and /api/settings/* endpoints."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=root_str, **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, data: Any) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > 2_000_000:
                return {}
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            parsed_path = urlparse(self.path).path
            if parsed_path == "/api/health":
                self._send_json(200, {"ok": True, "lan_ip": detect_lan_ipv4()})
                return
            if parsed_path == "/api/settings/project-paths":
                try:
                    cfg = load_config(bench_root)
                    self._send_json(200, inspect_project_paths(cfg))
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            if parsed_path == "/api/settings/devices":
                try:
                    self._send_json(200, inspect_devices_settings(bench_root))
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            range_header = self.headers.get("Range")
            if not range_header:
                super().do_GET()
                return

            fs_path = Path(self.translate_path(self.path))
            if not fs_path.is_file():
                super().do_GET()
                return

            file_size = fs_path.stat().st_size
            m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
            if not m:
                super().do_GET()
                return

            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else file_size - 1
            if start >= file_size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            end = min(end, file_size - 1)
            length = end - start + 1

            ctype = mimetypes.guess_type(str(fs_path))[0] or "application/octet-stream"
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            with fs_path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    remaining -= len(chunk)

        def do_POST(self) -> None:  # noqa: N802
            parsed_path = urlparse(self.path).path
            if parsed_path == "/api/settings/project-paths":
                try:
                    payload = self._read_json_body()
                    updated = save_project_paths(bench_root, payload)
                    from testbench.reporting.html_report import rebuild_date_index

                    rebuild_date_index(root_dir)
                    self._send_json(200, updated)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return
            if parsed_path == "/api/settings/devices":
                try:
                    payload = self._read_json_body()
                    updated = save_devices_settings(bench_root, payload)
                    self._send_json(200, updated)
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return
            self._send_json(404, {"error": "Unknown API endpoint"})

        def end_headers(self) -> None:
            self.send_header("Accept-Ranges", "bytes")
            super().end_headers()

    return RangeHTTPRequestHandler


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve_reports_lan(
    reports_root: Path,
    host: str = "0.0.0.0",
    port: int = 8787,
    bench_root: Path | None = None,
) -> tuple[_ThreadedTCPServer, str]:
    """Start the Range-capable report server + E2E Settings API bound to LAN Wi-Fi and return (server, lan_url)."""
    reports_root.mkdir(parents=True, exist_ok=True)
    broot = bench_root or repo_root()
    handler = _make_range_handler(reports_root, broot)
    httpd = _ThreadedTCPServer((host, port), handler)
    lan_ip = detect_lan_ipv4()
    url = f"http://{lan_ip}:{port}/"
    return httpd, url


def ensure_windows_firewall_rule(port: int = 8787) -> tuple[bool, str]:
    """Check if a Windows Private-network firewall rule exists for the LAN report port."""
    import os

    if os.name != "nt":
        return True, "Non-Windows host — skipped Windows Firewall check."
    rule_name = f"TestBench Reports LAN ({port})"
    chk = subprocess.run(
        ["netsh", "advfirewall", "firewall", "show", "rule", f"name={rule_name}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if chk.returncode == 0 and rule_name in (chk.stdout or ""):
        return True, f"Firewall rule '{rule_name}' is active."
    return (
        False,
        f"Port {port} may need a Private Wi-Fi firewall rule. Run once in an Admin terminal:\n"
        f'  netsh advfirewall firewall add rule name="{rule_name}" dir=in action=allow '
        f"protocol=TCP localport={port} profile=private",
    )
