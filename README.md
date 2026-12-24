# TestBench

End-to-end test runner for Android apps, Windows desktop apps, websites and static checks. Journeys are YAML files kept in each app's repository; TestBench runs them, records video and logs, and builds HTML reports by date.

It is built around my own projects (about 200 flows across 18 of them). The project list in `config/projects.yaml` is mine; edit it or add your projects from **E2E Settings**.

<p align="center">
  <img src="docs/media/demo.gif" alt="TestBench HTML report dashboard walkthrough showing pass-rate trend, run details, video evidence, and step logs" width="720" />
</p>

| Dashboard overview | Run summary & step logs | Video & screenshot evidence |
| :---: | :---: | :---: |
| <img src="docs/screenshots/dashboard-overview.png" alt="TestBench dashboard overview with pass-rate trend and flake watchlist" width="280" /> | <img src="docs/screenshots/run-detail.png" alt="TestBench run detail showing verified journeys, step trace, and logs" width="280" /> | <img src="docs/screenshots/flow-evidence.png" alt="TestBench flow card with recorded MP4 video and step screenshot thumbnails" width="280" /> |

## Install

### Install with an AI agent (recommended)

```text
Help me set up TestBench: https://github.com/raghavsatyadev/TestBench.git

1. Clone the repository locally (ask me where if unsure). Do not run anything yet.
2. Review pyproject.toml, src/testbench/ and config/ for network listeners, commands run on my
   machine or devices, firewall changes, cloud uploads and files written outside the clone.
3. Summarize what you found and which optional tools are missing. Wait for my approval.
4. After I approve, run: uv run tb setup
```

### Manual install

