"""Flag choppier or heavier runs by comparing perf metrics with recent passing runs."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from testbench.models import FlowRunResult, PerfRegressionResult, SuiteRunSummary

_METRICS = ("jank_pct", "frame_p95_ms", "mem_pss_mb")
_PASSING = ("PASS", "FLAKY")

_Key = tuple[str, str, str]  # (project_id, flow_id, device_serial)


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_metrics(metrics: Any) -> dict[str, float]:
    if not isinstance(metrics, dict):
        return {}
    found = {name: _number(metrics.get(name)) for name in _METRICS}
    return {name: value for name, value in found.items() if value is not None}


def _is_later(started_at: Any, current: datetime) -> bool:
    """True when a stored run started after the one being evaluated (e.g. re-auditing an old run)."""
    try:
        return datetime.fromisoformat(started_at) >= current
    except (TypeError, ValueError):
        return False


def _gather_baselines(
    reports_root: Path, summary: SuiteRunSummary, wanted: set[_Key], window: int
) -> dict[_Key, list[dict[str, float]]]:
    """Newest-first metric snapshots of up to `window` passing runs for each wanted key."""
    found: dict[_Key, list[dict[str, float]]] = {key: [] for key in wanted}
    own_dir = Path(summary.report_dir).resolve() if summary.report_dir else None
    for path in sorted(reports_root.glob("**/summary.json"), reverse=True):
        if all(len(snaps) >= window for snaps in found.values()):
            break
        if own_dir and path.parent.resolve() == own_dir:
            continue
        # Raw JSON on purpose: older runs may no longer validate against the current models.
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("run_id") == summary.run_id or _is_later(data.get("started_at"), summary.started_at):
                continue
            for row in data.get("results") or []:
                key = (row.get("project_id"), row.get("flow_id"), row.get("device_serial"))
                if key not in found or len(found[key]) >= window or row.get("final_verdict") not in _PASSING:
                    continue
                if snapshot := _read_metrics(row.get("metrics")):
                    found[key].append(snapshot)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return found


def _compare(result: FlowRunResult, snapshots: list[dict[str, float]]) -> PerfRegressionResult:
    if len(snapshots) < 2:
        return PerfRegressionResult(status="NO_BASELINE", baseline_runs=len(snapshots))

    alerts: list[str] = []
    deltas: dict[str, Any] = {}
    choppier = heavier = False
    for name, current in _read_metrics(result.metrics).items():
        history = [snap[name] for snap in snapshots if name in snap]
        if len(history) < 2:
            continue
        base = float(median(history))
        delta = current - base
        pct = delta / base * 100 if base > 0 else None
        deltas[name] = {
            "current": current,
            "baseline": round(base, 2),
            "delta": round(delta, 2),
            "delta_pct": None if pct is None else round(pct, 1),
        }
        if name == "jank_pct" and delta >= 5.0 and current > 10.0:
            choppier = True
            alerts.append(f"Jank {current:.1f}% vs {base:.1f}% baseline (+{delta:.1f}%)")
        elif name == "frame_p95_ms" and pct is not None and pct >= 25 and delta >= 6:
            choppier = True
            alerts.append(f"Slow frames (p95) {current:.0f} ms vs {base:.0f} ms baseline (+{pct:.0f}%)")
        elif name == "mem_pss_mb" and pct is not None and pct >= 20 and delta >= 30.0:
            heavier = True
            alerts.append(f"Memory {current:.0f} MB vs {base:.0f} MB baseline (+{pct:.0f}%)")

    badge = ""
    if choppier and heavier:
        badge = "Got choppier & heavier"
    elif choppier:
        badge = "Got choppier"
    elif heavier:
        badge = "Got heavier"
    return PerfRegressionResult(
        status="REGRESSION" if badge else "OK",
        badge_text=badge,
        baseline_runs=len(snapshots),
        alerts=alerts,
        deltas=deltas,
    )


def evaluate_perf_regressions(reports_root: Path, summary: SuiteRunSummary, window: int = 5) -> None:
    """Set `perf_regression` on every result in `summary` that captured perf metrics."""
    measured = [r for r in summary.results if _read_metrics(r.metrics)]
    if not measured:
        return
    wanted = {(r.project_id, r.flow_id, r.device_serial) for r in measured}
    baselines = _gather_baselines(reports_root, summary, wanted, window)
    for res in measured:
        res.perf_regression = _compare(res, baselines[(res.project_id, res.flow_id, res.device_serial)])
