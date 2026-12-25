"""Home Wi-Fi LAN report server with HTTP 206 Range MP4 streaming and live E2E Settings API."""

from __future__ import annotations

import http.server
import ipaddress
import json
import mimetypes
import os
import re
import socket
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from testbench.config_loader import load_config, repo_root
from testbench.reporting.run_cleanup import CleanupError, delete_reports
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


def _is_loopback_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    except ValueError:
        return False


def _host_name(host_header: str) -> str:
    """Extract the bare lower-cased hostname or IP from an HTTP Host header."""
    host = (host_header or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return ""
        rest = host[end + 1 :]
        if rest and not (rest.startswith(":") and len(rest) > 1 and rest[1:].isascii() and rest[1:].isdigit()):
            return ""
        return host[1:end]
    if host.count(":") == 1:
        name, port = host.rsplit(":", 1)
        return name if port and port.isascii() and port.isdigit() else ""
    if ":" in host:
        return ""
    return host


def _is_loopback_host(host_header: str) -> bool:
    hostname = _host_name(host_header)
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    return _is_loopback_ip(hostname)


_PROXY_HEADERS = ("Via", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP")


def _make_range_handler(root_dir: Path, bench_root: Path) -> type[http.server.SimpleHTTPRequestHandler]:
    root_str = str(root_dir.resolve())
    delete_lock = threading.Lock()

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
                self._send_json(200, {"ok": True, "lan_ip": detect_lan_ipv4(), "can_delete": self._is_this_pc()})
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

        def _came_through_proxy(self) -> bool:
            """A proxy on this PC connects from loopback on behalf of other devices, so its requests are never local."""
            return any(self.headers.get(name) is not None for name in _PROXY_HEADERS)

        def _is_this_pc(self) -> bool:
            """True when the browser runs on this computer, also when it opened the report by its Wi-Fi address."""
            if self._came_through_proxy():
                return False
            client_ip = str(self.client_address[0]) if self.client_address else ""
            host_hdr = (self.headers.get("Host") or "").strip()
            if _is_loopback_ip(client_ip):
                return _is_loopback_host(host_hdr)
            own_ip = str(self.connection.getsockname()[0])
            return client_ip == own_ip and _host_name(host_hdr) == own_ip

        def _check_delete_authorized(self) -> tuple[int, str] | None:
            if not self._is_this_pc():
                return 403, "Reports can only be deleted from the computer they are stored on."
            return self._check_same_origin_json((self.headers.get("Host") or "").strip())

        def _check_write_authorized(self) -> tuple[int, str] | None:
            client_ip = str(self.client_address[0]) if self.client_address else ""
            if self._came_through_proxy() or not _is_loopback_ip(client_ip):
                return 403, "Settings writes are only allowed from this PC (loopback)."
            host_hdr = (self.headers.get("Host") or "").strip()
            if not _is_loopback_host(host_hdr):
                return 403, "Host header must be a loopback address."
            return self._check_same_origin_json(host_hdr)

        def _check_same_origin_json(self, host_hdr: str) -> tuple[int, str] | None:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return 415, "Content-Type must be application/json."
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                parsed_origin = urlparse(origin)
                if parsed_origin.scheme not in ("http", "https") or parsed_origin.netloc.lower() != host_hdr.lower():
                    return 403, "Cross-origin write blocked."
            else:
                referer = (self.headers.get("Referer") or "").strip()
                if referer:
                    parsed_ref = urlparse(referer)
                    if parsed_ref.netloc.lower() != host_hdr.lower():
                        return 403, "Cross-origin referer blocked."
            return None

        def do_POST(self) -> None:  # noqa: N802
            parsed_path = urlparse(self.path).path
            if parsed_path == "/api/runs/delete":
                err = self._check_delete_authorized()
                if err is not None:
                    self._send_json(err[0], {"error": err[1]})
                    return
                try:
                    payload = self._read_json_body()
                    with delete_lock:
                        self._send_json(200, delete_reports(root_dir, payload.get("date"), payload.get("run_id")))
                except CleanupError as exc:
                    self._send_json(exc.status, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return
            if parsed_path in ("/api/settings/project-paths", "/api/settings/devices"):
                err = self._check_write_authorized()
                if err is not None:
                    self._send_json(err[0], {"error": err[1]})
                    return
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
    allow_reuse_address = os.name != "nt"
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
    shown_host = detect_lan_ipv4() if host in ("", "0.0.0.0") else host
    url_host = f"[{shown_host}]" if ":" in shown_host and not shown_host.startswith("[") else shown_host
    url = f"http://{url_host}:{port}/"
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