Needs Windows, Python 3.14 or newer and [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/raghavsatyadev/TestBench.git
cd TestBench
uv run tb setup
```

`tb setup` creates the gitignored `config/devices.yaml` and `config/project_paths.yaml`, builds the dashboard, opens it in your browser and serves it on port `8787`. It keeps running until you press Ctrl+C. Read [Privacy and safety](#privacy-and-safety) before using it on a shared network.

Install only the tools your journeys use:

| Target | Tools |
| --- | --- |
| Android | `adb` and an emulator or phone, [Maestro](https://github.com/mobile-dev-inc/Maestro), `scrcpy` (falls back to `adb screenrecord`), AndroidWorld MCP (falls back to plain ADB), Artemis |
| Windows desktop | [cua-driver](https://github.com/trycua/cua), `ffmpeg` |
| Web and mobile web | [Playwright](https://playwright.dev/python/) with Chrome or Edge, `ffmpeg` |
| Video review and failure summaries | [Ollama](https://ollama.com/) with a vision model (`qwen3-vl-artemis:8b` by default), `ffmpeg` |

## Journeys

Put one or more YAML files in `<ProjectRoot>/.testbench/`. All `*.yaml` files there are loaded. If a project has none, TestBench looks in `flows/<project_id>/`.

```yaml
- id: myapp_settings_01_theme
  project_id: myapp
  name: "Theme toggle persists across relaunch"
  journey: settings
  driver: androidworld
  tier: smoke
  target_surface: android
  steps:
    - {action: relaunch}
    - {action: tap_text, target: "Switch to light theme"}
    - {action: relaunch}
    - {action: assert_ui_text, value: "Switch to dark theme"}
  visual_expectations:
    - "The app is still light after the relaunch"
  forbidden_visuals:
    - "App crash dialog"
```

| `driver` | Runs |
| --- | --- |
| `maestro` | A Maestro flow |
| `androidworld` | UI steps through AndroidWorld MCP or ADB |
| `artemis` | A goal for the Artemis visual agent |
| `mobly_paired` | A desktop and phone pairing suite on [Google Mobly](https://github.com/google/mobly) |
| `desktop_cua` | A Windows desktop app through cua-driver |
| `web_playwright` | A website or PWA in Playwright |
| `static_cmd` | A command, such as a build or a validation script |

Tiers are `smoke`, `nightly` and `full_release`. Flows that wipe app data are marked `precondition: fresh_install` and run on emulators only.

## How a run works

1. **Build and install** (optional): one Gradle build at a time, then a device-safe APK install.
2. **Run:** each flow records MP4 video, screenshots, component logs and, on Android, start time, jank and memory figures. Desktop and web server fixtures are started and supervised for the flows that need them.
3. **Review:** a local vision model checks video keyframe sheets without seeing the runner's result, to catch false passes. Screenshots are compared with saved baselines, and failures get a short plain-English explanation.

## Reports

- Dashboard at `reports/index.html`: results by date, pass-rate trend, flaky flow watchlist, light and dark themes, and E2E Settings (when served).
- Free up disk space with **Delete run** and **Delete date** on the dashboard (or **Delete run** inside a report). Deleted reports go to the Recycle Bin, and a date with a run in progress can't be deleted.
- Each run keeps video, screenshots, step trace and logs for passing and failing flows, grouped by project under `reports/<date>/`.
- JUnit XML and Allure result files.
- MP4 seeking works from phones and tablets on the same network.

## Commands

```powershell
uv run tb devices                                   # devices, lock state, AndroidWorld MCP, Artemis
uv run tb session-check                             # apps, servers and Ollama ready?
uv run tb list-flows                                # flows found in each project
uv run tb build-install -p myapp -v DevDebug        # build and install APKs
uv run tb run --changed -t smoke --start-emulator   # changed projects, smoke tier
uv run tb run -p myapp -j settings -d <serial>      # one journey on one device
uv run tb web-login -p myapp                        # sign in once, reuse the browser session
uv run tb audit reports/<date>/<run-id>             # review a saved run again, no device needed
uv run tb report                                    # rebuild the dashboard
uv run tb serve --port 8787                         # serve reports on the local network
uv run tb serve --host 127.0.0.1                   # this PC only, for use behind an HTTPS proxy
uv run tb mobly-paired -p myapp                     # desktop and phone pairing suite
```

`tb run` also takes `--build`, `--update-baselines`, `--retries`, `--serve`, `--privacy-blur` (screenshots), `--privacy-blur-video` and `--escalate-cloud`.

### Exit codes

- `tb run` and `tb audit` exit `0` only when at least one flow ran and none failed, errored, or were caught as false green.
- Unknown `-p` project IDs, invalid or duplicate flow YAML, all-skipped runs, and failures all exit `1` (including after `--serve` stops).
- `tb release-check` exits `1` if no physical phone is connected unless `--allow-no-phones` is passed.

## Privacy and safety

- **Reports are readable on the LAN, while settings changes and deletes are local-only.** `tb setup` and `tb serve` listen on all network interfaces so phones and tablets on the same Wi-Fi can open reports and videos. Changing **E2E Settings** (`POST /api/settings/*`) and deleting reports (`POST /api/runs/delete`) are allowed only from this PC (`127.0.0.1` / `localhost`, matching `Origin` and `Host`, `application/json`), and UNC network share paths are rejected. Run it only on a network you trust, and stop it when you are done.
- **Behind an HTTPS proxy,** use `tb serve --host 127.0.0.1` so reports open only through the proxy and its login. Requests that carry a proxy header (`Via`, `Forwarded` or `X-Forwarded-*`) never count as coming from this PC, so the proxy must send one of them.
- Recordings and screenshots can show personal data. Logs are redacted, and `privacy_blur` flows withhold raw UI dumps and component logs from reports and extracts, and withhold any image that fails to blur.
- Video review runs locally, and if the local vision model is offline or unreachable when auditing is enabled, the flow fails with a clear reason (use `--no-audit-video` to skip VLM checks). With `--escalate-cloud` and `GEMINI_API_KEY` set, disputed or failed flows (including `privacy_blur` flows when `--escalate-cloud` is explicitly turned on) send a keyframe sheet, the last frame and the expected results to Google Gemini before local redaction.
- With the default device config, physical phones are never wiped and apps are never uninstalled from them. Destructive journeys run on emulators.
- `config/devices.yaml`, `config/auth/` (saved browser sessions), `reports/`, `baselines/` and `tmp/` are gitignored.

## Support

My apps and tools are free and open source. If one saves you time, you can support the work:

| India (UPI) | International (GitHub Sponsors) |
| :---: | :---: |
| <a href="https://raghavsatyadev.github.io/donate/"><img src="https://raghavsatyadev.github.io/donate/upi-qr.png" width="136" alt="UPI QR code for satyadev@goaxb" /></a><br />`satyadev@goaxb` · [Open donate page](https://raghavsatyadev.github.io/donate/) | [![Sponsor on GitHub](https://img.shields.io/badge/Sponsor_on_GitHub-raghavsatyadev-1b6b46?style=for-the-badge&logo=githubsponsors&logoColor=white)](https://github.com/sponsors/raghavsatyadev)<br />One-time or monthly via GitHub Sponsors |
