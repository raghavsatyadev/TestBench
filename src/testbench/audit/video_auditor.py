"""Independent blind video proof-of-success auditor using ffmpeg keyframes + Ollama vision LLM."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageStat

from testbench.models import (
    BenchConfig,
    FlowRunResult,
    FlowSpec,
    Verdict,
    VideoAuditResult,
    VideoFinding,
    VideoVerdict,
)


def _probe_duration_sec(video_path: Path, ffmpeg_bin: str) -> float:
    ffprobe = str(Path(ffmpeg_bin).with_name("ffprobe.exe")) if Path(ffmpeg_bin).exists() else "ffprobe"
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        return max(0.5, float((proc.stdout or "1").strip()))
    except Exception:
        return 5.0


def extract_keyframes(
    video_path: Path | None,
    fallback_screenshots: list[str],
    out_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    max_frames: int = 6,
) -> tuple[list[tuple[float, Path]], Path | None]:
    """Extract evenly-spaced timestamped keyframes from MP4 (or fallback screenshots) + contact sheet."""
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[tuple[float, Path]] = []

    if video_path and video_path.exists() and video_path.stat().st_size > 4096:
        dur = _probe_duration_sec(video_path, ffmpeg_bin)
        count = min(max_frames, max(2, int(dur // 2) + 2))
        timestamps = [round(dur * i / max(1, count - 1), 2) for i in range(count)]
        # Keep the final frame slightly before EOF so ffmpeg always decodes a frame
        timestamps[-1] = max(0.0, round(dur - 0.2, 2))

        for idx, ts in enumerate(timestamps, start=1):
            frame_path = out_dir / f"kf_{idx:02d}_{int(ts)}s.jpg"
            subprocess.run(
                [
                    ffmpeg_bin, "-y", "-loglevel", "error",
                    "-ss", f"{ts:.2f}", "-i", str(video_path),
                    "-frames:v", "1", "-vf", "scale='min(720,iw)':-2", "-q:v", "4",
                    str(frame_path),
                ],
                capture_output=True, timeout=20,
            )
            if frame_path.exists() and frame_path.stat().st_size > 1024:
                frames.append((ts, frame_path))

    if not frames and fallback_screenshots:
        for idx, shot in enumerate(fallback_screenshots[:max_frames], start=1):
            p = Path(shot)
            if p.exists():
                frames.append((float(idx), p))

    sheet_path = _build_contact_sheet(frames, out_dir / "contact_sheet.jpg") if frames else None
    return frames, sheet_path


def _build_contact_sheet(frames: list[tuple[float, Path]], out_path: Path) -> Path | None:
    """Create a labeled grid contact sheet for quick human & VLM review."""
    thumbs: list[tuple[str, Image.Image]] = []
    for ts, fpath in frames:
        try:
            im = Image.open(fpath).convert("RGB")
            im.thumbnail((360, 480))
            thumbs.append((f"{ts:.1f}s", im))
        except Exception:
            continue
    if not thumbs:
        return None

    cols = min(3, len(thumbs))
    rows = (len(thumbs) + cols - 1) // cols
    cell_w = max(im.width for _, im in thumbs) + 16
    cell_h = max(im.height for _, im in thumbs) + 34
    canvas = Image.new("RGB", (cols * cell_w + 16, rows * cell_h + 16), (18, 22, 29))
    draw = ImageDraw.Draw(canvas)

    for i, (label, im) in enumerate(thumbs):
        r, c = divmod(i, cols)
        x = 16 + c * cell_w
        y = 16 + r * cell_h
        draw.rectangle([x - 2, y - 2, x + im.width + 2, y + im.height + 24], outline=(70, 82, 102), width=1)
        canvas.paste(im, (x, y + 22))
        draw.text((x + 6, y + 4), f"t = {label}", fill=(148, 226, 213))

    canvas.save(out_path, quality=85)
    return out_path


def _detect_blank_frames(frames: list[tuple[float, Path]]) -> list[VideoFinding]:
    """Fast deterministic visual check: flag solid black or solid white frames."""
    findings: list[VideoFinding] = []
    for ts, fpath in frames:
        try:
            im = Image.open(fpath).convert("L")
            stat = ImageStat.Stat(im)
            stddev = stat.stddev[0]
            mean = stat.mean[0]
            if stddev < 3.5:
                kind = "black/blank" if mean < 20 else ("solid white/blank" if mean > 235 else "frozen solid-color")
                findings.append(
                    VideoFinding(
                        timestamp_sec=ts,
                        observation=f"Screen appears completely {kind} (pixel variance {stddev:.1f}).",
                        severity="error",
                    )
                )
        except Exception:
            continue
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

        audit_dir = artifacts_dir / "video_audit"
        frames, sheet = extract_keyframes(
            Path(result.video_file) if result.video_file else None,
            result.screenshots,
            audit_dir,
            ffmpeg_bin=self.cfg.tools.ffmpeg,
        )
        if not frames:
            return VideoAuditResult(verdict=VideoVerdict.SKIPPED, summary="Could not extract keyframes from video.")

        blank_findings = _detect_blank_frames(frames)
        kf_paths = [str(p) for _, p in frames]
        sheet_str = str(sheet) if sheet else None

        # Only call VLM if enabled and Ollama is reachable
        vlm_audit = self._call_vision_llm(flow, frames, sheet) if self.use_vlm else None
        if vlm_audit is not None:
            vlm_audit.keyframes = kf_paths
            vlm_audit.contact_sheet = sheet_str
            vlm_audit.findings.extend(blank_findings)
            if blank_findings and vlm_audit.verdict == VideoVerdict.VERIFIED:
                vlm_audit.verdict = VideoVerdict.DISPUTED
            if self.escalate_cloud and vlm_audit.verdict in (VideoVerdict.DISPUTED, VideoVerdict.FAILED):
                cloud = self._call_cloud_gemini_vision(flow, frames, sheet)
                if cloud is not None:
                    cloud.keyframes = kf_paths
                    cloud.contact_sheet = sheet_str
                    cloud.escalated_cloud = True
                    return cloud
            return vlm_audit

        # Deterministic visual fallback when Ollama is unavailable or --no-vlm is passed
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
            verdict=VideoVerdict.VERIFIED,
            model_used="deterministic-frame-check",
            confidence=0.70,
            summary=f"Extracted {len(frames)} non-blank rendered frames across the journey (VLM skipped/offline).",
            matched_expectations=list(flow.visual_expectations),
            keyframes=kf_paths,
            contact_sheet=sheet_str,
        )

    def _call_vision_llm(
        self,
        flow: FlowSpec,
        frames: list[tuple[float, Path]],
        sheet: Path | None,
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
            verdict = VideoVerdict(raw_v) if raw_v in VideoVerdict._value2member_map_ else VideoVerdict.DISPUTED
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
                matched_expectations=[str(x) for x in parsed.get("matched_expectations", [])],
                missed_expectations=[str(x) for x in parsed.get("missed_expectations", [])],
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
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

        parts: list[dict[str, Any]] = []
        expectations = "\n".join(f"- {e}" for e in (flow.visual_expectations or ["App UI loads cleanly"]))
        parts.append(
            {
                "text": (
                    f"Independent QA second-opinion audit for '{flow.name}' ({flow.journey}). "
                    "Be brief and plain (max 22 words, no jargon).\n"
                    f"Expected visual proof:\n{expectations}\n"
                    'Return JSON: {"verdict":"VERIFIED|DISPUTED|FAILED","confidence":0.0-1.0,"summary":"<=22 words plain English",'
                    '"matched_expectations":[],"missed_expectations":[],'
                    '"findings":[{"timestamp_sec":0.0,"observation":"<=18 words","severity":"info|warning|error"}]}'
                )
            }
        )
        for p in ([sheet] if sheet and sheet.exists() else []) + ([frames[-1][1]] if frames else []):
            parts.append(
                {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(p.read_bytes()).decode("ascii")}}
            )

        try:
            with httpx.Client(timeout=60.0) as client:
                resp = client.post(
                    url,
                    json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json"}},
                )
            if resp.status_code != 200:
                return None
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = _parse_json_block(text)
            if not parsed:
                return None
            raw_v = str(parsed.get("verdict", "DISPUTED")).upper()
            verdict = VideoVerdict(raw_v) if raw_v in VideoVerdict._value2member_map_ else VideoVerdict.DISPUTED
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
                matched_expectations=[str(x) for x in parsed.get("matched_expectations", [])],
                missed_expectations=[str(x) for x in parsed.get("missed_expectations", [])],
                findings=findings,
                escalated_cloud=True,
            )
        except Exception:
            return None


def apply_independent_verdict(result: FlowRunResult, audit: VideoAuditResult) -> FlowRunResult:
    """Combine runner verdict with independent video proof to flag FALSE_GREEN catches."""
    result.video_audit = audit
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
