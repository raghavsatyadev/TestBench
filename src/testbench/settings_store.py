"""Local config bootstrapping and Dashboard E2E Settings persistence (project_paths.yaml & devices.yaml)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml


def _normalize_ollama_url(raw: str | None) -> str:
    val = (raw or "").strip() or "http://127.0.0.1:11434"
    if not val.startswith(("http://", "https://")):
        val = "http://" + val
    return val


def _is_unc_path(raw: str) -> bool:
    s = (raw or "").strip().replace("\\", "/")
    return s.startswith("//")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def project_paths_file(root: Path) -> Path:
    return root / "config" / "project_paths.yaml"


def devices_config_file(root: Path) -> Path:
    return root / "config" / "devices.yaml"


def resolve_project_dir(workspace_root: Path, proj_path: str) -> Path:
    """Resolve a project folder path (supports both relative paths under workspace_root and absolute paths)."""
    expanded = os.path.expandvars(str(proj_path or "")).strip()
    if not expanded:
        return workspace_root
    p = Path(expanded)
    if p.is_absolute():
        return p
    return (workspace_root / p).resolve()


def _detect_tool(name: str, fallback: str) -> str:
    found = shutil.which(name)
    return found or fallback


def _detect_adb_serials(adb_bin: str) -> list[tuple[str, str]]:
    try:
        proc = subprocess.run([adb_bin, "devices", "-l"], capture_output=True, text=True, timeout=6)
        if proc.returncode != 0:
            return []
        found: list[tuple[str, str]] = []
        for line in proc.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serial = parts[0]
                model = next((tok.split(":", 1)[1] for tok in parts[2:] if tok.startswith("model:")), serial)
                found.append((serial, model))
        return found
    except Exception:
        return []


def bootstrap_local_config(root: Path) -> dict[str, Any]:
    """One-command zero-friction bootstrap: create local gitignored devices.yaml & project_paths.yaml if absent."""
    created: list[str] = []
    default_ws = root.parent.resolve()

    dev_path = devices_config_file(root)
    if not dev_path.exists():
        adb_bin = _detect_tool("adb", "adb")
        devices_block: dict[str, Any] = {
            "emulator_p10p": {
                "serial_match": "emulator-",
                "display_name": "Headless Emulator (P10P)",
                "role": "emulator",
                "avd_name": "P10P",
                "allow_destructive": True,
                "allow_uninstall": True,
                "keep_logged_in": False,
            }
        }
        for idx, (serial, model) in enumerate(_detect_adb_serials(adb_bin), start=1):
            if serial.startswith("emulator-"):
                continue
            key = f"phone_{idx}"
            devices_block[key] = {
                "serial_match": re.escape(serial),
                "display_name": f"{model} ({serial[:10]})",
                "role": "physical",
                "allow_destructive": False,
                "allow_uninstall": False,
                "keep_logged_in": True,
            }

        data = {
            "workspace_root": str(default_ws),
            "important_projects_file": str(default_ws / "Important Projects.txt"),
            "miui_install_script": str(
                default_ws / "agent-workflow" / "skills" / "android" / "android-device-test" / "scripts" / "miui-install.sh"
            ),
            "miui_unlock_script": "${USERPROFILE}/.agents/local-secrets/unlock-mi11xpro.ps1",
            "tools": {
                "adb": adb_bin,
                "scrcpy": _detect_tool("scrcpy", "scrcpy"),
                "ffmpeg": _detect_tool("ffmpeg", "ffmpeg"),
                "maestro": _detect_tool("maestro", "maestro"),
                "cua_driver": _detect_tool("cua-driver", "cua-driver"),
                "artemis_dir": "",
                "ollama_url": _normalize_ollama_url(os.environ.get("OLLAMA_HOST")),
                "vision_model": "qwen3-vl-artemis:8b",
                "explainer_model": "nimble:latest",
                "fallback_explainer_model": "qwen4:latest",
            },
            "ignored_serial_patterns": [],
            "devices": devices_block,
        }
        _atomic_write_text(dev_path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        created.append(str(dev_path))

    paths_file = project_paths_file(root)
    if not paths_file.exists():
        projects_raw = yaml.safe_load((root / "config" / "projects.yaml").read_text(encoding="utf-8")) or {}
        dev_raw = yaml.safe_load(dev_path.read_text(encoding="utf-8")) or {}
        ws_val = str(dev_raw.get("workspace_root") or default_ws)
        mapping = {pid: str(pdata.get("path", pid)) for pid, pdata in projects_raw.get("projects", {}).items()}
        payload = {
            "workspace_root": ws_val,
            "project_paths": mapping,
            "custom_projects": {},
        }
        _atomic_write_text(paths_file, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
        created.append(str(paths_file))

    return {"created": created, "devices_file": str(dev_path), "project_paths_file": str(paths_file)}


def read_project_paths_override(root: Path) -> dict[str, Any]:
    p = project_paths_file(root)
    if not p.exists():
        return {}
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def inspect_project_paths(cfg: Any) -> dict[str, Any]:
    """Build live status payload for the Dashboard E2E Settings panel."""
    pfile = project_paths_file(cfg.root_dir)
    rows: list[dict[str, Any]] = []
    for pid, proj in cfg.projects.items():
        proj_dir = resolve_project_dir(cfg.workspace_root, proj.path)
        tb_dir = proj_dir / (proj.flows_dir or ".testbench")
        yaml_files = sorted(tb_dir.glob("*.yaml")) if tb_dir.exists() else []
        flow_count = 0
        for yf in yaml_files:
            try:
                parsed = yaml.safe_load(yf.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    flow_count += len(parsed)
                elif isinstance(parsed, dict):
                    flow_count += 1
            except Exception:
                pass
        rows.append(
            {
                "id": pid,
                "name": proj.name,
                "archetype": proj.archetype,
                "path": proj.path,
                "resolved_path": str(proj_dir),
                "exists": proj_dir.exists(),
                "flows_dir": proj.flows_dir or ".testbench",
                "journeys_files": [f.name for f in yaml_files],
                "flow_count": flow_count,
                "has_in_repo_journeys": len(yaml_files) > 0,
            }
        )
    return {
        "config_file": str(pfile),
        "workspace_root": str(cfg.workspace_root),
        "projects": rows,
    }


def save_project_paths(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and save workspace_root, project_paths, and optional custom_projects into config/project_paths.yaml."""
    from testbench.config_loader import load_config

    existing = read_project_paths_override(root)
    ws = str(payload.get("workspace_root") or existing.get("workspace_root") or root.parent.resolve()).strip()
    if _is_unc_path(ws):
        raise ValueError("UNC network paths are not allowed for workspace_root.")

    incoming_paths = payload.get("project_paths") or {}
    clean_paths: dict[str, str] = dict(existing.get("project_paths") or {})
    if isinstance(incoming_paths, dict):
        for pid, val in incoming_paths.items():
            key = str(pid).strip()
            v = str(val).strip()
            if _is_unc_path(v):
                raise ValueError(f"UNC network paths are not allowed for project '{key}'.")
            if key and v:
                clean_paths[key] = v

    custom_projects: dict[str, Any] = dict(existing.get("custom_projects") or {})
    new_proj = payload.get("add_project")
    if isinstance(new_proj, dict) and str(new_proj.get("id", "")).strip():
        npid = str(new_proj["id"]).strip().lower().replace(" ", "-")
        npath = str(new_proj.get("path") or npid).strip()
        if _is_unc_path(npath):
            raise ValueError("UNC network paths are not allowed for custom projects.")
        nname = str(new_proj.get("name") or npid).strip()
        narchetype = str(new_proj.get("archetype") or "cmp_full").strip()
        custom_projects[npid] = {
            "name": nname,
            "archetype": narchetype,
            "path": npath,
            "flows_dir": ".testbench",
            "component_tags": [nname],
        }
        clean_paths[npid] = npath
        # Seed a starter .testbench/journeys.yaml if the target folder exists and has none
        resolved = resolve_project_dir(Path(ws), npath)
        tb_dir = resolved / ".testbench"
        if resolved.exists() and not list(tb_dir.glob("*.yaml")):
            tb_dir.mkdir(parents=True, exist_ok=True)
            starter = [
                {
                    "id": f"{npid}_01_smoke",
                    "name": f"Smoke — {nname} Sanity Check",
                    "journey": "static",
                    "driver": "static_cmd",
                    "tier": "smoke",
                    "target_surface": "host",
                    "command": "git status --short",
                    "component_tags": [nname],
                }
            ]
            (tb_dir / "journeys.yaml").write_text(
                yaml.safe_dump(starter, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )

    if payload.get("reset_defaults"):
        projects_raw = yaml.safe_load((root / "config" / "projects.yaml").read_text(encoding="utf-8")) or {}
        clean_paths = {pid: str(pdata.get("path", pid)) for pid, pdata in projects_raw.get("projects", {}).items()}
        custom_projects = {}

    out = {
        "workspace_root": ws,
        "project_paths": clean_paths,
        "custom_projects": custom_projects,
    }
    pfile = project_paths_file(root)
    _atomic_write_text(pfile, yaml.safe_dump(out, sort_keys=False, allow_unicode=True))

    cfg = load_config(root)
    return inspect_project_paths(cfg)


def inspect_devices_settings(root: Path) -> dict[str, Any]:
    """Read devices.yaml tool/AI/device settings for the Dashboard E2E Settings panel."""
    dev_path = devices_config_file(root)
    if not dev_path.exists():
        bootstrap_local_config(root)
    raw = yaml.safe_load(dev_path.read_text(encoding="utf-8")) or {}
    tools = raw.get("tools") or {}
    devices = raw.get("devices") or {}
    adb_bin = str(tools.get("adb") or "adb")
    connected = [{"serial": s, "model": m} for s, m in _detect_adb_serials(adb_bin)]
    fallback_model = str(tools.get("fallback_explainer_model") or tools.get("fast_explainer_model") or "qwen4:latest")
    return {
        "config_file": str(dev_path),
        "tools": {
            "artemis_dir": str(tools.get("artemis_dir") or ""),
            "ollama_url": _normalize_ollama_url(str(tools.get("ollama_url") or "")),
            "vision_model": str(tools.get("vision_model") or "qwen3-vl-artemis:8b"),
            "explainer_model": str(tools.get("explainer_model") or "nimble:latest"),
            "fast_explainer_model": fallback_model,
        },
        "devices": [
            {
                "id": did,
                "display_name": str(d.get("display_name") or did),
                "serial_match": str(d.get("serial_match") or ""),
                "role": str(d.get("role") or "physical"),
                "allow_destructive": bool(d.get("allow_destructive", False)),
                "keep_logged_in": bool(d.get("keep_logged_in", True)),
            }
            for did, d in devices.items()
        ],
        "connected_adb": connected,
    }


def save_devices_settings(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Update AI models / Ollama URL / device entries inside local config/devices.yaml."""
    dev_path = devices_config_file(root)
    if not dev_path.exists():
        bootstrap_local_config(root)
    raw = yaml.safe_load(dev_path.read_text(encoding="utf-8")) or {}

    if isinstance(payload.get("tools"), dict):
        tools = dict(raw.get("tools") or {})
        for key in ("ollama_url", "vision_model", "explainer_model"):
            val = payload["tools"].get(key)
            if isinstance(val, str) and val.strip():
                tools[key] = _normalize_ollama_url(val) if key == "ollama_url" else val.strip()
        fb_val = payload["tools"].get("fallback_explainer_model") or payload["tools"].get("fast_explainer_model")
        if isinstance(fb_val, str) and fb_val.strip():
            tools["fallback_explainer_model"] = fb_val.strip()
            tools.pop("fast_explainer_model", None)
        if "artemis_dir" in payload["tools"] and isinstance(payload["tools"].get("artemis_dir"), str):
            art_val = payload["tools"]["artemis_dir"].strip()
            if art_val and _is_unc_path(art_val):
                raise ValueError("UNC network paths are not allowed for artemis_dir.")
            tools["artemis_dir"] = art_val
        raw["tools"] = tools

    if isinstance(payload.get("devices"), list):
        existing_devs = dict(raw.get("devices") or {})
        updated_devs: dict[str, Any] = {}
        for item in payload["devices"]:
            if not isinstance(item, dict):
                continue
            did = str(item.get("id") or "").strip()
            if not did:
                continue
            base = dict(existing_devs.get(did) or {})
            base["display_name"] = str(item.get("display_name") or did).strip()
            base["serial_match"] = str(item.get("serial_match") or "").strip()
            base["role"] = str(item.get("role") or base.get("role") or "physical").strip()
            base["allow_destructive"] = bool(item.get("allow_destructive", False))
            base["keep_logged_in"] = bool(item.get("keep_logged_in", True))
            updated_devs[did] = base
        if updated_devs:
            raw["devices"] = updated_devs

    _atomic_write_text(dev_path, yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    return inspect_devices_settings(root)
