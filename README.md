<div align="center">

# Focus Bounty

**An anti-procrastination, privacy-first Windows focus tracker that turns AI-verified deep work into spendable rewards.**

[English](README.md) · [简体中文](README.zh-CN.md)

[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows)](https://github.com/Yu1us/focus-bounty)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/windows/)
[![Powered by ActivityWatch](https://img.shields.io/badge/Tracker-ActivityWatch-2EA44F?style=flat-square)](https://activitywatch.net/)
[![Storage: Local SQLite](https://img.shields.io/badge/Storage-Local%20SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)](#privacy-first--local-first-architecture)
[![Screenshots: RAM-Only](https://img.shields.io/badge/Screenshots-RAM--Only%20(Zero%20Disk)-8A2BE2?style=flat-square)](#privacy-first--local-first-architecture)
[![LLM: OpenAI / Anthropic Compatible](https://img.shields.io/badge/LLM-OpenAI%20%2F%20Anthropic%20Compatible-F59E0B?style=flat-square)](#3-configure-your-llm-endpoint)

[Why Focus Bounty](#why-focus-bounty) · [How It Works](#how-it-works) · [Comparison](#how-it-compares) · [Privacy Architecture](#privacy-first--local-first-architecture) · [Quick Start](#quick-start-windows) · [Companion Game](#recommended-companion-little-writer-desktop-companion-demo) · [FAQ](#faq)

</div>

---

**Focus Bounty** is an open-source, local-first Windows system tray app designed for **anti-procrastination, ADHD-friendly gamified self-discipline, and privacy-conscious builders**. Built on top of [ActivityWatch](https://activitywatch.net/) and multimodal LLMs (Kimi, OpenAI, Anthropic, or local Ollama/LM Studio endpoints), it eliminates **"fake focus" (window-camping)** by verifying real comprehension at the end of each focus block, minting spendable reward points ("bounty") into a local SQLite ledger, and pulling you back when distractions strike—while keeping all screenshots strictly in RAM and never writing them to disk.

---

## Why Focus Bounty?

Most productivity timers fail ADHD brains and chronic procrastinators in two predictable ways:

1. **The "Fake Focus" Trap**: A Pomodoro timer or passive tracker rewards you just for leaving VS Code, a PDF reader, or an arXiv tab open—even if you stared blankly or zoned out for 40 minutes.
2. **The Guilt-Ridden Leisure Trap**: Without a clear "earn → spend" economy, taking a break feels guilty, which fuels burnout and revenge procrastination.

**Focus Bounty closes the dopamine loop with Proof-of-Focus:**

- **AI Proof-of-Focus Quizzes**: Every 45 minutes of verified active work (or on manual settle), an LLM inspects your ActivityWatch timeline and up to 3 in-memory snapshots to ask **1 concise, substantive question** about what you were *actually* working on (e.g., a bug's root cause, a paper's method, or the next step in your code)—never trivial meta-questions like *"Which app was open?"*.
- **Graded Bounty Settlement**: Pass (≥80) earns **100%** credit; partial (≥50) earns **60%**; fail earns **25%**; skipping earns **10%**. Verified focus converts directly into reward points in your local SQLite ledger.
- **Desktop Distraction & AFK Recall**: Returning after 4+ minutes away or spending 90+ seconds in a configured desktop distraction app such as Steam can trigger a recall check-in. Passing keeps your progress. Failing or skipping deducts 5 minutes by default. Continued active use of a desktop distraction app counts toward `triggers.distraction_ignore_seconds` (90 seconds by default). Set it to `0` to disable automatic skipping.
- **All-day Browsing Reminders**: Get a reminder while browsing after accumulating 3 active minutes on non-work pages over the last 5 minutes, across sites and after ending work for the day. Privacy exclusions, incognito tabs, work pages and timeboxed exploration are excluded. Time in other apps or away from the computer adds zero seconds. Ordinary local pages count toward the timer, with their titles and URLs kept out of reminder content. Each planned break has a shared deadline of up to 15 minutes. If you are still browsing when it ends, the reminder asks you to wrap up.
- **Full Dopamine Economy**: Redeem earned points guilt-free for breaks, coffee, snacks, or games (`--redeem`), award yourself manual habit bonuses for workouts or offline discipline (`--bonus`), and even log off-PC doomscrolling as overdraft debt (`--deduct`) to earn back through real focus.
- **Automatic Daily Review Notes**: Optionally append every verified focus Q&A straight into your **Obsidian** or plain **Markdown** daily notes under a custom heading (e.g., `## 工作复盘`).

---

## How It Works

```mermaid
flowchart LR
    AW["ActivityWatch (Local 127.0.0.1)\nWindow + AFK + Browser Events"] --> Filter["Overlap & Rule Engine\n(not-afk ∩ Whitelist - Privacy)"]
    Filter -->|"Whitelisted Active Window\n(Every 8 min)"| Capture["In-Memory Ring Buffer\n(Max 4 JPEG Frames, RAM Only)"]
    Filter -->|"45 min Block\nor Manual Settle"| Quiz["Multimodal LLM\n(OpenAI / Anthropic / Local)"]
    Capture -->|"Up to 3 Frames\n(Wiped Immediately)"| Quiz
    Filter -->|"AFK >= 4 min or\nDesktop distraction >= 90s"| Recall["Recall Check-In Popup\n(Pass or -5 min Penalty)"]
    Filter -->|"Active non-work browsing >= 3 min in 5 min"| Browse["Browsing Reminder"]
    Quiz -->|"Score: 100% / 60% / 25% / 10%"| Ledger["Local SQLite Bounty Ledger\n(Points, Bonuses, Redemptions, Debt)"]
    Quiz -.->|"Optional"| Journal["Obsidian / Markdown\nDaily Review Note"]
    Ledger --> Reward["Guilt-Free Rewards\n(Tray Presets & CLI)"]
```

---

## How It Compares

| Capability | **Focus Bounty** | Traditional Pomodoro Timers | Plain ActivityWatch / RescueTime | Habitica / To-Do Gamifiers |
|---|:---:|:---:|:---:|:---:|
| **Automatic active time tracking** | Yes (via ActivityWatch) | Manual start/stop | Yes | Manual check-off |
| **Prevents "Fake Focus" (window-camping)** | **Yes (AI Proof-of-Focus quiz)** | No | No | Honor system |
| **Distraction & AFK pull-back check-ins** | **Yes (with progress penalty)** | No | Passive charts only | No |
| **Built-in reward & overdraft economy** | **Yes (earn, redeem, bonus, debt)** | No | No | Gold / HP (no time verification) |
| **Screenshots stay RAM-only (zero disk)** | **Yes (max 4 frames, auto-wiped)** | N/A | N/A | N/A |
| **Local-first SQLite + local LLM ready** | **Yes** | Varies | ActivityWatch: Yes / RescueTime: Cloud | Cloud |
| **Auto-appends to Obsidian / Markdown** | **Yes** | Rarely | No | No |

---

## Privacy-First & Local-First Architecture

Focus Bounty is engineered for users who refuse to send raw desktop recordings to opaque cloud trackers:

- **RAM-Only Screenshot Ring Buffer**: Captures are held exclusively in an in-memory `deque(maxlen=4)` as compressed JPEG bytes. They are **never written to disk** and are immediately cleared when settlement begins or the app exits.
- **Strict Whitelist & Occlusion Verification**: Screenshots are taken **only** of whitelisted work processes on the active monitor's client area. If the foreground window, geometry, or occlusion state changes mid-capture, the frame is discarded.
- **Incognito & URL Sanitization**: Chromium browser windows are verified via Windows UI Automation (normal window + address bar URL); incognito tabs are skipped automatically. Before any URL reaches an LLM, query parameters and fragments are stripped.
- **Privacy Always Wins**: Built-in defaults exclude chat apps and password managers (`WeChat`, `QQ`, `1Password`, `Bitwarden`, `KeePassXC`, etc.). `privacy` rules always take precedence over `work` and `distraction` rules, and config validation explicitly blocks excluded privacy processes from being added to `capture.ignore_overlay_processes`.
- **Loopback & Credential Safety**: ActivityWatch access is enforced to loopback (`127.0.0.1` / `localhost` / `::1`). LLM endpoints require HTTPS or local HTTP (enabling **100% offline local vision models** via Ollama, LM Studio, or vLLM), and API headers are sent via unredirected headers so credentials never leak across HTTP redirects.
- **Prompt-Injection Defense**: System prompts explicitly treat activity traces, screenshots, and user answers as untrusted data and forbid extracting secrets or personal info.
- **Ultra-Lightweight Footprint**: Pure Python standard library (`sqlite3`, `tkinter`, `urllib`, `ctypes`) plus only **3 pip dependencies** (`mss`, `Pillow`, `pystray`).

---

## Quick Start (Windows)

### 1. Install ActivityWatch & Browser Extension

1. Download and start [ActivityWatch for Windows](https://activitywatch.net/downloads/).
2. Install `aw-watcher-web` for your browser from the [ActivityWatch Getting Started guide](https://docs.activitywatch.net/en/latest/getting-started.html#install-the-browser-extension) and enable it (Firefox requires granting recording consent on first run).
3. Open `http://127.0.0.1:5600` and verify that **window**, **AFK**, and **browser** events are being recorded.
4. Default AFK timeout is `180` seconds. If you changed it in ActivityWatch, match `activitywatch.afk_timeout_seconds` in `config.json`.

### 2. Clone & Install Dependencies

Requires **Python 3.11+** with Tcl/Tk ([python.org](https://www.python.org/downloads/windows/)).

```powershell
git clone https://github.com/Yu1us/focus-bounty.git
Set-Location focus-bounty
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.json
notepad config.json
```

### 3. Configure Your LLM Endpoint

Fill in `llm.api_key` in `config.json` (or set the `KIMI_API_KEY` environment variable). Focus Bounty supports **any OpenAI-compatible or Anthropic-compatible** vision/text endpoint, and gracefully falls back to text-only traces if a model rejects images.

| Provider / Mode | `api_protocol` | `base_url` | `model` Example |
|---|---|---|---|
| **Kimi Code (CN)** | `openai` | `https://api.kimi.com/coding/v1` | `k3.2-flash` |
| **Kimi Code (CN)** | `anthropic` | `https://api.kimi.com/coding/` | `k3.2-flash` |
| **Kimi Open Platform (CN)** | `openai` | `https://api.moonshot.cn/v1` | `kimi-k3` |
| **OpenAI / Compatible Cloud** | `openai` | `https://api.openai.com/v1` | `gpt-4o-mini` |
| **Anthropic / Compatible Cloud** | `anthropic` | `https://api.anthropic.com/v1` | `claude-sonnet-4-5` |
| **Local Vision LLM (Ollama / LM Studio)** | `openai` | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` (use any non-empty placeholder for `api_key`) |

> **Note**: When `user_agent` is left empty, it defaults to `WorkLedger-Windows/1.0`. Restart the app after editing `config.json`. Reference docs: [Kimi Code API](https://www.kimi.com/code/docs/#api-接入) · [Kimi Open Platform](https://platform.kimi.com/docs/api/chat).

### 4. Run First-Day Verification Tests

Both test runs write to an isolated `data/ledger.test.sqlite3` database using synthetic traces and a generated sample JPEG:

```powershell
# 1) Offline self-test: answer "SUM" in the popup and verify ~12 min & 2 points are credited
.\.venv\Scripts\python.exe main.py --test-quiz --offline

# 2) Live LLM self-test: verify quiz generation & grading against your configured API
.\.venv\Scripts\python.exe main.py --test-quiz

# 3) Inspect the test ledger stats
.\.venv\Scripts\python.exe main.py --test-ledger --stats
```

### 5. Launch the Tray App (and Optional Autostart with ActivityWatch)

```powershell
.\.venv\Scripts\python.exe main.py
```

Press **Ctrl+Alt+W** or left-click the tray icon to open the quick panel. Repeat the same action or press `Esc` to close it. If the Obsidian journal is enabled, type a todo and press `Enter` to save it. Use `Alt+1` through `Alt+6` or `Ctrl+1` through `Ctrl+6` for the numbered actions. The number keys also work when focus is outside the todo field.

Edit `panel.hotkey` in `config.json` and restart to change the global shortcut. Combine `Ctrl`, `Alt`, `Shift`, or `Win` with a key, such as `Ctrl+Alt+Space`. Set the value to `""` to disable the global shortcut.

Right-click the system tray icon to **settle immediately**, **open today's journal**, **redeem rewards**, **add habit bonuses**, **log off-PC deductions**, **view stats**, or **handle pending settlements**.

**Optional — Auto-start & exit seamlessly with ActivityWatch:**

Focus Bounty includes a native C# launcher (`launcher/aw_work_ledger.cs`) backed by a Windows Job Object so it starts and terminates cleanly alongside `aw-qt`:

```powershell
# Auto-detects standard ActivityWatch install directories, or pass -AwInstallDir explicitly:
.\install_aw_autostart.ps1
# Example with custom path:
# .\install_aw_autostart.ps1 -AwInstallDir "C:\Path\To\ActivityWatch"
```

---

## Daily CLI Commands

```powershell
# View focus & bounty summaries
.\.venv\Scripts\python.exe main.py --stats
.\.venv\Scripts\python.exe main.py --stats today
.\.venv\Scripts\python.exe main.py --stats week
.\.venv\Scripts\python.exe main.py --stats balance

# Dopamine economy: earn bonuses, redeem rewards, log off-PC overdrafts, inspect history
.\.venv\Scripts\python.exe main.py --bonus 5 --note "30 min workout"
.\.venv\Scripts\python.exe main.py --redeem 1.50 --note "Coffee"
.\.venv\Scripts\python.exe main.py --deduct 5 --note "Off-PC scrolling"
.\.venv\Scripts\python.exe main.py --redemptions

# Recover pending settlements (if API/network was down during a quiz)
.\.venv\Scripts\python.exe main.py --pending
.\.venv\Scripts\python.exe main.py --retry 1
.\.venv\Scripts\python.exe main.py --fallback 1
```

- Append `--test-ledger` to run any command against the test database.
- Pass `--config path\to\config.json` to run with an alternate config. Relative SQLite paths resolve from the config file's directory (default: `data/ledger.sqlite3`).

### Obsidian / Markdown Daily Journal Integration

Enable automatic review logging in `config.json`:

```json
"journal": {
  "enabled": true,
  "directory": "C:/Users/YourName/ObsidianVault/Daily",
  "filename_format": "%Y-%m-%d.md",
  "section_heading": "## Focus Review"
}
```

Whenever you submit a non-empty answer in a settlement or recall quiz, Focus Bounty appends a structured Markdown summary (time span, duration, apps, topics, Q&A, score, and bounty earned) right under `section_heading`.

When the journal is enabled and its directory is configured, Start Log (启动记录) prompts you after an AFK return, asks one optional follow-up, and saves the entry under `journal.motivation_heading` (`## 启动记录`). Set `motivation.enabled`, `min_away_minutes`, `max_prompts_per_day`, and `queue_timeout_minutes` in the `motivation` section (defaults `true`, `30`, `1`, and `30`).
Open Start Log from the tray or Quick Panel to record a moment at any time. The daily limit applies to automatic prompts.

---

## Recommended Companion: Little Writer Desktop Companion Demo

If you want to supercharge your **typing and writing momentum** alongside Focus Bounty, check out **[Little Writer Desktop Companion Demo](https://store.steampowered.com/app/5236990/Little_Writer_Desktop_Companion_Demo/)** on Steam ([full game page](https://store.steampowered.com/app/4672770/Little_Writer_Desktop_Companion/)).

- **Why it pairs so well with Focus Bounty**:
  - **Little Writer Desktop Companion** gives you **micro-loop motivation**—every keystroke you type while coding, writing papers, or taking notes powers an adorable little writer sitting on your desktop, turning typing output itself into immediate, cozy visual feedback.
  - **Focus Bounty** handles the **macro-loop**—verifying real comprehension every 45 minutes and turning verified deep work into a guilt-free reward ledger.
- **Pro Tip (Preventing Screenshot Occlusion)**:
  Because desktop companions float on top of your editor, Focus Bounty's strict occlusion detector may treat the overlay as blocking your work window. Simply add the companion's executable name (check exact `.exe` name in Task Manager) to `capture.ignore_overlay_processes` in `config.json`:

  ```json
  "capture": {
    "enabled": true,
    "interval_minutes": 8,
    "max_edge": 1280,
    "jpeg_quality": 70,
    "ignore_overlay_processes": ["LittleWriter.exe"]
  }
  ```

  *(Replace `"LittleWriter.exe"` with the exact process name shown in Windows Task Manager. This setting also works great for IME candidate windows, Pomodoro widgets, and eye-care overlays—and is strictly prevented from overlapping with `privacy.exclude_processes`.)*

---

## Tracking, Capture & Settlement Rules

- **Exact Overlap Timing**: Counts only the real intersection between whitelisted window events and `not-afk` events. Browser tabs additionally require time-overlapping, title-matching `aw-watcher-web` events. Domains match root and subdomains. Priority order: `privacy` > `work` > `distraction`.
- **Smart Capture Policy**: Default interval is 8 minutes (first eligible frame can trigger immediately after startup). Chromium windows are verified via Windows UI Automation; browsers whose address bars cannot be UIA-verified (such as Firefox) still participate in quizzes via verified ActivityWatch web traces.
- **Scoring, Resilience & Day Rollover**: If a request times out, fails, or returns malformed JSON, Focus Bounty **never drops your work hours**—it stores a `pending` settlement record that you can retry (`--retry <id>`) or settle at the fallback ratio (`--fallback <id>`, default 25%). A configurable logical day boundary (`triggers.day_start_hour`, default `4` for 04:00 AM, so late-night sessions past midnight are not interrupted) automatically rolls over leftover previous-day work: net focus ≥ `day_rollover_min_minutes` (default 5 min) is silently saved as a `pending` record (with a tray reminder once you return active) and stale RAM frames are cleared; shorter fragments are discarded. Extended breaks ≥ `max_away_recall_minutes` (default 60 min) automatically skip the AFK recall prompt. Cross-midnight or retried settlements are attributed to the original block's end date; weekly totals start Monday in local Windows time.

---

## FAQ

<details>
<summary><strong>How does Focus Bounty prevent "fake focus" or gaming the timer?</strong></summary>

Passive timers only check whether an app is in the foreground. Focus Bounty combines **ActivityWatch `not-afk` overlap**, **distraction/AFK recall check-ins**, and **AI Proof-of-Focus short-answer quizzes** grounded in your actual work context. If you zone out with VS Code open, you won't pass the comprehension question and won't earn full bounty.
</details>

<details>
<summary><strong>Are my screenshots saved to disk or stored in the cloud?</strong></summary>

Focus Bounty **never writes screenshots to disk**—it keeps at most 4 compressed JPEG frames in RAM and wipes them immediately upon settlement or exit. If you want zero cloud transmission as well, point `llm.base_url` to a local vision model running on `http://127.0.0.1` (such as Ollama or LM Studio), or set `capture.enabled` to `false` for pure text-trace verification.
</details>

<details>
<summary><strong>Can I use Focus Bounty with OpenAI, Claude, or local Ollama instead of Kimi?</strong></summary>

Yes. `llm_client.py` natively speaks both `openai` (`/chat/completions`) and `anthropic` (`/v1/messages`) protocols and allows HTTPS or local `http://127.0.0.1` endpoints. Any vision-capable or text-only model behind those protocols works out of the box.
</details>

<details>
<summary><strong>What happens if my network or LLM API fails when a focus block finishes?</strong></summary>

Your focus duration is safely recorded in SQLite as a `pending` settlement (preserving any already-generated questions and answers). Later, run `main.py --pending` and either `--retry <id>` once the API recovers or `--fallback <id>` to claim the configurable fallback credit (default 25%).
</details>

<details>
<summary><strong>Can I use Focus Bounty with desktop pets or widgets like Little Writer Desktop Companion?</strong></summary>

Yes! Add the widget's `.exe` name to `capture.ignore_overlay_processes` in `config.json` so Focus Bounty ignores the floating overlay during window occlusion checks while still protecting excluded privacy apps.
</details>

<details>
<summary><strong>Does it support macOS or Linux?</strong></summary>

Currently Focus Bounty targets **Windows 10/11** because foreground verification, DPI awareness, single-instance mutexes, and Chromium UI Automation use Win32 APIs.
</details>

---

## Project Structure

| File | Purpose |
|---|---|
| `main.py` | Tray & CLI entry point, polling loop, and settlement orchestration |
| `focus.py` | Focus block calculation and recall penalty logic |
| `aw_tracker.py` | ActivityWatch REST client and window / web / AFK overlap matching |
| `screen_capture.py` | Win32 foreground/UIA verification, `mss` capture, and Pillow JPEG compression |
| `llm_client.py` | OpenAI / Anthropic multimodal client, JSON validation, and text-only fallback |
| `ledger.py` | Local SQLite focus time, bounty balance, bonus, redemption, and overdraft ledger |
| `journal.py` | Optional Obsidian / Markdown daily review note appender |
| `ui_popup.py` | `tkinter` quiz/dialog windows and `pystray` system tray UI |
| `config.py`, `config.example.json` | Strict config validation and default template |
| `install_aw_autostart.ps1`, `launcher/aw_work_ledger.cs` | Native C# ActivityWatch module launcher and autostart installer |
| `requirements.txt` | Minimal Python dependencies (`mss`, `Pillow`, `pystray`) |

---

<div align="center">

If **Focus Bounty** helps you beat procrastination or build a healthier, privacy-first dopamine loop, consider giving this repo a ⭐ **Star** so more builders can discover it!

</div>
