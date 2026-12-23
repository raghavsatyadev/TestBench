"""Loopback MCP client for AndroidWorld (with automatic ADB fallback)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx


class AndroidWorldClient:
    """Talks to AndroidWorld's local HTTP MCP server when available, else falls back to adb."""

    def __init__(self, adb_path: str = "adb", timeout_sec: float = 20.0) -> None:
        self.adb_path = adb_path
        self.timeout_sec = timeout_sec
        self._url: str | None = None
        self._token: str | None = None
        self._session_id: str | None = None
        self._req_id = 0
        self._discover()

    def _discover(self) -> None:
        cfg_dir = Path.home() / ".androidworld"
        for name in ("state.json",):
            path = cfg_dir / name
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                port = data.get("mcpPort")
                token = data.get("mcpToken")
                access = str(data.get("mcpAccess", "Off"))
                if port and access.lower() != "off":
                    self._url = f"http://127.0.0.1:{port}/mcp"
                    self._token = token
                    return
            except Exception:
                continue

    def is_available(self) -> bool:
        if not self._url:
            return False
        if self._session_id:
            return True
        return self._initialize()

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _initialize(self) -> bool:
        if not self._url:
            return False
        self._req_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "testbench", "version": "0.1.0"},
            },
        }
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(self._url, json=payload, headers=self._headers())
            if resp.status_code == 200:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid
                return True
        except Exception:
            pass
        return False

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """Invoke an AndroidWorld MCP tool; returns parsed response or None if unavailable."""
        if not self.is_available() or not self._url:
            return None
        self._req_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        try:
            with httpx.Client(timeout=self.timeout_sec) as client:
                resp = client.post(self._url, json=payload, headers=self._headers())
            if resp.status_code == 200:
                body = resp.json()
                if "result" in body:
                    return body["result"]
        except Exception:
            self._session_id = None
        return None

    def _extract_text(self, result: dict[str, Any] | None) -> str:
        if not result:
            return ""
        chunks: list[str] = []
        for item in result.get("content", []):
            if item.get("type") == "text":
                chunks.append(str(item.get("text", "")))
        return "\n".join(chunks)

    def screenshot(self, serial: str, out_path: Path) -> bool:
        """Take a PNG screenshot via AndroidWorld MCP (preferred) or adb exec-out screencap."""
        out_path.parent.mkdir(parents=True, exist_ok=True)
        res = self.call_tool("screenshot", {"serial": serial})
        if res and not res.get("isError"):
            for item in res.get("content", []):
                if item.get("type") == "image" and item.get("data"):
                    out_path.write_bytes(base64.b64decode(item["data"]))
                    return True
        try:
            proc = subprocess.run(
                [self.adb_path, "-s", serial, "exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG"):
                out_path.write_bytes(proc.stdout)
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        return False

    def _clear_stale_uiautomation(self, serial: str) -> None:
        """Release any lingering UiAutomation registration that blocks `uiautomator dump`."""
        for cmd in (
            [self.adb_path, "-s", serial, "shell", "am", "force-stop", "dev.mobile.maestro"],
            [self.adb_path, "-s", serial, "shell", "am", "force-stop", "dev.mobile.maestro.test"],
            [self.adb_path, "-s", serial, "shell", "am", "force-stop", "com.callstack.agentdevice.snapshothelper"],
            [self.adb_path, "-s", serial, "shell", "pkill", "-f", "uiautomator"],
        ):
            try:
                subprocess.run(cmd, capture_output=True, timeout=5)
            except Exception:
                pass

    def get_ui_dump(self, serial: str, out_path: Path) -> str:
        """Capture structured UI tree via AndroidWorld MCP or uiautomator dump (auto-clears stale UiAutomation)."""
        out_path.parent.mkdir(parents=True, exist_ok=True)
        res = self.call_tool("get_ui", {"serial": serial})
        text = self._extract_text(res)
        if text and not (res or {}).get("isError"):
            out_path.write_text(text, encoding="utf-8")
            return text
        for attempt in range(2):
            try:
                subprocess.run(
                    [self.adb_path, "-s", serial, "shell", "rm", "-f", "/sdcard/tb_uidump.xml"],
                    capture_output=True,
                    timeout=8,
                )
                subprocess.run(
                    [self.adb_path, "-s", serial, "shell", "uiautomator", "dump", "/sdcard/tb_uidump.xml"],
                    capture_output=True,
                    timeout=15,
                )
                proc = subprocess.run(
                    [self.adb_path, "-s", serial, "shell", "cat", "/sdcard/tb_uidump.xml"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                xml = (proc.stdout or "").strip()
            except (OSError, subprocess.SubprocessError):
                xml = ""
            if xml:
                out_path.write_text(xml, encoding="utf-8")
                return xml
            if attempt == 0:
                self._clear_stale_uiautomation(serial)
        out_path.write_text("", encoding="utf-8")
        return ""

    def get_last_crash(self, serial: str, package: str, since_ts: str | None = None) -> str:
        res = self.call_tool("get_last_crash", {"serial": serial, "package": package})
        if res and not res.get("isError"):
            text = self._extract_text(res)
            if text and not since_ts:
                return text
        cmd = [self.adb_path, "-s", serial, "logcat", "-d", "-b", "crash", "-v", "threadtime"]
        if since_ts:
            cmd.extend(["-T", since_ts])
        else:
            cmd.extend(["-t", "80"])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            out = proc.stdout or ""
            return out if package in out else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def accessibility_audit(self, serial: str) -> str:
        res = self.call_tool("accessibility_audit", {"serial": serial})
        return self._extract_text(res)

    def tap(self, serial: str, x: int, y: int) -> bool:
        """Tap at pixel coordinates. Always adb: the MCP `tap` tool takes dp."""
        try:
            proc = subprocess.run(
                [self.adb_path, "-s", serial, "shell", "input", "tap", str(x), str(y)],
                capture_output=True,
                timeout=10,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def open_app(self, serial: str, package: str, activity: str | None = None) -> bool:
        mcp_res = self.call_tool("open_app", {"serial": serial, "package": package})
        if mcp_res is not None:
            return not bool(mcp_res.get("isError"))
        if activity:
            cmd = [self.adb_path, "-s", serial, "shell", "am", "start", "-n", f"{package}/{activity}"]
        else:
            # Resolve LAUNCHER activity instead of `monkey` (monkey flips auto-rotate on)
            resolved = self._resolve_launcher_component(serial, package)
            if not resolved:
                return False
            cmd = [self.adb_path, "-s", serial, "shell", "am", "start", "-n", resolved]
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15
            )
        except (OSError, subprocess.SubprocessError):
            return False
        combined = ((res.stdout or "") + "\n" + (res.stderr or "")).lower()
        if res.returncode != 0 or "error:" in combined or "exception" in combined or "does not exist" in combined:
            return False
        return True

    def _resolve_launcher_component(self, serial: str, package: str) -> str | None:
        try:
            proc = subprocess.run(
                [
                    self.adb_path, "-s", serial, "shell", "cmd", "package",
                    "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", package,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for line in reversed((proc.stdout or "").splitlines()):
            line = line.strip()
            if "/" in line and line.startswith(f"{package}/"):
                return line
        return None
