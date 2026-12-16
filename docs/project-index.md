Local faster-whisper speech-to-text app with global hotkeys for Windows 10+ and macOS

Koli is a fork of `drajb/whisper-local` by Rohit Burani (repo `avibpers/whisper-local`). The Python package is `koli`, the command is `koli`, and settings live in `%APPDATA%\koli` (`~/.koli` on macOS).

- Start here: `state_manager.py` coordinates all components workflow
- Koli in the meeting (notes, answers, tasks while it runs; her own tile in Google Meet): `services/companion.py` runs `meeting/companion.py` and `meeting/guest.py` on Koli's own browser (`browser/`). Design: `docs/design/meet-participant.md`.
- Meeting mode: `services/meetings.py` composes the `meeting/` package (detect, session, capture, diarize, speakers, voices, transcribe, store); the panel is `ui/web/meeting.html`. Design: `docs/design/meeting-mode.md`. The Chrome extension for Google Meet is `chrome-extension/` (design: `docs/design/meet-extension.md`).
- The app window and floating bar: `ui/host.py` runs them, `ui/bridge.py` is everything the pages can call, and `ui/web/` holds the pages. See [App window and floating bar](#app-window-and-floating-bar).

## Component Architecture

| Component | File | Primary Responsibility | Key Technologies |
|-----------|------|----------------------|------------------|
| **Entry Point** | `main.py` | Component initialization, signal handling | logging, threading |
| **State Coordination** | `state_manager.py` | Component orchestration & workflow | threading, logging |
| **Audio Capture** | `audio_recorder.py` | Microphone recording & audio buffering; the microphone is kept by name and reopened after an unplug or a stalled stream (slowly during a long absence), back on yours when it returns; says when a microphone sends no sound | sounddevice, numpy |
| **Audio Feedback** | `audio_feedback.py` | Recording event sound notifications | playsound3 |
| **Speech Recognition** | `whisper_engine.py` | Audio transcription using AI; Silero skips silence (`whisper.vad_filter`); a hung or GPU-failed decode moves to a fresh CPU model and is retried; unloads when idle (`whisper.unload_after_minutes`) | faster-whisper |
| **Model Management** | `model_registry.py` | Whisper model registry & cache detection | faster-whisper |
| **Voice Activity Detection** | `voice_activity_detection.py` | Continuous VAD monitoring & silence detection | ten-vad, threading |
| **Clipboard Operations** | `clipboard_manager.py` + `platform/*/clipboard.py` | Text copying & auto-paste; the whole clipboard (images too) is saved and given back unless you copied meanwhile; reads the selection for Rephrase; send keys per app rule | pyperclip, ctypes SendInput (Win), Quartz (Mac) |
| **Hotkey Detection** | `hotkey_listener.py` | Global hotkey monitoring | global-hotkeys (Win), NSEvent (Mac) |
| **Configuration** | `config_manager.py` | YAML settings management & validation | ruamel.yaml |
| **System Integration** | `system_tray.py` | Tray icon; a short menu (Open, Pause, Profile, Recent, Quit) with the app window, the full menu with `--legacy-ui` | pystray, Pillow |
| **Instance Management** | `instance_manager.py` | Single instance enforcement | win32event (Win), fcntl (Mac) |
| **Voice Commands** | `voice_commands.py` | Trigger matching (with `other_triggers` in any language) & command execution | subprocess |
| **Agent Chat** | `agent/chat.py` + `ui/web/agent.html` | The conversation with the agent in a floating window: opens on what you say after "Anything else?" or when the AI takes a command, listens without the wake word to your voice only, closes after quiet (design: `docs/design/agent-chat.md`) | Preact, htm |
| **Agent Inbox** | `agent/inbox.py` | Runs spoken requests one at a time on a thread of their own, so Koli hears you while she works; a new message stops the running request and joins it when it had changed nothing yet (design: `docs/design/agent-chat.md`) | threading |
| **Wake Word** | `wake_word.py` | "Hey Koli" or your own recorded word starts a voice command: a tap on the mic cuts speech into bursts, Whisper checks the start, your wake voiceprint per microphone (design: `docs/design/wake-word.md`) | ten-vad, faster-whisper |
| **Platform Abstraction** | `platform/` | OS-specific implementations | pywin32 (Win), pyobjc (Mac) |
| **GPU Onboarding** | `onboarding.py` | GPU setup prompt & package installation | subprocess |
| **Hardware Detection** | `hardware_detection.py` | Platform GPU detection wrapper | - |
| **Terminal UI** | `terminal_ui.py` | Interactive terminal prompts | - |
| **Utilities** | `utils.py` | Common utility functions | - |
| **Diagnostics** | `doctor.py` | `--doctor` health checks across all subsystems | - |
| **Self-Test** | `selftest.py` | `--selftest` automated mic/model/transcribe/clipboard check | sounddevice |
| **Log Bundler** | `bundle_logs.py` | `--bundle-logs` redacted diagnostic zip for bug reports | zipfile, re |
| **Local API Server** | `local_server.py` | `--serve` OpenAI-compatible Whisper HTTP endpoint | http.server |
| **Settings GUI (legacy)** | `settings_ui.py` | Tkinter settings editor, used with `--legacy-ui` only | tkinter |
| **Transcript History** | `transcript_log.py` (+ `history_window.py`, legacy) | Journal of past transcriptions with what Whisper heard before clean-up; shown in the app's History screen (delete one, keep N days, try an empty recording again, transcribe an audio file); tells which language you write in a chat, for a weak language guess (design: `docs/design/chat-language.md`) | json, PyAV |
| **Hotkey Cheat Sheet (legacy)** | `cheat_sheet.py` | Tk window listing the hotkeys; the app shows them in Diagnostics | tkinter |
| **Window Launcher** | `window_launcher.py` | Opens Tk windows in a child process where Tk needs the main thread (macOS) | subprocess, json |
| **First-Run Welcome (legacy)** | `first_run.py` | Tk welcome window; the app window has its own welcome steps | tkinter |
| **Terminal Title** | `terminal_title.py` | Animated terminal tab title reflecting app state | - |
| **Level Overlay (legacy)** | `level_overlay.py` | Tk level pill, replaced by the floating bar (`ui/floating_bar.py`) | tkinter |
| **Fallback Window (legacy)** | `fallback_window.py` | Tk capture window when no text field is focused; the app shows the text on its Live screen | tkinter |
| **AI Providers** | `llm/` | One `complete(feature, messages)` for every AI feature: Ollama, LM Studio, ChatGPT (Codex) and SuperGrok subscriptions, Gemini / OpenRouter / OpenAI keys; routes with fallbacks, device-code logins, encrypted credentials; embeddings through Ollama for meeting search (design: `docs/design/ai-providers.md`) | urllib, DPAPI |
| **Google Drive** | `drive/` | One Google account signed in through the browser (a loopback catcher on port 52880, the pasted OAuth client kept encrypted); upload, download, list, folders, share links on Drive v3 for meeting files later (design: `docs/design/google-drive.md`) | urllib, http.server |
| **AI Actions** | `agent/` + `platform/*/files.py` | A voice command none of yours matches is done by the AI: a script over Koli's own actions only, checked (AST allow-list), rehearsed into a list of operations, reviewed where the code can't rate a step alone, approved by your spoken password when dangerous, replayed with undo; a request that worked is rated once and runs again with no AI call (`agent/known.py`); repeats become `script:` commands; works in your open apps step by step (`agent/app_steps.py`: a picture and the controls each round, one step, look again) through agent-desktop (`agent/desktop.py`), with every control it has: by number, or at a point of the picture (click, drag, draw on a canvas) with the mouse fallback on, remembering what worked per app, also as recipes with a blank for the changing text (`agent/app_memory.py`); how each app works is written once as skills (`agent/skills/`); a short request may be settled by a small local model alone, calls or a recipe, when `ai.reflex.model` is set (`agent/reflex.py`) (design: `docs/design/voice-agent.md`) | ast, llm, agent-desktop |
| **Practice** | `practice/` + `services/practice.py` | Teach Koli your voice: intake, texts written by the AI model or from built-in packs (`practice/texts.yaml`), reading with Whisper's two passes, word-by-word comparison (`align.py`), findings (`findings.py`) you approve (design: `docs/design/voice-practice.md`) | faster-whisper, llm |
| **Self-learning** | `learning/` + `services/learning.py` | Keeps each dictation's clip and what happened to it (opt-in), FLAC inside a disk cap with an eviction ladder, free signals (said again, after a drop); the night pass (`learning/night_pass.py`) has two bigger models hear the clips again while the PC is locked or idle and labels what they agree on; the Training screen is `ui/web/js/screens/training.js`. Later phases learn from the labels with no human involved (design: `docs/design/self-learning.md`) | PyAV |
| **Online Transcription** | `online_stt/` | Dictation (`whisper.online_model`) and meetings (`meeting.model`) sent to an OpenAI or Gemini speech-to-text model with the Settings › AI keys; VAD first, local Whisper on failure, wake word and commands always local (design: `docs/design/online-models.md`) | urllib, wave |
| **Usage & Cost** | `usage/` | The price list (`prices.yaml`, your own `prices.yaml` on top, dated changes) and the ledger of every transcription and AI call: cost per session, day and meeting in `usage.json`, published as `usage`; the Usage screen is `ui/web/js/screens/usage.js` | ruamel.yaml, json |
| **Learned Vocabulary** | `learned_vocabulary.py` | What practice taught Koli (`learned.json`): favored words, corrections and prompt terms per language, "how you speak" notes; read by the engine and post-processing on every dictation | json |
| **Secrets** | `platform/*/secrets.py` | Encrypts AI logins and keys (DPAPI on Windows; pass-through on macOS for now) | pywin32 |
| **Transforms** | `transforms.py` | Wispr-style AI text transforms with the Rewrite model | ruamel.yaml |
| **Dictionary** | `dictionary.py` | Hotword add/remove/list + add-word dialog | tkinter, ruamel.yaml |
| **Profiles** | `profiles.py` | Named settings on top of your global ones, which they never overwrite; one per dictation: the key you hold, else the app's, else the default (design: `docs/design/profiles.md`) | ruamel.yaml |
| **Per-App Rules** | `app_rules.py` | Foreground-app-specific behaviour overrides | ruamel.yaml |
| **Layered Defaults** | `defaults_merge.py` | Loads shipped defaults under the user's app_rules/commands/transforms/profiles, and migrates pre-0.21 full copies | ruamel.yaml |
| **Text Post-Process** | `text_postprocess.py` | Inline formatting, smart formatting, voice editing, corrections, near misses of your words, fillers by language, then the optional AI polish it is handed | re |
| **Smart Correction** | `smart_correction.py` | A small local model after Whisper, with the language, window, your last dictations there and your words: fixes misheard words and your English grammar (Polish mode), translates Hebrew to English (a profile's setting), scores whether the sentence makes sense; what you said and every changed word stay with the clip; never makes you wait for a load, a hard time limit, rewrites thrown away; dictation only (design: `docs/design/smart-correction.md`) | llm |
| **Word Snap** | `word_snap.py` | Near misses of your own words written your way ("Kubernetis" → "Kubernetes"): edit distance plus Soundex over spans of up to three words, after Handy | re |
| **Dictation Cleanup** | `dictation_cleanup.py` | Backtrack ("actually 3"), stutter removal, spoken lists, lowercase | re |
| **Snippets** | `snippets.py` | Spoken shortcuts expanded inline during dictation | re |
| **Styles** | `styles.py` | Named writing styles (formal/casual/very casual/verbatim), global or per app | - |
| **Hotkey Gestures** | `hotkey_gestures.py` | Double-tap-to-lock state machine for push-to-talk | threading |
| **Delayed Send** | `delayed_send.py` | Countdown before an auto-send presses Enter; cancels on Esc, typing, new dictation or window change | threading |
| **Auto-dictation** | `auto_dictation.py` | Starts listening when a text field gets focus; quiet cancel without speech, cancel on typing (design: `docs/design/auto-dictation.md`) | threading |
| **Only My Voice** | `voice_filter.py` | Learns your speaking level from hotkey dictations; drops much quieter speech (TV, others) per Whisper segment | numpy |
| **Whisper Mode** | `audio_gain.py` | Boosts quiet recordings before transcription | numpy |
| **Corrections** | `corrections.py` | Persist post-transcription replacements (history "Fix this everywhere") | ruamel.yaml |
| **System Audio** | `system_audio.py` | `--transcribe-system` loopback capture (experimental, opt-in) | soundcard |
| **Streaming** | `streaming_manager.py` + `streaming_recognizer.py` | The Local words engine's English partials, fed only while that engine runs | sherpa-onnx |
| **Dictation Bubble** | `live_session_flow.py` + `dictation_session.py` + `live_words.py` | Words while you speak: the bubble beside the text field shows your words; with Phrases or Cloud you click in, fix a word by voice or keyboard, and the text is written once at the end (Enter also sends). Engines off / local / phrases / cloud per Settings and app rule (design: `docs/design/dictation-bubble.md`) | faster-whisper, sherpa-onnx |
| **Cloud Speech** | `cloud_stt/` | OpenAI live transcription over a standard-library WebSocket (`ws.py`, `openai_live.py`) and Gemini one phrase at a time (`gemini_phrase.py`), with the keys from AI providers | stdlib ssl/socket, numpy |
| **Live Words Usage** | `live_words_usage.py` | Per day and engine: recordings, minutes, words, fixes, cloud tokens and cost from `live_words.prices`; the card in History & insights | json |
| **Noise Suppression** | `noise_suppression.py` | Optional spectral-gating noise reduction | noisereduce |
| **Stats** | `stats.py` | Usage stats, streaks, daily summary | json |
| **Audit Log** | `audit_log.py` | Optional append-only delivery audit trail | - |
| **Update Check** | `update_check.py` | Opt-in daily GitHub release check | urllib |
| **Uninstall** | `uninstall.py` | `--uninstall` removes settings/data/autostart, models opt-in | shutil |
| **Settings I/O** | `settings_io.py` | `--export-settings` / `--import-settings` | shutil |
| **Offline Models** | `model_transfer.py` | `--export-model` / `--import-model` for HF-blocked networks | shutil, ruamel.yaml |
| **Vocab Import** | `vocab_import.py` | `--import-vocab` hotword mining from a folder | - |
| **Setup Wizard** | `setup_wizard.py` | `--setup` interactive first-time configuration | - |
| **Autostart** | `autostart.py` | Opt-in launch-on-login (Windows Run key / macOS LaunchAgent) | winreg |
| **Console Welcome (legacy)** | `onboarding_tutorial.py` | First-launch console banner, skipped when the app window runs | - |
| **Whisper.cpp Backend** | `whisper_engine_cpp.py` | Opt-in `whisper_cpp` backend mirroring WhisperEngine's API | pywhispercpp |
| **Foreground App** | `platform/*/foreground.py` | Detects the active window/app for per-app rules | pywin32 / pyobjc |
| **Window Focus** | `platform/*/window_focus.py` | Presses a voice command's keys in a chosen app or an invisible "no app" window, then returns focus; lists open apps; "app Soul" brings up a window by its app or main name (Windows; macOS stub) | ctypes |
| **Input Watch** | `platform/*/input_watch.py` | Focus-change and typing hooks plus the UI Automation "is this a text field" probe for auto-dictation (Windows; macOS stub) | ctypes, comtypes |
| **Idle Time** | `platform/*/idle.py` | How long nobody has touched the PC and whether it runs on battery, for the night pass (Windows; macOS stub) | ctypes |
| **Session Lock** | `platform/*/session.py` | Whether the PC is locked, so the wake word stops listening (Windows; macOS stub) | ctypes |
| **Screenshots** | `platform/*/screenshots.py` | Opens the Windows snip overlay and reads the Snipping Tool's image off the clipboard for meeting screenshots (Windows; macOS stub) | ctypes, Pillow |
| **Call People** | `platform/*/call_people.py` | Who is in a Discord call and who is muted, read from Discord's window through UI Automation every 15 s while a Discord meeting runs; names the meeting and the far end of a 1:1 call (Windows; macOS stub) | comtypes |
| **Google Meet Extension** | `chrome-extension/` + `meeting/meet_feed.py` + `meeting/meet_link.py` | A Chrome extension reads Meet (joined/left, people, captions with names, from Meet's caption channel so a hidden tab keeps going, else the page) and posts it to 127.0.0.1:52881; the meeting starts and ends with you, speakers are named from Meet and teach their voiceprints for other apps, and captions can be the transcript (`meeting.google_meet`; design: `docs/design/meet-extension.md`) | MV3, http.server |
| **Drive Share Window** | `platform/*/drive_share.py` | Opens Drive for desktop's own Share window for a synced Google file, found on the drive letter it mounts for the account (Windows; macOS stub) | pywin32 shell |
| **Meeting in Google Docs** | `meeting/gdoc.py` + `drive/docs.py` | Saves a meeting to Drive as a Google Doc with Quick summary, Report and Transcript tabs in `Koli/Meetings/<name>/` | Docs API, Pillow |
| **Console Control** | `platform/windows/console.py` | Show/hide/own the console window (pyapp builds) | ctypes |
| **Meeting Mode** | `meeting/` + `services/meetings.py` | Detects calls (`detector.py`), runs the session with resume-or-new (`session.py`), captures loopback and mic (`capture.py`), splits each chunk by voice in a low-priority process of its own (`diarize.py`), labels speakers (`speakers.py`), remembers named voices across meetings (`voices.py`), transcribes on a low-priority worker (`transcriber.py`), keeps meeting files and screenshots (`store.py`; design: `docs/design/meeting-screenshots.md`); finds meetings by meaning and by words together and answers questions about all meetings ("Ask all meetings"): the pieces of a meeting (`pieces.py`), its vector index (`index.py`), the merge of words and meaning (`find.py`), the AI that plans, reads and answers (`ask.py`), and the service that keeps the indexes current (`services/meeting_search.py`; design: `docs/design/meeting-search.md`) | soundcard, pycaw, ten-vad, sherpa-onnx |
| **Koli in the Meeting** | `meeting/companion.py` + `services/companion.py` + `ui/web/js/meeting_companion.js` | While a meeting runs: short notes kept up to date by the AI (topic now, decisions, tasks, open questions), an answer you could give, a catch-up, the task being talked about, and cards when someone else asks a question (Active mode); in the call she answers on her tile and adds something on her own in a gap of the talk; tasks are saved in the meeting and reach the summary; the one view others may see (`public_view`) feeds her tile (design: `docs/design/meet-participant.md`) | llm, Preact |
| **Koli as a Meet Guest** | `meeting/guest.py` + `meeting/guest_board.js` | Koli joins a Google Meet call as her own participant from her own browser: person-like input (pasted input is refused), retries on refusal, a canvas board as her camera that takes the shape of her tile on your screen and becomes a prompter while she speaks, a raised hand when she speaks up, chat messages, hidden page to stay light; closed with the meeting | Chrome DevTools Protocol |
| **Koli's Browser** | `browser/` + `platform/*/child_jobs.py` | A pinned Chrome for Testing downloaded once into `<data>/browser/` (`install.py`), started with her own profile and tied to Koli's life by a Windows job object (`process.py`), driven over the DevTools Protocol on the standard-library WebSocket (`cdp.py`), with mouse and keyboard input that moves like a hand (`human.py`); check it without a meeting with `tools/guest_local_check.py` | urllib, zipfile, ctypes |
| **Meeting Summaries** | `meeting/summarize.py` + `meeting/summary_templates.py` | The AI writes each meeting's summary from a template (a Markdown file: YAML layout + the system prompt; built-ins in `meeting/templates/`, yours in `summary_templates/`), automatically when a meeting ends (the panel counts down with Cancel, has Stop, and a per-meeting off button) or by hand; drafts new templates from a description or past summaries; the Summary tab, PDF and Google Doc follow the template's blocks; the Chat tab asks the AI about a meeting and edits it (`meeting/chat.py`); a meeting saved to Drive keeps its doc updated (design: `docs/design/meeting-summary.md`) | llm, ruamel.yaml |
| **Audio Sessions / Browser Tabs** | `platform/*/audio_sessions.py`, `platform/*/browser_tabs.py` | Which apps have sound; which browser tabs are in a call (Windows; macOS stubs) | pycaw, comtypes |

## App window and floating bar

The default UI: a floating bar while the app is closed, and an app
window with Simple and Advanced modes. Settings apply the moment they change.
`--legacy-ui` brings back the Tk windows for one release.

| Component | File | Primary Responsibility | Key Technologies |
|-----------|------|----------------------|------------------|
| **UI Host** | `ui/host.py` | Creates both windows, pushes events to the pages, owns the main thread while the UI runs | pywebview (WebView2) |
| **Bridge** | `ui/bridge.py` | Every call a page can make; answers `{ok, data}` or `{ok: false, error}` | - |
| **Event Bus** | `ui/events.py` | Publish/subscribe for state, levels, pipeline stages, tasks, settings, logs | threading |
| **Log Stream** | `ui/log_stream.py` | Ring buffer of log records for the Live console | logging |
| **Background Tasks** | `ui/tasks.py` | Model downloads, engine and microphone swaps, GPU install, with progress | threading |
| **Floating Bar** | `ui/floating_bar.py` | The level-overlay interface, drawn by `web/bar.html`; where the bubble goes (positions, dragged spot, followed text field) | - |
| **Instance Channel** | `ui/instance_ipc.py` | A second launch opens the running window; `--quit` asks it to quit | multiprocessing.connection |
| **Window Helpers** | `ui/win32.py` | No-focus bar, rounded corners, dark title bar, DPI, work area (Windows) | ctypes |
| **Settings Schema** | `settings/schema.py` | Label, help, control, section and apply mode for every setting | - |
| **Settings Service** | `settings/service.py` | Validate, save, apply, undo; watches the settings file for hand edits | threading |
| **Appliers** | `settings/appliers.py` | Applies each change live, on the next recording, or by a background swap | - |
| **Simple Mode** | `settings/simple_mode.py` | Plain-language answers to and from settings | - |
| **Services** | `services/*.py` | Models, history, insights, vocabulary, commands, rules and profiles, diagnostics, system | - |
| **Web pages** | `ui/web/` | `index.html` (app window), `bar.html` (floating bar); Preact + htm, no build step | Preact, htm |
| **Summary Templates screen** | `ui/web/js/screens/templates.js` | Meetings › Summary templates: list, default, edit the file, duplicate, delete, and New template (describe it, from past summaries, copy) | Preact, htm |
| **Ask pane** | `ui/web/js/screens/meetings_ask.js` | Meetings › Ask all meetings: the conversation with the AI about every meeting, answers with numbered links that open a meeting at that second, Clear | Preact, htm |
| **Meeting Panel** | `ui/web/meeting.html` + `js/meeting.js` | The dark panel with the live transcript, hidden from screen sharing by `ui/win32.py`; the Meetings screen is `js/screens/meetings.js` | Preact, htm |

Run `index.html?mock=1` from a static server to work on the pages in a
browser; `tools/make_mock_data.py` refreshes the mock's data from the defaults.

## Project Structure

```
koli/
├── run-koli.py               # Development wrapper script
├── koli.cmd                  # Double-click launcher (uses .venv)
├── pyproject.toml                     # Dependencies & PyPI config
├── CLAUDE.md                          # Claude AI project instructions
├── README.md                          # Project documentation
├── CHANGELOG.md                       # Version history and changes
│
├── src/
│   └── koli/                   # Python package
│       ├── __init__.py                # Package initialization
│       ├── main.py                    # Main application entry point
│       ├── config.defaults.yaml       # Default configuration template
│       ├── commands.defaults.yaml     # Default voice commands template
│       ├── assets/                    # Application assets
│       │   ├── sounds/                # Audio feedback sounds
│       ├── platform/                  # Platform abstraction layer
│       │   ├── __init__.py            # Platform detection & import routing
│       │   └── {macos,windows}/       # Platform-specific implementations
│       │       ├── assets/            # Platform-specific assets
│       │       ├── app.py             # Thread requirements, getch()
│       │       ├── hotkeys.py         # Hotkey detection
│       │       ├── icons.py           # Tray icons
│       │       ├── instance_lock.py   # Instance control
│       │       ├── keyboard.py        # Key simulation
│       │       ├── paths.py           # Path management
│       │       ├── gpu.py              # GPU detection (Windows)
│       │       └── permissions.py     # Permission management
│       ├── audio_feedback.py          # Audio feedback for recording events
│       ├── audio_recorder.py          # Sounddevice audio capture
│       ├── clipboard_manager.py       # Clipboard & auto-paste operations
│       ├── config_manager.py          # YAML configuration management
│       ├── hotkey_listener.py         # Global hotkey detection
│       ├── instance_manager.py        # Single instance enforcement
│       ├── model_registry.py          # Whisper model registry & caching
│       ├── onboarding.py              # GPU setup prompt & installation
│       ├── state_manager.py           # Component coordination & workflow
│       ├── system_tray.py             # System tray icon & menu
│       ├── utils.py                   # Common utility functions
│       ├── voice_activity_detection.py # Voice activity detection
│       ├── voice_commands.py          # Voice command matching & execution
│       ├── wake_word.py               # Wake word: "Hey Koli" / your own word starts a command
│       ├── hardware_detection.py       # Platform GPU detection wrapper
│       ├── terminal_ui.py             # Interactive terminal prompts
│       ├── whisper_engine.py          # Faster-whisper transcription
│
├── docs/                              # Project documentation
│   ├── project-index.md
│   ├── voice-commands.md              # Voice commands user guide
│   ├── design/                        # Design docs
│   ├── plans/                         # Planning docs
│   ├── research/                      # Research docs
│   ├── roadmap/                       # Feature roadmap & user stories
│   │   ├── roadmap.md                 # Active feature roadmap
│   │   └── completed.md               # Completed user stories
│   └── ...
│
├── .temp/                             # Temporary working files (gitignored)
└── pyapp-build/                       # pyapp build script and config
```

---

*Last Updated: 2026-10-11 | Project Status: Active Development*