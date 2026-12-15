# TestBench

Multi-method, multi-device E2E test orchestrator for all 18 projects in `Important Projects.txt`.

## Stack (Built on Best-of-Breed Open Source + Local Tools)

- **Multi-Device Orchestration:** [Google Mobly](https://github.com/google/mobly) + `pytest` + `Typer` (`tb` CLI)
- **Mobile UI Execution:** [Maestro](https://github.com/mobile-dev-inc/Maestro) (deterministic YAML flows), **AndroidWorld MCP** (fast loopback UI/logcat/crash/DB inspection with ADB fallback), and **Artemis** (autonomous visual journeys)
- **Desktop UI & Paired Servers:** [cua-driver](https://github.com/trycua/cua) (native Windows UI Automation for Compose Desktop apps like AndroidWorld, JobFinder, PhoneBackup)
- **Web & Mobile PWA:** [Playwright](https://playwright.dev/python/) (desktop + 412px mobile viewport emulation, native video + console/network error capture)
- **Video Recording:** `scrcpy 5.1` headless MP4 recording on Android (no 3-minute limit) with `adb screenrecord` fallback, `ffmpeg gdigrab` for Windows Desktop, Playwright video transcoded to H.264 MP4
- **Independent Blind Video Audit:** `ffmpeg` keyframe + contact-sheet extraction judged blindly (without knowing the runner's PASS/FAIL verdict) by local Ollama vision (`qwen3-vl-artemis:8b`) to catch **False Greens**
- **Layman Failure Diagnosis:** Local Ollama (`nimble:latest` / `qwen4:latest`) translates failed flows + component logs + visual audit into plain English
- **Date-Wise HTML Reports:** Self-contained `reports/index.html` + `reports/YYYY-MM-DD/run-HHMMSS/index.html` with inline `<video>` playback, contact sheets, component-scoped redacted logs, cross-date regression diffs, plus standard `junit.xml` and `allure-results/` exports

## Setup

Copy `config/devices.example.yaml` to `config/devices.yaml` (gitignored) and enter your local workspace paths and device serial patterns.

## Safety Guardrails

- **MIUI / USB test phones** (configured in local `config/devices.yaml`): Auto-unlocked via your local unlock script, installs only through `miui-install.sh`, never uninstalled or wiped (`pm clear` blocked), Maestro uses `--no-reinstall-driver`.
- **Wireless personal phones**: Never wiped or uninstalled; checks lock state first and uses word-by-word `KEYCODE_SPACE` typing for Gboard.
- **Headless Emulators (`P10P`, `P10P-Play`, `wear_api34`)**: Used for destructive `fresh_install` onboarding journeys; shut down automatically before Phase C Ollama auditing to protect RAM.
- **Single-Gradle-Build Lock**: `tmp/gradle.lock` ensures only one Gradle build runs at a time with `--no-daemon -Pkotlin.compiler.execution.strategy=in-process`.

## Quick Usage

```powershell
# Inspect connected devices, lock status, AndroidWorld MCP, and Artemis
uv run tb devices

# Check which logged-in desktop servers/apps are currently open and ready
uv run tb preflight

# List all atomic journeys across the 18 Important Projects
uv run tb list-flows

# Run smoke tier across selected projects (records video, component logs, blind video audit, HTML report)
uv run tb run -p scus,portfolio,media-server-setup-kit,agent-workflow -t smoke

# Run a single journey type (e.g., onboarding on headless emulator, or pairing on paired apps)
uv run tb run -j onboarding --start-emulator
uv run tb run -p phonebackup,jobfinder -j pairing

# Run the Google Mobly multi-device paired Desktop+Phone suite
uv run tb mobly-paired -p phonebackup
```
