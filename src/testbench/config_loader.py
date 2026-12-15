"""Load BenchConfig, project registry, device policies, and atomic flow specs."""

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


def expand_vars(value: str) -> str:
    """Expand ${ENV} / %ENV% placeholders on Windows and POSIX."""
    out = os.path.expandvars(value)
    # Also support ${VAR} explicitly on Windows where os.path.expandvars checks %VAR%
    for key, val in os.environ.items():
        token = f"${{{key}}}"
        if token in out:
            out = out.replace(token, val)
    return out


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(root: Path | None = None) -> BenchConfig:
    base = root or repo_root()
    devices_path = base / "config" / "devices.yaml"
    if not devices_path.exists():
        raise FileNotFoundError(
            f"Missing local device config: {devices_path}\n"
            f"Copy {base / 'config' / 'devices.example.yaml'} to {devices_path} and fill in your local paths/serials."
        )
    devices_raw: dict[str, Any] = yaml.safe_load(devices_path.read_text(encoding="utf-8"))
    projects_raw: dict[str, Any] = yaml.safe_load((base / "config" / "projects.yaml").read_text(encoding="utf-8"))
    ws_root_str = expand_vars(devices_raw["workspace_root"])

    devices: dict[str, DevicePolicy] = {}
    for did, data in devices_raw.get("devices", {}).items():
        d = dict(data)
        d["id"] = did
        if d.get("auto_unlock_script"):
            d["auto_unlock_script"] = expand_vars(d["auto_unlock_script"])
        devices[did] = DevicePolicy(**d)

    projects: dict[str, ProjectConfig] = {}
    for pid, data in projects_raw.get("projects", {}).items():
        p = dict(data)
        p["id"] = pid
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


def load_flows(
    cfg: BenchConfig,
    project_ids: list[str] | None = None,
    tier: str | None = None,
    journey: str | None = None,
) -> list[FlowSpec]:
    """Load atomic FlowSpec YAML files for the requested projects/tier/journey."""
    tier_order = {"smoke": 0, "nightly": 1, "full_release": 2}
    max_tier = tier_order.get(tier, 2) if tier else 2

    selected_projects = project_ids or list(cfg.projects.keys())
    specs: list[FlowSpec] = []

    for pid in selected_projects:
        proj = cfg.projects.get(pid)
        if not proj:
            continue
        fdir = cfg.root_dir / proj.flows_dir
        if not fdir.exists():
            continue
        for yml in sorted(fdir.glob("*.yaml")):
            raw = yaml.safe_load(yml.read_text(encoding="utf-8"))
            if not raw:
                continue
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                item.setdefault("project_id", pid)
                if not item.get("component_tags"):
                    item["component_tags"] = list(proj.component_tags)
                spec = FlowSpec(**item)
                if tier_order.get(spec.tier, 0) > max_tier:
                    continue
                if journey and spec.journey != journey:
                    continue
                specs.append(spec)
    return specs
