"""Layman-language root-cause explainer for failed or false-green flows."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from testbench.models import BenchConfig, FlowRunResult, FlowSpec, LaymanDiagnosis, Verdict


def _read_key_log_excerpt(log_file: str | None, max_lines: int = 35) -> str:
    if not log_file or not Path(log_file).exists():
        return ""
    lines = Path(log_file).read_text(encoding="utf-8", errors="replace").splitlines()
    # Prioritize error/exception/fatal lines plus context
    hot: list[str] = []
    for idx, line in enumerate(lines):
        low = line.lower()
        if any(k in low for k in ("fatal", "exception", "error", "anr", "traceback", "failed", "http 5", "http 4")):
            start = max(0, idx - 1)
            end = min(len(lines), idx + 3)
            hot.extend(lines[start:end])
    picked = hot if hot else lines[-max_lines:]
    # Deduplicate preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for line in picked:
        if line not in seen:
            seen.add(line)
            uniq.append(line)
    return "\n".join(uniq[:max_lines])


def _heuristic_diagnosis(flow: FlowSpec, result: FlowRunResult, excerpt: str) -> LaymanDiagnosis:
    """Fast deterministic plain-English diagnosis when Ollama is offline or skipped."""
    err = (result.error_message or "").strip()
    low = (err + "\n" + excerpt).lower()

    if result.final_verdict == Verdict.FALSE_GREEN:
        why = (
            "The automated test steps finished without throwing a technical error, "
            "but our independent review of the recorded video showed that the screen did not display the expected result."
        )
        fix = "Watch the attached video and check the visual mismatch noted by the video auditor."
    elif "not installed" in low:
        why = "The app is not currently installed on this device, so the test could not open it."
        fix = "Build and install the app on this device before running E2E flows."
    elif "locked" in low:
        why = "The phone screen was locked, preventing automated taps and screen recording."
        fix = "Unlock the device (or verify the auto-unlock script for Mi 11X Pro) and re-run."
    elif "fatal exception" in low or "androidruntime" in low or result.crash_detected:
        why = "The app unexpectedly crashed while performing this user journey."
        fix = "Open the component log excerpt below to see the exact crashing screen or class."
    elif "timed out" in low or "timeout" in low:
        why = "The app or server took too long to respond and got stuck waiting."
        fix = "Check if the backend/desktop server is running on the same Wi-Fi network or if a loading spinner never finished."
    elif "not found in ui tree" in low or "could not find clickable" in low or "expected text" in low:
        why = "A button, label, or screen that the user expected to see never appeared."
        fix = "Check the final screenshot — the UI text may have changed, or the app navigated to a different screen (e.g. login/onboarding)."
    elif "horizontal overflow" in low:
        why = "Some webpage content spilled sideways past the phone screen edge, causing awkward horizontal scrolling."
        fix = "Inspect the widest element in the mobile viewport screenshot and constrain its width with CSS."
    else:
        why = err[:280] if err else "One of the verification checks did not pass during this user journey."
        fix = "Review the attached video, final screenshot, and component logs below."

    comp = ", ".join(flow.component_tags[:3]) if flow.component_tags else flow.project_id
    return LaymanDiagnosis(
        what_user_tried=f"Run '{flow.name}' ({flow.journey} journey) on {result.device_name}.",
        what_happened=err[:260] if err else f"Journey ended with status {result.final_verdict.value}.",
        why_in_layman_terms=why,
        suspected_component=comp,
        suggested_fix=fix,
        key_log_excerpt=excerpt,
        model_used="rule-based-explainer",
    )


class LaymanExplainer:
    """Translates technical failures + video audit + component logs into plain English."""

    def __init__(self, cfg: BenchConfig, use_llm: bool = True) -> None:
        self.cfg = cfg
        self.use_llm = use_llm

    def explain(self, flow: FlowSpec, result: FlowRunResult) -> LaymanDiagnosis | None:
        if result.final_verdict not in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            return None
        excerpt = _read_key_log_excerpt(result.component_log_file)
        if self.use_llm:
            llm_diag = self._call_ollama(flow, result, excerpt)
            if llm_diag:
                llm_diag.key_log_excerpt = excerpt
                return llm_diag
        return _heuristic_diagnosis(flow, result, excerpt)

    def _call_ollama(self, flow: FlowSpec, result: FlowRunResult, excerpt: str) -> LaymanDiagnosis | None:
        url = f"{self.cfg.tools.ollama_url.rstrip('/')}/api/chat"
        prompt = (
            "Explain this test failure in PLAIN, SHORT, DIRECT ENGLISH for the app owner.\n"
            "STRICT RULES:\n"
            "- No analogies, no filler, no AI jargon, no long paragraphs.\n"
            "- Each field must be 1 short sentence (max 22 words).\n"
            "- Say clearly what broke for a normal user, why it happened, and which component to fix.\n\n"
            f"App: {result.project_name}\n"
            f"Journey: {flow.name} ({flow.journey})\n"
            f"Device: {result.device_name}\n"
            f"Status: {result.final_verdict.value}\n"
            f"Error: {result.error_message[:600]}\n"
            f"Video Check: {result.video_audit.verdict.value} — {result.video_audit.summary}\n"
            f"Component Tags: {', '.join(flow.component_tags)}\n"
            f"Log Snippet:\n{excerpt[:1400]}\n\n"
            "Return ONLY compact JSON:\n"
            '{"what_user_tried":"<=18 words","what_happened":"<=20 words","why_in_layman_terms":"<=25 words",'
            '"suspected_component":"short component/file name","suggested_fix":"<=22 words"}'
        )

        for model in (self.cfg.tools.explainer_model, self.cfg.tools.fallback_explainer_model):
            try:
                with httpx.Client(timeout=60.0) as client:
                    resp = client.post(
                        url,
                        json={
                            "model": model,
                            "stream": False,
                            "format": "json",
                            "options": {"temperature": 0.2},
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    )
                if resp.status_code != 200:
                    continue
                content = resp.json().get("message", {}).get("content", "")
                parsed: dict[str, Any] = json.loads(content)
                return LaymanDiagnosis(
                    what_user_tried=str(parsed.get("what_user_tried", "")),
                    what_happened=str(parsed.get("what_happened", "")),
                    why_in_layman_terms=str(parsed.get("why_in_layman_terms", "")),
                    suspected_component=str(parsed.get("suspected_component", "")),
                    suggested_fix=str(parsed.get("suggested_fix", "")),
                    model_used=model,
                )
            except Exception:
                continue
        return None
