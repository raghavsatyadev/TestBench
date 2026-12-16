# TestBench

Multi-method, multi-device test orchestrator for all projects in `Important Projects.txt`.

## Stack

- **Multi-Device Orchestration:** [Google Mobly](https://github.com/google/mobly) + `pytest` + `Typer` (`tb` CLI)
- **Mobile UI Execution:** [Maestro](https://github.com/mobile-dev-inc/Maestro) (YAML flows), **AndroidWorld MCP** (UI tree, screenshots, logcat, crash inspection with ADB fallback), and **Artemis** (visual agent)
- **Desktop & Paired Servers:** [cua-driver](https://github.com/trycua/cua) + supervised server fixtures (`DeskDeck`, `JobFinder`, `PhoneBackup`, `AndroidWorld`) that stay logged in and capture server logs per flow
- **Web & Mobile PWA:** [Playwright](https://playwright.dev/python/) (Desktop + 412px mobile viewport, video, console & network logs)
- **Video & Perf Telemetry:** `scrcpy 5.1` headless MP4 (`adb screenrecord` fallback), `ffmpeg gdigrab` (Desktop), Playwright H.264 MP4 (Web), plus `am start -W`, `dumpsys gfxinfo` (jank/p95), and `dumpsys meminfo` (PSS MB)
- **Independent Video Proof & Plain-English Summary:** `ffmpeg` keyframe contact sheets checked blindly by local Ollama (`qwen3-vl-artemis:8b`, optional `--escalate-cloud` Gemini 2nd opinion) to catch false greens, plus short plain-English failure cards (`nimble` / `qwen4`) with collapsible Engineering Details
- **Visual Baseline Diff & Privacy Blur:** Pixel diff against `baselines/` (`--update-baselines`) and optional central-region PII blur (`--privacy-blur`) applied after auditing
- **Mobile-Friendly Home Wi-Fi Reports:** Date-wise `reports/index.html` (SVG pass-rate trends + flake watchlist) and per-run HTML reports (`junit.xml` + `allure-results/` too), served over home Wi-Fi with HTTP 206 byte-range MP4 seeking (`tb serve`)

## Setup

Copy `config/devices.example.yaml` to `config/devices.yaml` (gitignored) and enter your local workspace paths and device serial patterns.

## Safety Guardrails

- **MIUI / USB test phones** (configured in local `config/devices.yaml`): Auto-unlocked via your local unlock script, installs only through `miui-install.sh`, never uninstalled or wiped (`pm clear` blocked), Maestro uses `--no-reinstall-driver`.
- **Wireless personal phones**: Never wiped or uninstalled; checks lock state first and uses word-by-word `KEYCODE_SPACE` typing for Gboard.
- **Headless Emulators (`P10P`, `P10P-Play`, `wear_api34`)**: Handle destructive `fresh_install` onboarding journeys and shut down before Phase C AI auditing to protect RAM.
- **Single-Gradle-Build Lock**: `tmp/gradle.lock` enforces one Gradle build at a time (`--no-daemon -Pkotlin.compiler.execution.strategy=in-process`).

## Commands

```powershell
# Inspect devices, lock states, AndroidWorld MCP, and Artemis
uv run tb devices

# Consolidated readiness check (logged-in Desktop apps, Web servers, Mobile apps, Ollama)
uv run tb session-check

# List all atomic user-journey flows
uv run tb list-flows

# Phase A: Build & safely install DevDebug / ProdRelease / GitRelease APKs
uv run tb build-install -p scus,cashbackpicker -v DevDebug,ProdRelease

# Run smoke tier across changed projects only, with blind video check + Wi-Fi server
uv run tb run --changed -t smoke --start-emulator --serve

# Run specific journeys (onboarding on emulator, or pairing on paired apps)
uv run tb run -j onboarding --start-emulator
uv run tb run -p phonebackup,jobfinder -j pairing

# Save visual baselines / blur PII in screenshots / enable cloud vision 2nd opinion
uv run tb run -p portfolio -t smoke --update-baselines --privacy-blur --escalate-cloud

# Re-audit a saved run offline (no devices needed) or rebuild date-wise dashboard
uv run tb audit reports/2026-12-16/run-042600
uv run tb report

# Serve date-wise HTML reports & MP4 videos over Home Wi-Fi (phone/tablet/laptop friendly)
uv run tb serve --port 8787

# Run Google Mobly multi-device paired Desktop+Phone suite
uv run tb mobly-paired -p phonebackup
```
