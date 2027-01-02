"""Independent blind video proof-of-success auditor using ffmpeg keyframes + Ollama vision LLM."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import httpx
from testbench.audit.keyframes import build_audit_sheet, extract_keyframes
from testbench.capture.artifact_validator import frame_health_check
from testbench.models import (
    BenchConfig,
    FlowRunResult,
    FlowSpec,
    Verdict,
    VideoAuditResult,
    VideoFinding,
    VideoVerdict,
)


def _detect_blank_frames(frames: list[tuple[float, Path]]) -> list[VideoFinding]:
    """Fast deterministic visual check: flag blank, frozen, or grey-padded recording frames."""
    findings: list[VideoFinding] = []
    for ts, fpath in frames:
        ok, reason = frame_health_check(fpath)
        if not ok:
            findings.append(
                VideoFinding(
                    timestamp_sec=ts,
                    observation=f"Recording frame defect: {reason}",
                    severity="error",
                )
            )
    return findings


def _parse_json_block(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if "```" in text:
        for chunk in text.split("```"):
            c = chunk.strip()
            if c.startswith("json"):
                c = c[4:].strip()
            if c.startswith("{") and c.endswith("}"):
                try:
                    return json.loads(c)
                except Exception:
                    pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            pass
    return None


_SHEET_NOTE = (
    "Tiles labelled 't =' are video frames; tiles labelled 'step NN' or 'final screen' are exact screenshots "
    "captured during the journey. An expectation is met if any tile shows it.\n"
)
_REDACTED_NOTE = "A blurred central band is intentional privacy redaction, not a rendering defect.\n"


class IndependentVideoAuditor:
    """Blindly inspects recorded video keyframes against expected visual outcomes."""

    def __init__(self, cfg: BenchConfig, use_vlm: bool = True, escalate_cloud: bool = False) -> None:
        self.cfg = cfg
        self.use_vlm = use_vlm
        self.escalate_cloud = escalate_cloud

    def audit_result(self, flow: FlowSpec, result: FlowRunResult, artifacts_dir: Path) -> VideoAuditResult:
        """Audit video/screenshots WITHOUT looking at runner_verdict; detect FALSE_GREEN."""
        if result.runner_verdict == Verdict.SKIPPED:
            return VideoAuditResult(verdict=VideoVerdict.SKIPPED, summary="Skipped flow — no video to audit.")
        if not result.video_file and not result.screenshots:
            return VideoAuditResult(verdict=VideoVerdict.SKIPPED, summary="No visual artifacts captured for this flow.")

        # Redacted pixels can't prove anything: keep the verdict made on the originals
        if result.video_privacy_blurred or (result.privacy_blurred and not result.video_file):
            if result.video_audit.verdict != VideoVerdict.SKIPPED:
                return result.video_audit
            return VideoAuditResult(verdict=VideoVerdict.SKIPPED, summary="Only privacy-redacted artifacts remain.")

        audit_dir = artifacts_dir / "video_audit"
        shots = [] if result.privacy_blurred else result.screenshots
        frames = extract_keyframes(
            Path(result.video_file) if result.video_file else None,
            audit_dir,
            ffmpeg_bin=self.cfg.tools.ffmpeg,
        )
        if not frames:  # No usable video: fall back to the screenshots themselves
            frames = [(float(i), Path(s)) for i, s in enumerate(shots[:6], start=1) if Path(s).exists()]
        if not frames:
            return VideoAuditResult(verdict=VideoVerdict.SKIPPED, summary="Could not extract keyframes from video.")
        sheet = build_audit_sheet([p for _, p in frames], shots, audit_dir / "contact_sheet.jpg")

        blank_findings = _detect_blank_frames(frames)
        kf_paths = [str(p) for _, p in frames]
        sheet_str = str(sheet) if sheet else None

        # Only call VLM if enabled and Ollama is reachable
        vlm_audit = self._call_vision_llm(flow, frames, sheet, result.privacy_blurred) if self.use_vlm else None
        if vlm_audit is not None:
            vlm_audit.keyframes = kf_paths
            vlm_audit.contact_sheet = sheet_str
            vlm_audit.findings.extend(blank_findings)
            if blank_findings and vlm_audit.verdict == VideoVerdict.VERIFIED:
                vlm_audit.verdict = VideoVerdict.DISPUTED
            # Cloud escalation is opt-in (--escalate-cloud); allowed for privacy_blur flows only when user opted in
            if self.escalate_cloud and vlm_audit.verdict in (VideoVerdict.DISPUTED, VideoVerdict.FAILED):
                cloud = self._call_cloud_gemini_vision(flow, frames, sheet)
                if cloud is not None:
                    cloud.keyframes = kf_paths
                    cloud.contact_sheet = sheet_str
                    cloud.findings.extend(blank_findings)
                    if blank_findings and cloud.verdict == VideoVerdict.VERIFIED:
                        cloud.verdict = VideoVerdict.DISPUTED
                    cloud.escalated_cloud = True
                    return cloud
            return vlm_audit

        # When VLM audit is enabled, an offline/unreachable model must FAIL the test with a clear reason
        if self.use_vlm:
            return VideoAuditResult(
                verdict=VideoVerdict.FAILED,
                model_used=f"offline:{self.cfg.tools.vision_model}",
                confidence=0.0,
                summary=(
                    f"Video audit failed: local model '{self.cfg.tools.vision_model}' is offline or "
                    f"unreachable at {self.cfg.tools.ollama_url}."
                ),
                missed_expectations=list(flow.visual_expectations),
                findings=blank_findings,
                keyframes=kf_paths,
                contact_sheet=sheet_str,
            )

        # Deterministic visual fallback when --no-audit-video (--no-vlm) is explicitly passed
        if len(blank_findings) >= len(frames):
            return VideoAuditResult(
                verdict=VideoVerdict.FAILED,
                model_used="deterministic-frame-check",
                confidence=0.85,
                summary="Every extracted video frame was blank/solid color (app likely crashed or failed to render).",
                missed_expectations=list(flow.visual_expectations),
                findings=blank_findings,
                keyframes=kf_paths,
                contact_sheet=sheet_str,
            )
        if blank_findings:
            return VideoAuditResult(
                verdict=VideoVerdict.DISPUTED,
                model_used="deterministic-frame-check",
                confidence=0.65,
                summary=f"Captured {len(frames)} frames; {len(blank_findings)} frame(s) appeared blank.",
                findings=blank_findings,
                keyframes=kf_paths,
                contact_sheet=sheet_str,
            )
        return VideoAuditResult(
            verdict=VideoVerdict.SKIPPED,
            model_used="deterministic-frame-check",
            confidence=0.0,
            summary=f"Not verified (VLM skipped); extracted {len(frames)} non-blank frames.",
            matched_expectations=[],
            keyframes=kf_paths,
            contact_sheet=sheet_str,
        )

    def _call_vision_llm(
        self,
        flow: FlowSpec,
        frames: list[tuple[float, Path]],
        sheet: Path | None,
        redacted: bool = False,
    ) -> VideoAuditResult | None:
        """Query local Ollama vision model (`qwen3-vl-artemis:8b`) blindly without runner status."""
        model = self.cfg.tools.vision_model
        url = f"{self.cfg.tools.ollama_url.rstrip('/')}/api/chat"

        # Send the labeled contact sheet + final frame (keeps VRAM & latency fast and sharp)
        img_paths: list[Path] = []
        if sheet and sheet.exists():
            img_paths.append(sheet)
        if frames:
            img_paths.append(frames[-1][1])

        images_b64 = [base64.b64encode(p.read_bytes()).decode("ascii") for p in img_paths]
        expectations = "\n".join(f"- {e}" for e in (flow.visual_expectations or ["App UI loads cleanly and shows main content"]))
        forbidden = "\n".join(f"- {f}" for f in flow.forbidden_visuals)

        prompt = (
            "You are an independent QA video reviewer. You do not know if the script passed or failed. "
            "Judge ONLY from the chronological frames (contact sheet + final screen). "
            f"{_SHEET_NOTE}{_REDACTED_NOTE if redacted else ''}"
            "Be brief and plain — 1 short sentence (max 22 words), no jargon or filler.\n\n"
            f"Journey: {flow.name} ({flow.journey})\n"
            f"Must show:\n{expectations}\n\n"
            f"Must NOT show:\n{forbidden}\n\n"
            "Return ONLY compact JSON:\n"
            '{"verdict":"VERIFIED|DISPUTED|FAILED","confidence":0.0-1.0,"summary":"<=22 words plain English",'
            '"matched_expectations":[...],"missed_expectations":[...],'
            '"findings":[{"timestamp_sec":0.0,"observation":"<=18 words","severity":"info|warning|error"}]}'
        )
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [{"role": "user", "content": prompt, "images": images_b64}],
        }
        try:
            with httpx.Client(timeout=120.0) as client:
                resp = client.post(url, json=payload)
            if resp.status_code != 200:
                return None
            content = resp.json().get("message", {}).get("content", "")
            parsed = _parse_json_block(content)
            if not parsed:
                return None
            raw_v = str(parsed.get("verdict", "DISPUTED")).upper()
            verdict = (
                VideoVerdict(raw_v)
                if raw_v in ("VERIFIED", "DISPUTED", "FAILED")
                else VideoVerdict.DISPUTED
            )
            missed = [str(x) for x in parsed.get("missed_expectations", []) if str(x).strip()]
            if verdict == VideoVerdict.VERIFIED and missed:
                verdict = VideoVerdict.DISPUTED
            findings = [
                VideoFinding(
                    timestamp_sec=f.get("timestamp_sec"),
                    observation=str(f.get("observation", "")),
                    severity=f.get("severity", "info") if f.get("severity") in ("info", "warning", "error") else "info",
                )
                for f in parsed.get("findings", [])
                if isinstance(f, dict) and f.get("observation")
            ]
            return VideoAuditResult(
                verdict=verdict,
                model_used=model,
                confidence=float(parsed.get("confidence", 0.75)),
                summary=str(parsed.get("summary", "")),
                matched_expectations=[str(x) for x in parsed.get("matched_expectations", []) if str(x).strip()],
                missed_expectations=missed,
                findings=findings,
            )
        except Exception:
            return None

    def _call_cloud_gemini_vision(
        self,
        flow: FlowSpec,
        frames: list[tuple[float, Path]],
        sheet: Path | None,
    ) -> VideoAuditResult | None:
        """Optional second-opinion cloud vision escalation when local VLM flags DISPUTED/FAILED (uses GEMINI_API_KEY env)."""
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            return None
        model = os.environ.get("TESTBENCH_CLOUD_VISION_MODEL", "gemini-2.5-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        parts: list[dict[str, Any]] = []
        expectations = "\n".join(f"- {e}" for e in (flow.visual_expectations or ["App UI loads cleanly"]))
        forbidden = "\n".join(f"- {f}" for f in flow.forbidden_visuals)
        forbidden_block = f"Must NOT show:\n{forbidden}\n" if forbidden else ""
        parts.append(
            {
                "text": (
                    f"Independent QA second-opinion audit for '{flow.name}' ({flow.journey}). "
                    f"Be brief and plain (max 22 words, no jargon).\n{_SHEET_NOTE}"
                    f"Expected visual proof:\n{expectations}\n"
                    f"{forbidden_block}"
                    'Return JSON: {"verdict":"VERIFIED|DISPUTED|FAILED","confidence":0.0-1.0,"summary":"<=22 words plain English",'
                    '"matched_expectations":[],"missed_expectations":[],'
                    '"findings":[{"timestamp_sec":0.0,"observation":"<=18 words","severity":"info|warning|error"}]}'
                )
            }
        )
        mime_map = {".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        for p in ([sheet] if sheet and sheet.exists() else []) + ([frames[-1][1]] if frames else []):
            mime = mime_map.get(p.suffix.lower(), "image/jpeg")
            parts.append(
                {"inline_data": {"mime_type": mime, "data": base64.b64encode(p.read_bytes()).decode("ascii")}}
            )

        try:
            with httpx.Client(timeout=60.0) as client:
                resp = client.post(
                    url,
                    headers={"x-goog-api-key": api_key},
                    json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json"}},
                )
            if resp.status_code != 200:
                return None
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = _parse_json_block(text)
            if not parsed:
                return None
            raw_v = str(parsed.get("verdict", "DISPUTED")).upper()
            verdict = (
                VideoVerdict(raw_v)
                if raw_v in ("VERIFIED", "DISPUTED", "FAILED")
                else VideoVerdict.DISPUTED
            )
            missed = [str(x) for x in parsed.get("missed_expectations", []) if str(x).strip()]
            if verdict == VideoVerdict.VERIFIED and missed:
                verdict = VideoVerdict.DISPUTED
            findings = [
                VideoFinding(
                    timestamp_sec=f.get("timestamp_sec"),
                    observation=str(f.get("observation", "")),
                    severity=f.get("severity", "info") if f.get("severity") in ("info", "warning", "error") else "info",
                )
                for f in parsed.get("findings", [])
                if isinstance(f, dict) and f.get("observation")
            ]
            return VideoAuditResult(
                verdict=verdict,
                model_used=f"cloud:{model}",
                confidence=float(parsed.get("confidence", 0.85)),
                summary=str(parsed.get("summary", "")),
                matched_expectations=[str(x) for x in parsed.get("matched_expectations", []) if str(x).strip()],
                missed_expectations=missed,
                findings=findings,
                escalated_cloud=True,
            )
        except Exception:
            return None


def apply_independent_verdict(result: FlowRunResult, audit: VideoAuditResult) -> FlowRunResult:
    """Combine runner verdict with independent video proof to flag FALSE_GREEN catches or offline-model FAILs."""
    result.video_audit = audit
    if audit.verdict == VideoVerdict.FAILED and audit.model_used.startswith("offline:"):
        if result.final_verdict in (Verdict.PASS, Verdict.FLAKY):
            result.final_verdict = Verdict.FAIL
            result.error_message = (
                (result.error_message + "\n" if result.error_message else "")
                + f"[VIDEO AUDIT FAILED] {audit.summary}"
            )
        return result
    has_blocking_dispute = audit.verdict == VideoVerdict.DISPUTED and (
        bool(audit.missed_expectations) or any(f.severity == "error" for f in audit.findings)
    )
    if result.runner_verdict == Verdict.PASS and (audit.verdict == VideoVerdict.FAILED or has_blocking_dispute):
        result.final_verdict = Verdict.FALSE_GREEN
        result.error_message = (
            (result.error_message + "\n" if result.error_message else "")
            + f"[FALSE GREEN CAUGHT BY VIDEO AUDIT] {audit.summary}"
        )
    return result
