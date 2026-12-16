"""Load BenchConfig, project registry, project path overrides, device policies, and in-repo flow specs."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from testbench.models import (
    BenchConfig,
    DevicePolicy,
    FlowSpec,
    ProjectConfig,
    ToolPaths,
)
from testbench.settings_store import (
    bootstrap_local_config,
    read_project_paths_override,
    resolve_project_dir,
)


def expand_vars(value: str) -> str:
    """Expand ${ENV} / %ENV% placeholders on Windows and POSIX."""
    out = os.path.expandvars(value)
    for key, val in os.environ.items():
        token = f"${{{key}}}"
        if token in out:
            out = out.replace(token, val)
    return out


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(root: Path | None = None, auto_bootstrap: bool = True) -> BenchConfig:
    base = root or repo_root()
    devices_path = base / "config" / "devices.yaml"
    if not devices_path.exists():
        if auto_bootstrap:
            bootstrap_local_config(base)
        else:
            raise FileNotFoundError(
                f"Missing local device config: {devices_path}\n"
                "Run `uv run tb setup` to auto-create local settings and open the Dashboard."
            )

    devices_raw: dict[str, Any] = yaml.safe_load(devices_path.read_text(encoding="utf-8")) or {}
    projects_raw: dict[str, Any] = yaml.safe_load((base / "config" / "projects.yaml").read_text(encoding="utf-8")) or {}
    paths_override = read_project_paths_override(base)

    ws_raw = paths_override.get("workspace_root") or devices_raw.get("workspace_root") or str(base.parent.resolve())
    ws_root_str = expand_vars(str(ws_raw))
    path_overrides: dict[str, str] = {
        str(k): str(v) for k, v in (paths_override.get("project_paths") or {}).items() if v
    }

    devices: dict[str, DevicePolicy] = {}
    for did, data in devices_raw.get("devices", {}).items():
        d = dict(data)
        d["id"] = did
        if d.get("auto_unlock_script"):
            d["auto_unlock_script"] = expand_vars(d["auto_unlock_script"])
        devices[did] = DevicePolicy(**d)

    merged_projects_raw: dict[str, Any] = dict(projects_raw.get("projects", {}))
    for cpid, cdata in (paths_override.get("custom_projects") or {}).items():
        if isinstance(cdata, dict) and cpid not in merged_projects_raw:
            merged_projects_raw[cpid] = dict(cdata)

    projects: dict[str, ProjectConfig] = {}
    for pid, data in merged_projects_raw.items():
        p = dict(data)
        p["id"] = pid
        if pid in path_overrides:
            p["path"] = path_overrides[pid]
        p.setdefault("flows_dir", ".testbench")
        if p.get("desktop") and p["desktop"].get("exe_path"):
            raw_exe = str(p["desktop"]["exe_path"]).replace("${WORKSPACE_ROOT}", ws_root_str)
            p["desktop"]["exe_path"] = expand_vars(raw_exe)
        projects[pid] = ProjectConfig(**p)

    tools_data = {k: expand_vars(str(v)) for k, v in devices_raw.get("tools", {}).items()}
    return BenchConfig(
        root_dir=base,
        workspace_root=Path(ws_root_str),
        important_projects_file=Path(expand_vars(devices_raw["important_projects_file"])),
        miui_install_script=Path(expand_vars(devices_raw["miui_install_script"])),
        miui_unlock_script=Path(expand_vars(devices_raw["miui_unlock_script"])),
        tools=ToolPaths(**tools_data),
        devices=devices,
        ignored_serial_patterns=devices_raw.get("ignored_serial_patterns", []),
        projects=projects,
    )


def _discover_project_flow_files(cfg: BenchConfig, proj: ProjectConfig) -> list[Path]:
    """Prefer `<ProjectDir>/.testbench/*.yaml` inside the app's own repo; fall back to `TestBench/flows/<id>/*.yaml`."""
    proj_dir = resolve_project_dir(cfg.workspace_root, proj.path)
    rel_flows = proj.flows_dir or ".testbench"
    in_repo_dir = proj_dir / rel_flows
    if in_repo_dir.exists():
        found = sorted(in_repo_dir.glob("*.yaml"))
        if found:
            return found

    # Secondary check: explicit `.testbench/` if flows_dir was customized to a legacy path
    dot_tb = proj_dir / ".testbench"
    if dot_tb != in_repo_dir and dot_tb.exists():
        found = sorted(dot_tb.glob("*.yaml"))
        if found:
            return found

    # Legacy fallback inside TestBench repo
    fallback_dir = cfg.root_dir / "flows" / proj.id
    if fallback_dir.exists():
        return sorted(fallback_dir.glob("*.yaml"))
    return []


def load_flows(
    cfg: BenchConfig,
    project_ids: list[str] | None = None,
    tier: str | None = None,
    journey: str | None = None,
) -> list[FlowSpec]:
    """Load atomic FlowSpec YAML files from each project's own `.testbench/` directory."""
    tier_order = {"smoke": 0, "nightly": 1, "full_release": 2}
    max_tier = tier_order.get(tier, 2) if tier else 2

    selected_projects = project_ids or list(cfg.projects.keys())
    specs: list[FlowSpec] = []

    for pid in selected_projects:
        proj = cfg.projects.get(pid)
        if not proj:
            continue
        for yml in _discover_project_flow_files(cfg, proj):
            raw = yaml.safe_load(yml.read_text(encoding="utf-8"))
            if not raw:
                continue
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                if not isinstance(item, dict):
                    continue
                item.setdefault("project_id", pid)
                item["source_file"] = str(yml)
                if not item.get("component_tags"):
                    item["component_tags"] = list(proj.component_tags)
                spec = FlowSpec(**item)
                if tier_order.get(spec.tier, 0) > max_tier:
                    continue
                if journey and spec.journey != journey:
                    continue
                specs.append(spec)
    return specs
