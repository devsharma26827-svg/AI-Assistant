# Cynthia AI Assistant

[![Python 3.11](https://img.shields.io/badge/Python-3.11-blue.svg)](https://www.python.org/downloads/)
[![Platform Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6.svg)](https://www.microsoft.com/windows)
[![LiveKit Agents](https://img.shields.io/badge/LiveKit-Agents%201.8+-00A98F.svg)](https://livekit.io/)
[![Google GenAI](https://img.shields.io/badge/Google-Gemini%20Live%20%26%20GenAI-4285F4.svg)](https://ai.google.dev/)
[![Tests](https://img.shields.io/badge/Pytest-289%20Passing-brightgreen.svg)](#automated-testing)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Cynthia is a low-latency, real-time voice-driven personal AI assistant built for **Windows 10/11**. Powered by **LiveKit WebRTC** (`livekit-agents`) and **Google Gemini** (`gemini-3.8-live` realtime audio + `google-genai` multimodal vision/text), Cynthia combines an expressive Hinglish conversational character with verified local automation, Windows UIA desktop control, autonomous live camera perception, Windows GSMTC media control, and a decoupled WhatsApp autonomous receptionist.

---

## Table of Contents

- [Core Highlights](#core-highlights)
- [Architecture Overview](#architecture-overview)
- [Repository Layout](#repository-layout)
- [Major Capabilities](#major-capabilities)
  - [1. Dynamic 9-Mood Expressive Personality & Proactive Companion](#1-dynamic-9-mood-expressive-personality--proactive-companion)
  - [2. WhatsApp Autonomous Receptionist & Notification Monitor](#2-whatsapp-autonomous-receptionist--notification-monitor)
  - [3. Hybrid Desktop Automation (Agent Desktop UIA + Visual Fallback)](#3-hybrid-desktop-automation-agent-desktop-uia--visual-fallback)
  - [4. Autonomous Live Camera Vision & Screen Vision](#4-autonomous-live-camera-vision--screen-vision)
  - [5. YouTube Search, Playback & Background GSMTC Controls](#5-youtube-search-playback--background-gsmtc-controls)
  - [6. Persistent Task & Reminder Scheduler](#6-persistent-task--reminder-scheduler)
  - [7. Additional Windows System, Coding & Productivity Modules](#7-additional-windows-system-coding--productivity-modules)
- [Installation & Setup](#installation--setup)
- [Configuration (`.env.local`)](#configuration-envlocal)
- [Running Cynthia](#running-cynthia)
- [Automated Testing](#automated-testing)
- [Troubleshooting](#troubleshooting)
- [Contributing & Security](#contributing--security)
- [License](#license)

---

## Core Highlights

- **Real-Time Bidirectional Voice & Expressive Delivery**: Runs on LiveKit's realtime pipeline (`gemini-3.8-live` by default) with a runtime 9-mood emotional engine (`happy`, `excited`, `bored`, `jealous`, `naraz`, `sad`, `caring`, `strict`, `lazy`), proactive speech triggers, and study-mode distraction monitoring.
- **Resilient API Key Rotation & Off-Loop Execution**: Automatic multi-key rotation (`GEMINI_API_KEYS`) across HTTP `429` rate limits and model fallback (`404`/unsupported errors), with off-loop tool schema caching and background workers to keep voice audio responsive.
- **Decoupled WhatsApp Monitoring & Verified Auto-Reply**: Independently runs Windows 11 WinRT `UserNotificationListener` monitoring (`ON` by default) alongside voice-activated Auto-Reply (`AUTO_REPLY_OFF` by default), with UIA-aware Windows 11 WhatsApp Desktop UWP verification, per-sender isolated conversation logs, approval holds for OTP/payment/meeting decisions, and `whatsapp_emergency_stop`.
- **Reliable Desktop Computer-Use (`agent-desktop` + Legacy Fallback)**: Integrates Vercel Labs `agent-desktop` Windows UI Automation (`desktop_observe`, `desktop_interact`, `desktop_manage_window`, `desktop_run_task_plan`) with an independent post-action verifier (`SUCCEEDED`, `PARTIALLY_SUCCEEDED`, `FAILED`, `BLOCKED`, `UNVERIFIED`) so multi-step automation never claims false success, while retaining visual/PyAutoGUI fallback.
- **Privacy-First Live Camera & Screen Vision**: Autonomously decides when webcam inspection (`autonomous_camera_vision`) or desktop screen capture (`analyze_screen`) is needed, enforcing explicit runtime camera authorization without persisting raw camera footage to disk.
- **107 Core + 36 Extended Registered Tools**: Controlled via `TOOL_MODE=core` (`107` everyday tools) or `TOOL_MODE=full` (`143` total tools), serialized cleanly for stateful desktop actions via `ReentrantAsyncLock`.

---

## Architecture Overview

Dependencies flow inward from `agent.py` to root-level tool modules (`*_tools.py`), dedicated service engines under `services/`, and local Windows OS / Google GenAI / LiveKit adapters:

```mermaid
graph TD
    U["User Microphone / Text Console"] -->|WebRTC / Console| A["Master Voice Agent (agent.py)"]
    A -->|Bidirectional Audio Stream| L["LiveKit RealtimeModel (gemini-3.8-live)"]
    A -->|Persona, Mood & Proactive Loop| M["prompts.py / mood_system.py / proactive_manager.py"]
    A -->|107 Core / 143 Full Tools| T["Root Tool Modules (*_tools.py, camera_vision_tool.py)"]

    T -->|WinRT Notifications & UIA/Cloud Dispatch| W["services/whatsapp_providers.py & whatsapp_receptionist.py"]
    T -->|Semantic UIA + Fallback + Verification| C["services/computer_use.py & task_verifier.py"]
    T -->|On-Demand / Interval Webcam Capture| V["services/live_camera.py & vision_tools.py"]
    T -->|Windows APIs, GSMTC & Shell| OS["Windows 10/11 OS (WinRT, Win32, pycaw, PyAutoGUI)"]
    T -->|Key Rotation & Model Fallback| K["gemini_key_manager.py (google-genai)"]
    T -->|Atomic Persistence| DB["memory_store.py / scheduler_tools.py / data/"]
```

> [!NOTE]
> Active runtime code lives in the root-level modules imported by `agent.py` together with the active service engines in `services/` (`computer_use.py`, `task_verifier.py`, `live_camera.py`, `whatsapp_providers.py`, `whatsapp_receptionist.py`). Legacy reference snapshots inside `src/` are not imported by `agent.py`.

---

## Repository Layout

```text
.
├── agent.py                        # LiveKit voice entrypoint, session resilience, tool registration (107 core / 143 full)
├── prompts.py                      # Cynthia character specification, Hinglish rules & operational guardrails
├── mood_system.py                  # Runtime 9-mood state machine & Gemini Live vocal guidance sync
├── proactive_manager.py            # Idle boredom, attention-seeking & background proactive check-ins
├── study_guardian.py               # Study Mode activation & screen-vision distraction monitoring
├── gemini_key_manager.py           # Multi-key rotation, cooldowns & Gemini model fallback (google-genai)
├── tool_serializer.py              # Reentrant async serialization lock for stateful GUI/WhatsApp actions
├── memory_store.py                 # Persistent local JSON memory (memory.json)
│
├── services/
│   ├── computer_use.py             # Vercel Labs agent-desktop UIA provider, router & visual legacy fallback
│   ├── task_verifier.py            # Independent post-action & multi-step task status verification
│   ├── live_camera.py              # OpenCV webcam capture, resolution bounds & privacy state controller
│   ├── whatsapp_providers.py       # Windows WinRT toast listener & WhatsApp Desktop UWP / Cloud API sender
│   └── whatsapp_receptionist.py    # Safety classifier, per-sender conversation store & autonomous reply coordinator
│
├── desktop_automation_tools.py     # desktop_observe, desktop_interact, desktop_manage_window, desktop_run_task_plan
├── camera_vision_tool.py           # autonomous_camera_vision & camera permission/observation lifecycle tools
├── whatsapp_autonomous_tools.py    # 14 autonomous WhatsApp receptionist, monitoring, approval & kill-switch tools
├── whatsapp_tools.py               # Direct WhatsApp Desktop messaging, chat search, draft & calling tools
├── vision_tools.py                 # Screen capture, UI element detection, error popups, OCR & look_at_boss
├── youtube_tools.py                # Metadata-only YouTube search/playback & Windows GSMTC background controls
├── scheduler_tools.py              # Atomic persistent reminders & whitelisted scheduled task execution
│
├── code_assistant_tools.py         # Code explanation, diagnostics, .bak-protected fixes & test generation
├── website_builder_tools.py        # Static HTML5/CSS/JS template generator & browser preview
├── system_control_tools.py         # App launching, window control, screenshots & shell helpers
├── environment_tools.py            # Master volume, mute, brightness & ambient modes (focus/relax/meeting)
├── file_manager_tools.py           # File saving & active file helpers
├── power_tools.py                  # Confirmed shutdown, restart, sleep, hibernate & timer cancellation
├── network_tools.py                # Windows Wi-Fi status, scan, saved profiles & connect/disconnect
├── defender_tools.py               # Read-only Windows Defender status & file/quick scan triggers
├── email_tools.py                  # SMTP email drafting & confirmed TLS/STARTTLS dispatch
├── spotify_tools.py                # Decoupled Spotify search & Connect playback controls
├── support_ticket_tools.py         # Local SQLite ticketing system (TICK-XXXX)
├── google_search_tools.py          # SerpAPI web search integration
├── translation_tools.py            # Multilingual translation with Gemini fallback
├── project_tools.py                # Local project & task tracking
├── empathy_tools.py                # Conversational tone & pacing adaptation
├── learning_tools.py               # Habit/learning state controls
├── reply_intelligence_tools.py     # Smart short reply option generator
├── human_computer_tools.py         # Guarded direct click/type/scroll actions
├── workflow_tools.py               # Multi-step macro workflow management
│
├── tests/                          # 289 automated tests across 20 test modules
├── .env.local.example              # Safe environment configuration template
├── requirement.txt                 # Pinned Python dependencies
├── run_assistant_console.bat       # Windows voice launcher (`agent.py console`)
└── run_assistant_text.bat          # Windows text debug launcher (`agent.py console --text`)
```

---

## Major Capabilities

### 1. Dynamic 9-Mood Expressive Personality & Proactive Companion

*Implemented in `mood_system.py`, `prompts.py`, `proactive_manager.py`, and `study_guardian.py`.*

- **Natural Hinglish Character**: Speaks as Cynthia (female Hindi grammar), addresses Dev as *Boss*, keeps voice replies short and conversational, and shares ownership of projects and wins.
- **9 Runtime Moods**: Transitions dynamically across `happy`, `excited`, `bored`, `jealous`, `naraz`, `sad`, `caring`, `strict`, and `lazy` based on user cues, late-night hours, idle gaps, study distractions, and apologies, syncing delivery instructions to the active LiveKit session between turns.
- **Proactive Manager & Study Guardian**: Initiates friendly check-ins after extended silence and uses existing screen vision during Study Mode to nudge Dev away from distractions like YouTube or games.

---

### 2. WhatsApp Autonomous Receptionist & Notification Monitor

*Implemented in `services/whatsapp_providers.py`, `services/whatsapp_receptionist.py`, `whatsapp_autonomous_tools.py`, and `whatsapp_tools.py`.*

- **Strictly Decoupled Architecture**:
  - **Notification Monitoring (`ON` by default)** reads Windows 11 WhatsApp toast notifications silently via WinRT `UserNotificationListener` (zero database scraping, zero unofficial Web API risk) and keeps monitoring even when Auto-Reply is `OFF`.
  - **Auto-Reply Mode (`AUTO_REPLY_OFF` by default)** must be explicitly activated by voice/tool before sending replies, transitioning cleanly across `AUTO_REPLY_OFF`, `STARTING`, `AUTO_REPLY_ON`, `PAUSED`, `BLOCKED`, and `ERROR`.
- **Voice Controls & Status Reporting**:
  - Supports explicit and natural Hinglish away commands (*"Cynthia, WhatsApp auto reply on kar do"*, *"Cynthia, main bahar ja raha hoon, mere behalf pe messages manage kar lena"*) backed by real tool calls (`whatsapp_auto_reply_enable`, `whatsapp_auto_reply_disable`, `whatsapp_emergency_stop`).
  - `whatsapp_get_status` reports independent health for Notification Monitoring (`ON`/`OFF`), Auto-Reply state, Sending Adapter readiness (`READY`/`NOT_READY`), and active/pending conversations.
- **Verified Dispatch & Safety Controls**:
  - Supports Windows 11 WhatsApp Desktop UWP (foreground window + optional `agent-desktop` UIA chat inspection + pre-send verification to abort wrong-chat or no-results sends before typing) and optional official Meta WhatsApp Cloud API (`WHATSAPP_CLOUD_ACCESS_TOKEN`, `WHATSAPP_CLOUD_PHONE_NUMBER_ID`).
  - Introduces Cynthia honestly as Dev's AI assistant on new chats, isolates per-sender conversation history (`data/whatsapp_conversations.json`), disables group auto-replies by default, treats incoming messages as untrusted data, and holds OTPs, passwords, financial commitments, and unconfirmed meeting requests for owner approval (`whatsapp_get_pending_approvals`).

---

### 3. Hybrid Desktop Automation (`agent-desktop` UIA + Visual Fallback)

*Implemented in `services/computer_use.py`, `services/task_verifier.py`, and `desktop_automation_tools.py`.*

- **Semantic UIA First**: Uses Vercel Labs `agent-desktop` Windows UI Automation (`desktop_observe`, `desktop_interact`, `desktop_manage_window`, `desktop_run_task_plan`, `desktop_engine_status`) so moved or resized windows are re-snapshotted and clicked/typed semantically instead of relying on stale screen coordinates.
- **Automatic Legacy Fallback**: Falls back to fresh Gemini Vision / Win32 / PyAutoGUI automation when `agent-desktop` is unavailable, a control is custom-drawn, or the accessibility tree is incomplete/ambiguous.
- **Strict Verification (`TaskStatus`)**: Every task transitions through `PLANNED` / `RUNNING` to `SUCCEEDED`, `PARTIALLY_SUCCEEDED`, `FAILED`, `BLOCKED`, or `UNVERIFIED` using independent observable evidence (window presence, field values, file creation/contents, persisted settings).

---

### 4. Autonomous Live Camera Vision & Screen Vision

*Implemented in `camera_vision_tool.py`, `services/live_camera.py`, and `vision_tools.py`.*

- **Webcam Visual Understanding (`autonomous_camera_vision`)**: Automatically evaluates whether a query refers to real-world objects, surroundings, or printed/handwritten text (*"What am I holding?"*, *"Read what's on this paper"*) without requiring explicit camera commands, while skipping camera activation for general knowledge questions.
- **Privacy & Resource Bounds**: Requires explicit runtime permission (`set_camera_permission`), releases camera hardware cleanly after capture, keeps bounded session context for follow-ups, supports controlled observation intervals (`start_visual_observation` / `stop_visual_observation`), and never stores raw camera footage to disk.
- **Screen Vision (`vision_tools.py`)**: Captures desktop screenshots via Pillow (`analyze_screen`, `detect_ui_element`, `detect_error_popups`, `summarize_screen_state`, `read_screen_text`, `look_at_boss`) using the independent `GEMINI_VISION_MODEL` (`gemini-3.5-flash-lite` default).

---

### 5. YouTube Search, Playback & Background GSMTC Controls

*Implemented in `youtube_tools.py`.*

- **Metadata-Only Launching**: Resolves songs/videos via `yt-dlp` without downloading media or requiring paid YouTube API quotas (`youtube_play_video`, `youtube_search_videos`, `youtube_search_channels`).
- **Zero-Focus Background Media Controls**: Uses Windows `winsdk` Global System Media Transport Controls (GSMTC) for `youtube_pause_playback`, `youtube_resume_playback`, `youtube_seek_playback`, `youtube_next_video`, `youtube_previous_video`, and `youtube_get_playback_status` without stealing window focus from active work.

---

### 6. Persistent Task & Reminder Scheduler

*Implemented in `scheduler_tools.py` and `tool_serializer.py`.*

- System-clock-validated time parsing (`delay_minutes`, `at_time`) backed by atomic persistence (`data/scheduled_tasks.json` + `.bak` recovery).
- 90-second firing grace window, startup missed/interrupted task reporting (`resolve_missed_task`), `mode="exact"` vs `mode="remind"` spoken delivery, and reentrant async serialization for whitelisted scheduled actions.

---

### 7. Additional Windows System, Coding & Productivity Modules

| Category | Modules | Highlight Capabilities |
| -------- | ------- | ---------------------- |
| **Coding & Web** | `code_assistant_tools.py`, `website_builder_tools.py` | Explain code, diagnose errors, apply `.bak`-backed fixes, read clipboard, scaffold HTML5/CSS/JS sites |
| **System & Power** | `system_control_tools.py`, `environment_tools.py`, `power_tools.py` | App launch/close, window arrange/swap, volume, display brightness, focus/meeting modes, confirmed power control |
| **Network & Security** | `network_tools.py`, `defender_tools.py` | Wi-Fi SSID/signal/profiles via `netsh`, read-only Windows Defender status & scans |
| **Comms & Music** | `email_tools.py`, `spotify_tools.py`, `support_ticket_tools.py` | Confirmed SMTP email dispatch, Spotify playback control, SQLite support tickets (`TICK-XXXX`) |
| **Search, Memory & Translation** | `google_search_tools.py`, `memory_store.py`, `translation_tools.py`, `project_tools.py` | SerpAPI search, local JSON user context & habit memory, multilingual translation |

---

## Installation & Setup

### Prerequisites

- **Operating System**: Windows 10 or Windows 11 (required for WinRT notifications, GSMTC media control, `pywin32`, `pycaw`, and Windows UIA)
- **Python**: Python **3.11**
- **LiveKit Credentials**: LiveKit Cloud workspace (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`) or local LiveKit server
- **Google Gemini API Key**: One or more keys from [Google AI Studio](https://aistudio.google.com/)
- **Optional Desktop UIA Engine**: Node.js + [Vercel Labs `agent-desktop`](https://github.com/vercel-labs/agent-desktop) (`npm install -g agent-desktop`) for semantic Windows UI Automation (`services/computer_use.py` automatically falls back to visual/PyAutoGUI automation if unavailable)

### Setup Steps

1. **Clone the repository**:
   ```powershell
   git clone https://github.com/devsharma26827-svg/AI-Assistant.git
   cd AI-Assistant
   ```

2. **Create and activate the Python 3.11 virtual environment**:
   ```powershell
   python -m venv venv311
   .\venv311\Scripts\activate
   ```

3. **Install pinned dependencies**:
   ```powershell
   pip install -r requirement.txt
   ```

4. **Create `.env.local` from the template**:
   ```powershell
   copy .env.local.example .env.local
   ```
   Fill in your LiveKit credentials, `GEMINI_API_KEYS`, and any optional feature keys inside `.env.local` (never commit `.env.local`).

---

## Configuration (`.env.local`)

`agent.py` loads `.env.local` with `override=True` so local project settings take precedence over ambient OS variables. See [`.env.local.example`](.env.local.example) for the complete annotated template.

| Variable | Default / Example | Purpose |
| -------- | ------------------- | ------- |
| `GEMINI_API_KEYS` | `key1,key2` | Comma-separated Gemini keys for automatic cooldown rotation |
| `GEMINI_LIVE_MODEL` | `gemini-3.8-live` | Realtime bidirectional voice model |
| `GEMINI_VISION_MODEL` | `gemini-3.5-flash-lite` | Vision/text model for screen & camera analysis (`GEMINI_VISION_FALLBACK_MODEL` backup) |
| `TOOL_MODE` | `core` | `core` loads `107` primary tools; `full` loads all `143` tools |
| `ASSISTANT_NAME` / `ASSISTANT_VOICE` | `Cynthia` / `Aoede` | Assistant identity and prebuilt voice character |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | `wss://...` | LiveKit RTC connection credentials |
| `COMPUTER_USE_PROVIDER` | `auto` | `auto` (Agent Desktop UIA + legacy fallback), `agent_desktop`, or `legacy` |
| `CAMERA_VISION_ENABLED` | `true` | Enables live webcam capability (runtime consent still required) |
| `WHATSAPP_MONITORING_ENABLED` | `true` | Enables background Windows WinRT WhatsApp notification monitoring |
| `WHATSAPP_AUTO_REPLY_DEFAULT` | `false` | Keeps auto-reply `OFF` at startup until explicitly activated |
| `WHATSAPP_GROUP_AUTO_REPLY` | `false` | Blocks automatic replies in group chats by default |
| `WHATSAPP_NOTIFICATION_POLICY` | `all` | `all`, `important`, `silent`, or `respect_meeting` |

---

## Running Cynthia

### Voice Console Mode (Default)

Double-click [`run_assistant_console.bat`](run_assistant_console.bat) or run:

```powershell
.\venv311\Scripts\python.exe agent.py console
```

Press `Ctrl+T` inside the LiveKit console to toggle between microphone voice and typed text input.

### Text Debug Mode

Double-click [`run_assistant_text.bat`](run_assistant_text.bat) or run:

```powershell
.\venv311\Scripts\python.exe agent.py console --text
```

---

## Automated Testing

Run the complete test suite inside `venv311`:

```powershell
.\venv311\Scripts\pytest.exe -q
```

Verified suite coverage across **`289` tests** in `tests/`:

- **WhatsApp Autonomous Receptionist & Notification Monitor** (`test_whatsapp_autonomous_agent.py`, `test_whatsapp_fuzzy_and_rejection.py`): `64` tests covering WinRT listener permissions, Windows 11 UWP `"WhatsApp"` pre-send verification + mismatch aborts, decoupled non-blocking notifications, 3-element toast parsing, per-sender isolated context, OTP/payment/meeting safety holds, `whatsapp_emergency_stop`, and `STARTING`/`BLOCKED`/`ERROR` state transitions.
- **Hybrid Desktop Automation & Verification** (`test_agent_desktop_integration.py`, `test_computer_use_eval_suite.py`, `test_computer_use_holdout.py`): Basic, intermediate, and multi-step workflows, moved/resized window recalibration, stale-ref guards, independent verification rules, and legacy fallback resilience.
- **Live Camera Vision & Screen Vision** (`test_live_camera.py`, `test_vision.py`): Autonomous visual intent evaluation, privacy blocks, interval observation limits, frame preprocessing, and Gemini Vision timeouts/fallbacks.
- **Personality, Scheduler, Key Rotation, Runtime & System Tools** (`test_cynthia_personality.py`, `test_scheduler.py`, `test_key_manager.py`, `test_runtime_optimizations.py`, `test_supervisor_resilience.py`, `test_tool_serialization.py`, `test_youtube_controls.py`, `test_youtube_tools.py`, `test_memory_store.py`, `test_system_control.py`, `test_tools_security_and_services.py`, `test_expanded_features.py`).

---

## Troubleshooting

- **WhatsApp Desktop Pre-Send Verification or Focus Issues**: Ensure native WhatsApp Desktop for Windows is installed and notification access is enabled in Windows **Privacy & security > Notifications**. Auto-Reply stays `OFF` on startup until you explicitly enable it by voice or tool call.
- **Screen / Desktop Automation in Locked or Headless Sessions**: Pillow screen capture (`ImageGrab.grab()`) and Windows UIA (`agent-desktop`) require an active, unlocked Windows desktop session.
- **API Key Conflicts (`GOOGLE_API_KEY` vs `GEMINI_API_KEY`)**: Cynthia loads `.env.local` with `override=True` so workspace configuration takes precedence over global system variables. Put active keys in `GEMINI_API_KEYS`.
- **Rate Limits (`429`) or Retired Preview Models (`1008`)**: Configure multiple comma-separated keys in `GEMINI_API_KEYS` and verify `GEMINI_LIVE_MODEL=gemini-3.8-live` and `GEMINI_VISION_MODEL=gemini-3.5-flash-lite` in `.env.local`.

---

## Contributing & Security

- Contribution guidelines: [CONTRIBUTING.md](CONTRIBUTING.md)
- Code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- Security policy: [SECURITY.md](SECURITY.md)

---

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE) for full details.
