"""Supervised background server fixture for Web/PWA (DeskDeck) and paired Desktop servers."""

from __future__ import annotations

import collections
import subprocess
import threading
import time
from pathlib import Path

import httpx

from testbench.models import ProjectConfig
from testbench.settings_store import resolve_project_dir


class ManagedServer:
    """Keeps a background server process alive while buffering its stdout/stderr per flow."""

    def __init__(self, project_id: str, proc: subprocess.Popen[str]) -> None:
        self.project_id = project_id
        self.proc = proc
        self._buf: collections.deque[str] = collections.deque(maxlen=1000)
        self._lock = threading.Lock()
        self._cursor = 0
        self._total = 0
        self._t_out = threading.Thread(target=self._pump, args=(proc.stdout, "STDOUT"), daemon=True)
        self._t_err = threading.Thread(target=self._pump, args=(proc.stderr, "STDERR"), daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _pump(self, stream: object, tag: str) -> None:
        if stream is None:
            return
        for line in iter(stream.readline, ""):  # type: ignore[attr-defined]
            with self._lock:
                self._buf.append(f"[{self.project_id}:{tag}] {line.rstrip()}")
                self._total += 1

    def mark_flow_start(self) -> int:
        with self._lock:
            return self._total

    def read_since(self, mark: int) -> list[str]:
        with self._lock:
            delta = max(0, self._total - mark)
            if delta == 0:
                return []
            items = list(self._buf)
            return items[-min(delta, len(items)) :]

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()


class ServerFixtureManager:
    """Starts and probes DeskDeck / paired servers if offline, captures live logs, and keeps them ready."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self._servers: dict[str, ManagedServer] = {}

    def probe_http(self, url: str, ignore_https: bool = True, timeout: float = 2.5) -> bool:
        try:
            with httpx.Client(verify=not ignore_https, timeout=timeout) as client:
                r = client.get(url)
                return r.status_code < 500
        except Exception:
            return False

    def ensure_web_server(self, project: ProjectConfig, wait_sec: int = 12) -> tuple[bool, str]:
        """Ensure project's web server (e.g. DeskDeck `node server.js`) is reachable."""
        web = project.web
        if not web or not web.server_cmd:
            return True, "no server_cmd required"
        if self.probe_http(web.base_url, ignore_https=web.ignore_https_errors):
            return True, f"Reused running server at {web.base_url}"

        if project.id in self._servers and self._servers[project.id].proc.poll() is None:
            if self.probe_http(web.base_url, ignore_https=web.ignore_https_errors):
                return True, f"Managed server ready at {web.base_url}"

        cwd = resolve_project_dir(self.workspace_root, project.path)
        proc = subprocess.Popen(
            web.server_cmd,
            cwd=str(cwd),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        managed = ManagedServer(project.id, proc)
        self._servers[project.id] = managed

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if proc.poll() is not None:
                err_tail = "\n".join(managed.read_since(0)[-10:])
                return False, f"Server '{web.server_cmd}' exited early:\n{err_tail}"
            if self.probe_http(web.base_url, ignore_https=web.ignore_https_errors):
                return True, f"Started supervised server '{web.server_cmd}' at {web.base_url}"
            time.sleep(0.8)
        return False, f"Timed out waiting for {web.base_url} after launching '{web.server_cmd}'"

    def mark_start(self, project_id: str) -> int:
        srv = self._servers.get(project_id)
        return srv.mark_flow_start() if srv else 0

    def collect_logs(self, project_id: str, mark: int) -> list[str]:
        srv = self._servers.get(project_id)
        return srv.read_since(mark) if srv else []

    def stop_non_persistent(self, projects: dict[str, ProjectConfig]) -> None:
        """Stop supervised servers unless `keep_running: true`."""
        for pid, srv in list(self._servers.items()):
            proj = projects.get(pid)
            keep = bool(proj and proj.web and proj.web.keep_running)
            if not keep:
                srv.stop()
                self._servers.pop(pid, None)
