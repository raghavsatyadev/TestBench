"""Layman-language root-cause explainer for failed or false-green flows."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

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


TriageTag = Literal["APP_BUG", "OUTDATED_TEST", "DEVICE_HICCUP"]
TRIAGE_LABELS: dict[str, str] = {
    "APP_BUG": "App Bug",
    "OUTDATED_TEST": "Outdated Test",
    "DEVICE_HICCUP": "Device Hiccup",
}
_FAILED_VERDICTS = (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR)
_LOCKED_RE = r"\blocked\b"

# Matched against the error text; (category, regex). Order of the groups matters, see _classify.
_CRASH_PATTERNS = (
    ("fatal_crash", r"crash_detected|fatal crash|fatal exception|androidruntime"),
    ("anr", r"\banr\b"),
)
_APP_PATTERNS = (
    ("forbidden_ui", r"forbidden ui text"),
    ("http_5xx", r"\bhttp[ /]?5(\d\d|xx)?\b"),
    ("horizontal_overflow", r"horizontal overflow"),
    ("false_green", r"false_green"),
    ("visual_regression", r"visual (baseline )?regression"),
    ("blank_screen", r"\b(blank|black|white)( or (black|white))? screen"),
)
_SELECTOR_PATTERNS = (
    ("missing_selector", r"not found in (the )?(ui tree|page)|none of .+ found|could not find|expected (text|one of)"),
    ("missing_selector", r"could not scroll to"),
    ("selector_timeout", r"(?s)timeout.{0,400}waiting for (locator|selector|get_by)"),
    ("selector_timeout", r"(locator|selector).{0,80}(timeout|timed out)|(timeout|timed out).{0,80}(locator|selector)"),
)
_DEVICE_PATTERNS = (
    ("locked_screen", _LOCKED_RE),
    ("not_installed", r"not installed"),
    ("device_offline", r"\boffline\b|\bdisconnected\b"),
    ("uiautomation", r"uiautomationservice"),
    ("recorder", r"scrcpy"),
    ("no_device", r"no (compatible )?android device"),
    ("server_not_ready", r"paired desktop server not ready"),
    ("infra_timeout", r"(timed out|timeout).{0,100}(\badb\b|server|device|fixture|gradle lock|https?://)"),
    ("infra_timeout", r"(\badb\b|server|device|fixture|gradle lock).{0,100}(timed out|timeout)"),
)
_STALE_TEST_PATTERNS = (
    ("unknown_step", r"unknown \w+ step action"),
    ("missing_sign_in", r"no saved sign-in"),
)


def _match(patterns: tuple[tuple[str, str], ...], text: str) -> str:
    return next((name for name, rx in patterns if re.search(rx, text)), "")


def _classify(result: FlowRunResult, excerpt: str = "") -> tuple[TriageTag, str]:
    """Return (triage tag, failure category) without needing the FlowSpec."""
    err = (result.error_message or "").lower()
    log = excerpt.lower()
    crash = _match(_CRASH_PATTERNS, err)
    # The log collector already scopes crash_detected to the app; raw log "fatal exception" lines may not be ours.
    if not crash and result.crash_detected:
        crash = "fatal_crash"
    if not crash and re.search(r"\banr in\b", log):
        crash = "anr"
    if crash:
        return "APP_BUG", crash
    if result.final_verdict == Verdict.FALSE_GREEN:
        return "APP_BUG", "false_green"
    if name := _match(_APP_PATTERNS, err):
        return "APP_BUG", name
    # A broken UI dump looks like a missing selector, so this is checked first.
    if re.search(r"uiautomationservice.{0,200}already registered", f"{err}\n{log}"):
        return "DEVICE_HICCUP", "uiautomation"
    if name := _match(_SELECTOR_PATTERNS, err):
        return "OUTDATED_TEST", name
    # Component logs are noisy, so they only count when there is no error message at all.
    if name := _match(_DEVICE_PATTERNS, err or log):
        return "DEVICE_HICCUP", name
    if name := _match(_STALE_TEST_PATTERNS, err):
        return "OUTDATED_TEST", name
    return "APP_BUG", _match(_APP_PATTERNS, log) or "assertion"


def classify_triage_tag(flow: FlowSpec, result: FlowRunResult, excerpt: str = "") -> TriageTag:
    """Label a failure as an app bug, an outdated test, or a device/infra hiccup."""
    return _classify(result, excerpt)[0]


def triage_tag_for_result(result: FlowRunResult, excerpt: str = "") -> TriageTag:
    """classify_triage_tag for callers that only hold the run result."""
    return _classify(result, excerpt)[0]


def _crash_signature(result: FlowRunResult, excerpt: str) -> str:
    """Exception class of the app crash, preferring the lines that follow FATAL EXCEPTION / Caused by."""
    name = r"\b[\w.]*\w(?:Exception|Error)\b"
    text = f"{excerpt}\n{result.error_message}"
    for marker in (r"Caused by:", r"FATAL EXCEPTION[^\n]*\n(?:[^\n]*Process:[^\n]*\n)?"):
        if found := re.search(f"{marker}[^\n]*?({name})", text):
            return found.group(1).lower()
    found = re.search(name, text)
    return found.group(0).lower() if found else ""


def _primary_error_line(result: FlowRunResult, excerpt: str = "") -> str:
    diag = result.diagnosis
    for text in (result.error_message, diag.what_happened if diag else "", excerpt):
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if lines:
            waiting = next((ln for ln in lines[1:] if "waiting for" in ln.lower()), "")
            return f"{lines[0]} {waiting}".strip()
    return ""


def _normalize_error(line: str, result: FlowRunResult) -> str:
    for token in (result.device_serial, result.device_name):
        if token:
            line = line.replace(token, " ")
    line = re.sub(r"\bstep\s*#?\d+\s*:?", " ", line.lower())
    line = re.sub(r"0x[0-9a-f]+|\b(?=[0-9a-f]*\d)[0-9a-f]{6,}\b", " ", line)
    line = re.sub(r"\d+", "", line)
    return " ".join(line.split())[:200]


def compute_cluster_key(flow: FlowSpec, result: FlowRunResult, triage_tag: str) -> str:
    """Short key that is identical for the same failure across runs, devices and processes."""
    return _cluster_key(result, triage_tag, _read_key_log_excerpt(result.component_log_file))


def _cluster_key(result: FlowRunResult, triage_tag: str, excerpt: str) -> str:
    category = _classify(result, excerpt)[1]
    if category in ("fatal_crash", "anr"):
        # The same crash surfaces through different step errors, so key on the exception class.
        norm = _crash_signature(result, excerpt) or result.flow_id
    elif category == "false_green":
        norm = result.flow_id  # the video auditor's wording changes from run to run
    else:
        norm = _normalize_error(_primary_error_line(result, excerpt), result)
    digest = hashlib.sha1(f"{result.project_id}|{triage_tag}|{norm}".encode("utf-8")).hexdigest()[:8]
    return f"{triage_tag}:{category}:{digest}"


def cluster_failures(results: list[FlowRunResult]) -> list[dict[str, Any]]:
    """Group identical failed/false-green/error results, biggest cluster first."""
    clusters: dict[tuple[str, str], dict[str, Any]] = {}
    for res in results:
        if res.final_verdict not in _FAILED_VERDICTS:
            continue
        diag = res.diagnosis
        tag = diag.triage_tag if diag and diag.triage_tag in TRIAGE_LABELS else ""
        key = diag.cluster_key if diag and tag else ""
        excerpt = ""
        if not key:
            excerpt = _read_key_log_excerpt(res.component_log_file)
            tag = tag or _classify(res, excerpt)[0]
            key = _cluster_key(res, tag, excerpt)
        why = (diag.why_in_layman_terms if diag else "") or _primary_error_line(res, excerpt)
        cluster = clusters.setdefault(
            (key, tag),
            {
                "cluster_key": key,
                "triage_tag": tag,
                "triage_label": TRIAGE_LABELS[tag],
                "count": 0,
                "title": (_primary_error_line(res, excerpt) or f"{res.flow_name} {res.final_verdict.value}")[:140],
                "sample_why": why[:280],
                "items": [],
            },
        )
        cluster["count"] += 1
        cluster["items"].append(
            {
                "project_name": res.project_name,
                "flow_name": res.flow_name,
                "device_name": res.device_name,
                "flow_id": res.flow_id,
                "device_serial": res.device_serial,
            }
        )
    return sorted(clusters.values(), key=lambda c: (-c["count"], c["cluster_key"]))


def _heuristic_diagnosis(
    flow: FlowSpec, result: FlowRunResult, excerpt: str, is_private: bool = False
) -> LaymanDiagnosis:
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
    elif re.search(_LOCKED_RE, low):
        why = "The phone screen was locked, preventing automated taps and screen recording."
        fix = "Unlock the device (or verify the auto-unlock script for Mi 11X Pro) and re-run."
    elif re.search(r"fatal exception|androidruntime", err.lower()) or result.crash_detected:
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
        why = (
            "One of the verification checks did not pass during this user journey."
            if (is_private or not err)
            else err[:280]
        )
        fix = "Review the attached video, final screenshot, and component logs below."

    comp = ", ".join(flow.component_tags[:3]) if flow.component_tags else flow.project_id
    tag = classify_triage_tag(flow, result, excerpt)
    what_happened = (
        f"Journey ended with status {result.final_verdict.value} (error details withheld for privacy)."
        if is_private
        else (err[:260] if err else f"Journey ended with status {result.final_verdict.value}.")
    )
    return LaymanDiagnosis(
        triage_tag=tag,
        cluster_key=_cluster_key(result, tag, excerpt),
        what_user_tried=f"Run '{flow.name}' ({flow.journey} journey) on {result.device_name}.",
        what_happened=what_happened,
        why_in_layman_terms=why,
        suspected_component=comp,
        suggested_fix=fix,
        key_log_excerpt="" if is_private else excerpt,
        model_used="rule-based-explainer",
    )


class LaymanExplainer:
    """Translates technical failures + video audit + component logs into plain English."""

    def __init__(self, cfg: BenchConfig, use_llm: bool = True) -> None:
        self.cfg = cfg
        self.use_llm = use_llm

    def explain(self, flow: FlowSpec, result: FlowRunResult, redact_logs: bool = False) -> LaymanDiagnosis | None:
        if result.final_verdict not in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            return None
        is_private = bool(
            redact_logs
            or flow.privacy_blur
            or flow.privacy_blur_video
            or result.privacy_blurred
            or result.video_privacy_blurred
        )
        excerpt = "" if is_private else _read_key_log_excerpt(result.component_log_file)
        if self.use_llm:
            llm_diag = self._call_ollama(flow, result, excerpt, is_private=is_private)
            if llm_diag:
                llm_diag.key_log_excerpt = "" if is_private else excerpt
                return llm_diag
        diag = _heuristic_diagnosis(flow, result, excerpt, is_private=is_private)
        if is_private:
            diag.key_log_excerpt = ""
        return diag

    def _call_ollama(
        self, flow: FlowSpec, result: FlowRunResult, excerpt: str, is_private: bool = False
    ) -> LaymanDiagnosis | None:
        url = f"{self.cfg.tools.ollama_url.rstrip('/')}/api/chat"
        err_text = "[withheld for privacy]" if is_private else result.error_message[:600]
        log_text = "" if is_private else excerpt[:1400]
        video_check = (
            result.video_audit.verdict.value
            if is_private
            else f"{result.video_audit.verdict.value} — {result.video_audit.summary}"
        )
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
            f"Error: {err_text}\n"
            f"Video Check: {video_check}\n"
            f"Component Tags: {', '.join(flow.component_tags)}\n"
            f"Log Snippet:\n{log_text}\n\n"
            "Return ONLY compact JSON:\n"
            '{"what_user_tried":"<=18 words","what_happened":"<=20 words","why_in_layman_terms":"<=25 words",'
            '"suspected_component":"short component/file name","suggested_fix":"<=22 words",'
            '"triage_tag":"APP_BUG|OUTDATED_TEST|DEVICE_HICCUP"}\n'
            "triage_tag: APP_BUG = the app is broken; OUTDATED_TEST = the test's text/selector/sign-in is stale; "
            "DEVICE_HICCUP = device, adb or test server problem."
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
                heuristic_tag = classify_triage_tag(flow, result, excerpt)
                tag = str(parsed.get("triage_tag", "")).strip().upper()
                if tag not in TRIAGE_LABELS:
                    tag = heuristic_tag
                return LaymanDiagnosis(
                    triage_tag=tag,
                    cluster_key=_cluster_key(result, heuristic_tag, excerpt),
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
