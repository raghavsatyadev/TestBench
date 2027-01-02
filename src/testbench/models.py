"""Core Pydantic data models for projects, atomic flows, devices, audits, and reports."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Verdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    FALSE_GREEN = "FALSE_GREEN"  # Runner passed, independent video auditor failed it
    FLAKY = "FLAKY"              # Failed first try, passed on retry
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


class VideoVerdict(str, Enum):
    VERIFIED = "VERIFIED"
    DISPUTED = "DISPUTED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class DriverKind(str, Enum):
    MAESTRO = "maestro"
    ANDROIDWORLD = "androidworld"
    ARTEMIS = "artemis"
    MOBLY_PAIRED = "mobly_paired"
    DESKTOP_CUA = "desktop_cua"
    WEB_PLAYWRIGHT = "web_playwright"
    STATIC_CMD = "static_cmd"


class Precondition(str, Enum):
    NONE = "none"
    FRESH_INSTALL = "fresh_install"         # Destructive (pm clear) — emulators ONLY
    LOGGED_IN = "logged_in"                 # Preserves user auth — real phones & desktop
    DESKTOP_SERVER_READY = "desktop_server_ready"
    SAMPLE_MODE = "sample_mode"


class StaticCommand(BaseModel):
    name: str
    cmd: str
    needs_gradle_lock: bool = False
    timeout_sec: int = 300


class AndroidConfig(BaseModel):
    module: str
    app_id_dev: str
    app_id_prod: str
    emulator_avd: str = "P10P"
    release_emulator_avd: str | None = None
    requires_login: bool = False


class DesktopConfig(BaseModel):
    exe_path: str | None = None
    window_title: str
    is_server: bool = False
    keep_running: bool = False
    requires_login: bool = False


class WebConfig(BaseModel):
    base_url: str
    server_cmd: str | None = None
    local_serve_dir: str | None = None
    local_port: int | None = None
    ignore_https_errors: bool = False
    requires_login: bool = False
    keep_running: bool = False
    reuse: bool = False


class ProjectConfig(BaseModel):
    id: str = ""
    name: str
    archetype: str
    path: str
    gradle_dir: str | None = None
    android: AndroidConfig | None = None
    desktop: DesktopConfig | None = None
    web: WebConfig | None = None
    static_commands: list[StaticCommand] = Field(default_factory=list)
    component_tags: list[str] = Field(default_factory=list)
    flows_dir: str = ".testbench"


class DevicePolicy(BaseModel):
    id: str = ""
    serial_match: str
    display_name: str
    role: Literal["physical", "emulator", "wear_emulator", "tv"] = "physical"
    avd_name: str | None = None
    allow_destructive: bool = False
    allow_uninstall: bool = False
    use_miui_install: bool = False
    auto_unlock_script: str | None = None
    require_unlocked_screen: bool = False
    maestro_extra_args: list[str] = Field(default_factory=list)
    stop_after_install_failure: bool = False
    gboard_word_by_word: bool = False
    keep_logged_in: bool = True


class DiscoveredDevice(BaseModel):
    serial: str
    state: str
    model: str = "unknown"
    product: str = "unknown"
    policy_id: str | None = None
    display_name: str = ""
    role: str = "unknown"
    allow_destructive: bool = False
    ignored: bool = False
    locked: bool | None = None


class FlowStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str
    target: str | None = None
    value: str | None = None
    timeout_sec: int = 15
    screenshot: bool = True
    showcase: bool = False
    note: str = ""
    allow_http_error: bool = False

    @model_validator(mode="after")
    def _validate_step(self) -> FlowStep:
        act = (self.action or "").strip().lower()
        if not act:
            raise ValueError("Step 'action' must not be empty.")
        if act in ("assert_ui_text", "wait_for_ui_text", "assert_ui_not_text", "assert_text", "assert_text_any"):
            if not (self.value or "").strip():
                raise ValueError(f"Step '{self.action}' requires a non-empty 'value'.")
        elif act == "scroll_to_text":
            if not (self.target or self.value or "").strip():
                raise ValueError("Step 'scroll_to_text' requires 'target' or 'value'.")
        return self


class FlowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    name: str
    journey: str  # onboarding, auth, pairing, core, settings, release_smoke, static, web
    driver: DriverKind
    tier: Literal["smoke", "nightly", "full_release"] = "smoke"
    precondition: Precondition = Precondition.NONE
    target_surface: Literal["android", "desktop", "web", "paired", "host"] = "android"
    variant: Literal["dev", "prod"] = "dev"
    destructive: bool = False
    component_tags: list[str] = Field(default_factory=list)
    maestro_flow: str | None = None
    artemis_goal: str | None = None
    command: str | None = None
    steps: list[FlowStep] = Field(default_factory=list)
    visual_expectations: list[str] = Field(default_factory=list)
    forbidden_visuals: list[str] = Field(
        default_factory=lambda: [
            "Blank white or black screen after launch",
            "App crash dialog ('keeps stopping' / ANR)",
            "Unhandled error banner or stacktrace visible on screen",
        ]
    )
    timeout_sec: int = 180
    viewport: Literal["desktop", "mobile"] | None = None
    viewport_size: tuple[int, int] | None = None
    privacy_blur: bool = False
    privacy_blur_video: bool = False
    showcase: bool = False
    showcase_theme: Literal["light", "dark", "auto"] = "auto"
    storage_state: str | None = None  # web only: saved sign-in from `tb web-login`
    visual_diff_threshold_pct: float = 8.0
    source_file: str = ""

    @field_validator("viewport_size", mode="before")
    @classmethod
    def _parse_viewport_size(cls, value: Any) -> tuple[int, int] | None:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            cleaned = value.strip().lower().replace("×", "x").replace(",", "x")
            parts = [p.strip() for p in cleaned.split("x") if p.strip()]
            if len(parts) != 2:
                raise ValueError(f"Invalid viewport_size '{value}' (expected 'WIDTHxHEIGHT', e.g. '390x844').")
            w, h = int(parts[0]), int(parts[1])
        elif isinstance(value, dict):
            w, h = int(value["width"]), int(value["height"])
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            w, h = int(value[0]), int(value[1])
        else:
            raise ValueError(f"Invalid viewport_size '{value}'.")
        if w < 200 or h < 200:
            raise ValueError(f"viewport_size ({w}x{h}) must be at least 200x200.")
        return (w, h)

    @model_validator(mode="after")
    def _validate_driver_fields(self) -> FlowSpec:
        if self.driver == DriverKind.STATIC_CMD and not (self.command or "").strip():
            raise ValueError(f"Flow '{self.id}' (static_cmd) requires a non-empty 'command'.")
        if self.driver == DriverKind.MAESTRO and not (self.maestro_flow or "").strip():
            raise ValueError(f"Flow '{self.id}' (maestro) requires a non-empty 'maestro_flow'.")
        if self.driver == DriverKind.ARTEMIS and not (self.artemis_goal or "").strip():
            raise ValueError(f"Flow '{self.id}' (artemis) requires a non-empty 'artemis_goal'.")
        if self.driver in (DriverKind.ANDROIDWORLD, DriverKind.DESKTOP_CUA, DriverKind.WEB_PLAYWRIGHT):
            if not self.steps:
                raise ValueError(f"Flow '{self.id}' ({self.driver.value}) requires at least one entry in 'steps'.")
        return self


class VideoFinding(BaseModel):
    timestamp_sec: float | None = None
    observation: str
    severity: Literal["info", "warning", "error"] = "info"


class VideoAuditResult(BaseModel):
    verdict: VideoVerdict = VideoVerdict.SKIPPED
    model_used: str = ""
    confidence: float = 0.0
    summary: str = ""
    matched_expectations: list[str] = Field(default_factory=list)
    missed_expectations: list[str] = Field(default_factory=list)
    findings: list[VideoFinding] = Field(default_factory=list)
    keyframes: list[str] = Field(default_factory=list)
    contact_sheet: str | None = None
    escalated_cloud: bool = False


class VisualDiffResult(BaseModel):
    status: Literal["MATCH", "REGRESSION", "BASELINE_CREATED", "NO_BASELINE", "SKIPPED", "ERROR"] = "SKIPPED"
    diff_pct: float = 0.0
    threshold_pct: float = 8.0
    baseline_path: str | None = None
    diff_image_path: str | None = None
    message: str = ""


class ArtifactAuditResult(BaseModel):
    status: Literal["OK", "ISSUES_FOUND", "SKIPPED"] = "SKIPPED"
    capture_attempts: int = 1
    video_ok: bool | None = None
    screenshots_ok: bool | None = None
    logs_ok: bool | None = None
    issues: list[str] = Field(default_factory=list)


class LaymanDiagnosis(BaseModel):
    what_user_tried: str = ""
    what_happened: str = ""
    why_in_layman_terms: str = ""
    suspected_component: str = ""
    suggested_fix: str = ""
    key_log_excerpt: str = ""
    model_used: str = ""
    triage_tag: Literal["APP_BUG", "OUTDATED_TEST", "DEVICE_HICCUP", "UNKNOWN"] = "UNKNOWN"
    cluster_key: str = ""


class SelectorHealSuggestion(BaseModel):
    step_index: int
    action: str
    old_target: str
    new_target: str
    yaml_suggestion: str = ""
    source_file: str = ""
    confidence: float = 0.0
    reason: str = ""


class StepRecord(BaseModel):
    index: int
    action: str
    target: str = ""
    timestamp_sec: float = 0.0
    screenshot_path: str | None = None
    note: str = ""
    healed_to: str | None = None


class A11yIssue(BaseModel):
    rule: str  # touch_target | missing_label | clipped_or_overlap | low_contrast | axe_violation
    severity: Literal["error", "warning", "info"] = "warning"
    message: str
    node_summary: str = ""
    bounds: str = ""


class A11yAuditResult(BaseModel):
    status: Literal["OK", "ISSUES_FOUND", "SKIPPED"] = "SKIPPED"
    checked_nodes: int = 0
    error_count: int = 0
    warning_count: int = 0
    issues: list[A11yIssue] = Field(default_factory=list)


class PerfRegressionResult(BaseModel):
    status: Literal["OK", "REGRESSION", "NO_BASELINE", "SKIPPED"] = "SKIPPED"
    badge_text: str = ""
    baseline_runs: int = 0
    alerts: list[str] = Field(default_factory=list)
    deltas: dict[str, Any] = Field(default_factory=dict)


class ShowcaseExportResult(BaseModel):
    exported: bool = False
    output_dir: str = ""
    screenshots: list[str] = Field(default_factory=list)
    video_path: str | None = None
    poster_path: str | None = None


class FlowRunResult(BaseModel):
    flow_id: str
    project_id: str
    project_name: str
    flow_name: str
    journey: str
    driver: str
    device_serial: str
    device_name: str
    started_at: datetime
    finished_at: datetime
    duration_sec: float
    runner_verdict: Verdict
    final_verdict: Verdict
    attempts: int = 1
    error_message: str = ""
    runner_stdout: str = ""
    component_log_file: str | None = None
    component_log_lines: int = 0
    error_log_count: int = 0
    crash_detected: bool = False
    video_file: str | None = None
    screenshots: list[str] = Field(default_factory=list)
    step_records: list[StepRecord] = Field(default_factory=list)
    healed_selectors: list[SelectorHealSuggestion] = Field(default_factory=list)
    ui_dump_file: str | None = None
    privacy_blurred: bool = False
    video_privacy_blurred: bool = False
    video_audit: VideoAuditResult = Field(default_factory=VideoAuditResult)
    visual_diff: VisualDiffResult = Field(default_factory=VisualDiffResult)
    artifact_audit: ArtifactAuditResult = Field(default_factory=ArtifactAuditResult)
    a11y_audit: A11yAuditResult = Field(default_factory=A11yAuditResult)
    perf_regression: PerfRegressionResult = Field(default_factory=PerfRegressionResult)
    showcase_export: ShowcaseExportResult = Field(default_factory=ShowcaseExportResult)
    diagnosis: LaymanDiagnosis | None = None
    diff_vs_prev: Literal["NEW_FAIL", "FIXED", "PERSISTENT_FAIL", "UNCHANGED", "NEW"] = "NEW"
    metrics: dict[str, Any] = Field(default_factory=dict)


class SuiteRunSummary(BaseModel):
    run_id: str
    run_date: str
    started_at: datetime
    finished_at: datetime
    duration_sec: float
    tier: str
    devices_seen: list[DiscoveredDevice] = Field(default_factory=list)
    results: list[FlowRunResult] = Field(default_factory=list)
    report_dir: str = ""
    html_report_path: str = ""

    @property
    def counts(self) -> dict[str, int]:
        c = {v.value: 0 for v in Verdict}
        for r in self.results:
            c[r.final_verdict.value] = c.get(r.final_verdict.value, 0) + 1
        return c


class ToolPaths(BaseModel):
    scrcpy: str = "scrcpy"
    ffmpeg: str = "ffmpeg"
    adb: str = "adb"
    maestro: str = "maestro"
    cua_driver: str = "cua-driver"
    artemis_dir: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    vision_model: str = "qwen3-vl-artemis:8b"
    explainer_model: str = "nimble:latest"
    fallback_explainer_model: str = "qwen4:latest"


class BenchConfig(BaseModel):
    root_dir: Path
    workspace_root: Path
    important_projects_file: Path
    miui_install_script: Path
    miui_unlock_script: Path
    tools: ToolPaths
    devices: dict[str, DevicePolicy]
    ignored_serial_patterns: list[str]
    projects: dict[str, ProjectConfig]
