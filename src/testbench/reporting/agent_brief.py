"""Build the "Copy for Agent" markdown fix brief for one flow run."""

from __future__ import annotations

from pathlib import Path

from testbench.audit.layman_explainer import TRIAGE_LABELS, triage_tag_for_result
from testbench.models import FlowRunResult

_EXCERPT_LINES = 15
_MAX_A11Y = 5


def _abs_path(value: str, run_dir: Path | None) -> str:
    """Absolute form of an artifact path, so an agent in another directory can open it."""
    path = Path(value)
    if not path.is_absolute() and run_dir and not path.exists():
        path = run_dir / path
    return str(path.resolve())


def _triage_label(result: FlowRunResult) -> str:
    diag = result.diagnosis
    if diag and diag.triage_tag in TRIAGE_LABELS:
        return TRIAGE_LABELS[diag.triage_tag]
    return TRIAGE_LABELS[triage_tag_for_result(result, diag.key_log_excerpt if diag else "")]



def _log_excerpt(result: FlowRunResult, run_dir: Path | None) -> str:
    if result.diagnosis and result.diagnosis.key_log_excerpt.strip():
        return "\n".join(result.diagnosis.key_log_excerpt.strip().splitlines()[:_EXCERPT_LINES])
    if not result.component_log_file:
        return ""
    log = Path(_abs_path(result.component_log_file, run_dir))
    if not log.is_file():
        return ""
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-_EXCERPT_LINES:])


def _diagnosis_section(result: FlowRunResult) -> list[str]:
    diag = result.diagnosis
    if diag:
        rows = (
            ("What happened", diag.what_happened),
            ("Why", diag.why_in_layman_terms),
            ("Suspected component", diag.suspected_component),
            ("Suggested fix", diag.suggested_fix),
        )
        lines = [f"- **{label}:** {value}" for label, value in rows if value]
        if lines:
            return ["", "## Diagnosis", *lines]
    error = result.error_message.strip()
    return ["", "## Error", error[:1500]] if error else []


def build_agent_brief(result: FlowRunResult, run_dir: Path | None = None) -> str:
    """Concise, ready-to-paste markdown describing what failed and where the evidence is."""
    out = [
        f"# [TestBench Fix Brief] {result.project_name} / {result.flow_name} ({result.device_name})",
        "",
        f"- **Verdict:** {result.final_verdict.value}",
    ]
    if result.final_verdict.value in ("FAIL", "FALSE_GREEN", "ERROR"):
        out.append(f"- **Triage:** {_triage_label(result)}")
    out.append(f"- **Duration:** {result.duration_sec:.1f}s")
    out += _diagnosis_section(result)

    if result.healed_selectors:
        out += ["", "## Healed selectors"]
        for heal in result.healed_selectors:
            where = f" in `{heal.source_file}`" if heal.source_file else ""
            out.append(f"- Step {heal.step_index} `{heal.action}`: `{heal.old_target}` -> `{heal.new_target}`{where}")
            if heal.yaml_suggestion:
                out.append(f"  - YAML: `{heal.yaml_suggestion.strip()}`")

    perf = result.perf_regression
    if perf.status == "REGRESSION":
        out += ["", f"## Performance: {perf.badge_text}", *(f"- {alert}" for alert in perf.alerts)]

    issues = result.a11y_audit.issues
    if issues:
        rank = {"error": 0, "warning": 1, "info": 2}
        top = sorted(issues, key=lambda i: rank[i.severity])[:_MAX_A11Y]
        out += ["", f"## Accessibility ({len(top)} of {len(issues)})"]
        for issue in top:
            node = f" ({issue.node_summary})" if issue.node_summary else ""
            out.append(f"- [{issue.severity}] {issue.rule}: {issue.message}{node}")

    shot = result.screenshots[-1] if result.screenshots else next(
        (s.screenshot_path for s in reversed(result.step_records) if s.screenshot_path), None
    )
    artifacts = (
        ("Video", result.video_file),
        ("Component log", result.component_log_file),
        ("UI dump", result.ui_dump_file),
        ("Last screenshot", shot),
    )
    paths = [f"- **{label}:** `{_abs_path(value, run_dir)}`" for label, value in artifacts if value]
    if paths:
        out += ["", "## Artifacts", *paths]

    excerpt = _log_excerpt(result, run_dir)
    if excerpt:
        out += ["", "## Log excerpt", "```text", excerpt, "```"]
    return "\n".join(out) + "\n"
