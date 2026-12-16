# TestBench

Multi-method, multi-device test orchestrator for all projects in `Important Projects.txt`.

## One-Line Setup

```powershell
uv run tb setup
```

That single command bootstraps local gitignored configs (`config/devices.yaml` and `config/project_paths.yaml`), builds the report dashboard, opens it in your browser, and serves it over home Wi-Fi (`http://<LAN_IP>:8787/`). From **E2E Settings** inside the dashboard you can configure workspace/project folder paths, add new projects, and edit device or local AI model settings visually.

## Where Journey Configs Live

Each app owns its own user-journey config inside its repository at:

```
<ProjectRoot>/.testbench/journeys.yaml
```

TestBench automatically discovers every `*.yaml` inside `<ProjectRoot>/.testbench/` using the paths configured in **E2E Settings** (`config/project_paths.yaml`).

## Stack

- **Multi-Device Orchestration:** [Google Mobly](https://github.com/google/mobly) + `pytest` + `Typer` (`tb` CLI)
- **Mobile UI Execution:** [Maestro](https://github.com/mobile-dev-inc/Maestro) (YAML flows), **AndroidWorld MCP** (UI tree, screenshots, logcat, crash inspection with ADB fallback), and **Artemis** (visual agent)
- **Desktop & Paired Servers:** [cua-driver](https://github.com/trycua/cua) + supervised server fixtures (`DeskDeck`, `JobFinder`, `PhoneBackup`, `AndroidWorld`) that stay logged in and capture server logs per flow
- **Web & Mobile PWA:** [Playwright](https://playwright.dev/python/) (Desktop + 412px mobile viewport, video, console & network logs)
- **Video & Perf Telemetry:** `scrcpy 5.1` headless MP4 (`adb screenrecord` fallback), `ffmpeg gdigrab` (Desktop), Playwright H.264 MP4 (Web), plus `am start -W`, `dumpsys gfxinfo` (jank/p95), and `dumpsys meminfo` (PSS MB)
- **Independent Video Proof & Plain-English Summary:** `ffmpeg` keyframe contact sheets checked blindly by local Ollama (`qwen3-vl-artemis:8b`, optional `--escalate-cloud` Gemini 2nd opinion) to catch false greens, plus short plain-English failure cards (`nimble` / `qwen4`) with collapsible Engineering Details
- **Visual Baseline Diff & Privacy Blur:** Pixel diff against `baselines/` (`--update-baselines`) and optional central-region PII blur (`--privacy-blur`) applied after auditing; `--privacy-blur-video` (or `privacy_blur_video: true` on a flow) blurs recordings too
- **Signed-in web journeys:** run `uv run tb web-login -p deskdeck` once, sign in by hand, then add `storage_state: deskdeck` to the flow (saved under gitignored `config/auth/`)
- **Mobile-Friendly Home Wi-Fi Reports:** Material 3 Expressive date-wise dashboard (`reports/index.html`) with Light/Dark circular theme reveal, SVG pass-rate trends, flake watchlist, live **E2E Settings**, and HTTP 206 byte-range MP4 seeking (`tb serve` / `tb setup`)

## Safety Guardrails

- **MIUI / USB test phones** (configured in local `config/devices.yaml`): Auto-unlocked via your local unlock script, installs only through `miui-install.sh`, never uninstalled or wiped (`pm clear` blocked), Maestro uses `--no-reinstall-driver`.
- **Wireless personal phones**: Never wiped or uninstalled; checks lock state first and uses word-by-word `KEYCODE_SPACE` typing for Gboard.
- **Headless Emulators (`P10P`, `P10P-Play`, `wear_api34`)**: Handle destructive `fresh_install` onboarding journeys and shut down before Phase C AI auditing to protect RAM.
- **Single-Gradle-Build Lock**: `tmp/gradle.lock` enforces one Gradle build at a time (`--no-daemon -Pkotlin.compiler.execution.strategy=in-process`).

## Commands

```powershell
# One-line setup + launch Dashboard & E2E Settings over Home Wi-Fi
uv run tb setup

# Inspect devices, lock states, AndroidWorld MCP, and Artemis
uv run tb devices

# Consolidated readiness check (logged-in Desktop apps, Web servers, Mobile apps, Ollama)
uv run tb session-check

# List all atomic user-journey flows discovered from each app's .testbench/ folder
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
