#!/usr/bin/env python3
# main.py
# Entry point invoked by the `koli` console script (see
# pyproject.toml [project.scripts]). Responsible for:
#   1. CLI argument parsing — every --flag dispatches to a module
#   2. Logging + crash handler setup
#   3. Single-instance enforcement (mutex / PID file)
#   4. Wiring all the components together (audio, whisper, hotkeys, tray)
#   5. Driving the platform event loop until shutdown
#
# Most --flags short-circuit and exit before the heavy app is even constructed,
# so utility commands like --version, --doctor, --settings stay fast.

import os as _os
# Number graphics cards the way nvidia-smi does (by PCI bus), so the card the
# user picks in Settings is the card CUDA uses. Must be set before CUDA starts.
_os.environ.setdefault('CUDA_DEVICE_ORDER', 'PCI_BUS_ID')
# Koli picks its own card (Settings › Graphics card, numbered as nvidia-smi
# lists them). A CUDA_VISIBLE_DEVICES left in Windows' environment by another
# tool hides the other cards from CUDA, so picking card 1 failed with "invalid
# device ordinal" while the menu still listed it (2026-11-29: the variable
# named only the RTX 5090). Koli and the processes it starts see every card.
_os.environ.pop('CUDA_VISIBLE_DEVICES', None)

from .utils import setup_nvidia_dll_path, setup_portaudio_path
# PortAudio DLLs ship inside the package on Windows; this prepends the right
# directory to PATH *before* sounddevice tries to load them.
setup_portaudio_path()
# Same idea for the CUDA libraries GPU onboarding pip-installs: ctranslate2
# can't find them on its own, and a CUDA model without them hangs (issue #15).
setup_nvidia_dll_path()

import argparse
import logging
import os
import signal
import sys
import threading

from .platform import app, permissions, console, instance_lock
from .config_manager import ConfigManager
from .audio_recorder import AudioRecorder
from .hotkey_listener import HotkeyListener
from .whisper_engine import WhisperEngine
from .voice_activity_detection import VadManager
from .clipboard_manager import ClipboardManager
from .delayed_send import DelayedSend
from .state_manager import StateManager
from .system_tray import SystemTray
from .audio_feedback import AudioFeedback
from .terminal_title import TerminalTitle
from .instance_manager import cleanup_pid_file, guard_against_multiple_instances
from .model_registry import ModelRegistry
from .streaming_manager import StreamingManager
from .voice_commands import VoiceCommandManager
from .hardware_detection import detect_and_print as detect_hardware
from .onboarding import check_gpu
from .utils import get_user_app_data_path, get_version

def setup_logging(config_manager: ConfigManager):
    log_config = config_manager.get_logging_config()
    
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)  # Set to lowest level, handlers will filter
    
    root_logger.handlers.clear()
    
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    
    if log_config['file']['enabled']:
        from logging.handlers import RotatingFileHandler
        koli_dir = get_user_app_data_path()
        log_file_path = os.path.join(koli_dir, log_config['file']['filename'])
        file_handler = RotatingFileHandler(
            log_file_path, maxBytes=5_000_000, backupCount=3, encoding='utf-8'
        )
        file_handler.setLevel(getattr(logging, log_config['level']))
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)
    
    if log_config['console']['enabled']:
        console_handler = logging.StreamHandler()
        console_level = log_config['console'].get('level', 'WARNING')
        console_handler.setLevel(getattr(logging, console_level))
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)

    # The app window's Live console. Re-attached on every call because the
    # handlers were cleared above (settings can re-run this at any time). It
    # follows the file log's level so the window shows what app.log records.
    from .ui import log_stream
    stream = log_stream.install()
    stream.setLevel(getattr(logging, log_config.get('level', 'INFO')))

def setup_exception_handler():
    def exception_handler(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return

        logging.getLogger().error(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
        )
        _write_crash_report(exc_type, exc_value, exc_traceback)

    sys.excepthook = exception_handler

    # An exception on a worker thread (audio, VAD, hotkeys, UI, hooks) never
    # reaches sys.excepthook; without this it only prints to a console nobody
    # is watching. It does not stop the app, so it is logged and reported.
    def thread_exception_handler(args):
        if args.exc_type is SystemExit:
            return
        thread_name = getattr(args.thread, 'name', '?')
        logging.getLogger().error(
            f"Uncaught exception on thread {thread_name}",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
        )
        _write_crash_report(args.exc_type, args.exc_value, args.exc_traceback, thread_name=thread_name)

    threading.excepthook = thread_exception_handler
    _enable_fault_handler()


# A native crash (access violation, abort from a C++ exception in a library)
# kills the process without a Python traceback. faulthandler writes every
# thread's Python stack at the moment of the fault to crashes/faults.log, so
# the log names which Python call was running inside the library.
def _enable_fault_handler():
    import faulthandler
    try:
        crash_dir = os.path.join(get_user_app_data_path(), "crashes")
        os.makedirs(crash_dir, exist_ok=True)
        global _FAULT_LOG
        _FAULT_LOG = open(os.path.join(crash_dir, "faults.log"), "a", encoding="utf-8")
        _FAULT_LOG.write(f"\n=== Koli {get_version()} started {__import__('datetime').datetime.now().isoformat()} (pid {os.getpid()}) ===\n")
        _FAULT_LOG.flush()
        faulthandler.enable(file=_FAULT_LOG, all_threads=True)
    except Exception as e:
        logging.getLogger().debug(f"Fault handler not enabled: {e}")


_FAULT_LOG = None


# The PID-file fallback of --quit, for the instance asked for: "Koli_test"
# with --test. It read "Koli.pid" whatever was asked, so quitting a test copy
# that didn't answer its channel in time terminated your Koli (2026-11-02).
def _send_quit_to_running_instance(instance_name: str = "Koli") -> int:
    import signal
    from pathlib import Path
    pid_file = Path(get_user_app_data_path()) / f"{instance_name}.pid"
    if not pid_file.exists():
        print("No running Koli instance found.")
        return 0
    try:
        pid = int(pid_file.read_text().strip())
    except (ValueError, OSError):
        print("PID file is unreadable; removing.")
        try: pid_file.unlink()
        except OSError: pass
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"Sent SIGTERM to PID {pid}")
        return 0
    except (ProcessLookupError, PermissionError, OSError):
        print(f"No running instance (stale PID {pid}); removing PID file.")
        try: pid_file.unlink()
        except OSError: pass
        return 0


def _write_crash_report(exc_type, exc_value, exc_traceback, thread_name: str = None):
    import datetime
    import traceback
    try:
        crash_dir = os.path.join(get_user_app_data_path(), "crashes")
        os.makedirs(crash_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        crash_path = os.path.join(crash_dir, f"crash-{stamp}.txt")
        with open(crash_path, 'w', encoding='utf-8') as f:
            f.write(f"Koli crash report\nTime: {datetime.datetime.now().isoformat()}\n")
            f.write(f"Version: {get_version()}\nPython: {sys.version}\n")
            f.write(f"Thread: {thread_name or 'main'}\n\n")
            f.write("Traceback:\n")
            traceback.print_exception(exc_type, exc_value, exc_traceback, file=f)
            f.write("\nLast 50 log lines:\n")
            log_path = os.path.join(get_user_app_data_path(), "app.log")
            if os.path.exists(log_path):
                with open(log_path, encoding='utf-8', errors='replace') as logf:
                    f.writelines(logf.readlines()[-50:])
        print(f"\nCrash report written to: {crash_path}\n")
    except Exception:
        pass

def setup_audio_recorder(audio_config, state_manager, vad_manager, streaming_manager):
    return AudioRecorder(
        channels=audio_config['channels'],
        dtype=audio_config['dtype'],
        max_duration=audio_config['max_duration'],
        on_max_duration_reached=state_manager.handle_max_recording_duration_reached,
        on_vad_event=state_manager.handle_vad_event,
        vad_manager=vad_manager,
        streaming_manager=streaming_manager,
        on_streaming_result=state_manager.handle_streaming_result,
        device=audio_config['input_device'],
        noise_suppression_config=audio_config.get('noise_suppression') or {},
        whisper_mode_config=audio_config.get('whisper_mode') or {},
        host=audio_config.get('host'),
    )

def setup_vad(vad_config):
    return VadManager(
        vad_precheck_enabled=vad_config['vad_precheck_enabled'],
        vad_realtime_enabled=vad_config['vad_realtime_enabled'],
        vad_onset_threshold=vad_config['vad_onset_threshold'],
        vad_offset_threshold=vad_config['vad_offset_threshold'],
        vad_min_speech_duration=vad_config['vad_min_speech_duration'],
        vad_silence_timeout_seconds=vad_config['vad_silence_timeout_seconds']
    )

# The local words model, loaded only while Local words is the bubble's engine.
def setup_streaming(streaming_config, model_registry, live_words_engine='off'):
    return StreamingManager(
        streaming_enabled=live_words_engine == 'local',
        streaming_model=streaming_config.get('streaming_model', 'standard'),
        model_registry=model_registry
    )

# Problems found while starting that the app window shows once it opens
# ({'kind', 'message', 'action'}), since it isn't up yet when they happen.
STARTUP_NOTICES = []


# The (language, model key) of the second model, or None when it is off, set
# to the main model itself, or names a model this version doesn't know.
def language_model_choice(whisper_config, model_registry):
    from .online_stt import usable as online_usable
    cfg = whisper_config.get('language_model') or {}
    language, key = str(cfg.get('language') or '').strip(), str(cfg.get('model') or '').strip()
    if not language or language == 'auto' or not key or key == whisper_config.get('model'):
        return None
    if online_usable(key):
        return language, key
    if model_registry is not None and model_registry.usable_key(key, None)[1]:
        logging.getLogger(__name__).warning(f"Second model '{key}' isn't defined; using the main model for {language}")
        return None
    return language, key


def setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions=False, config_manager=None,
                         ask=True):
    # Online mode loads only the small listening model (online_stt/mode.py).
    from .online_stt import mode as online_mode
    whisper_config = online_mode.local_config(whisper_config)
    backend = whisper_config.get('backend', 'faster_whisper')

    # A model this version doesn't define (removed in an update, a typo) would
    # stop the app from starting; use the default model for this session.
    if model_registry is not None:
        wanted = whisper_config['model']
        model_key, fell_back = model_registry.usable_key(wanted, 'base')
        if fell_back:
            logging.getLogger(__name__).warning(f"Model '{wanted}' isn't defined; using '{model_key}' this session")
            print(f"   ⚠ The model '{wanted}' isn't known to this version; using '{model_key}' for now.")
            whisper_config['model'] = model_key
            STARTUP_NOTICES.append({'kind': 'model', 'message': f"The model “{wanted}” in your settings isn't known to "
                                    f"this version, so “{model_key}” is used for now. Pick another in Settings → "
                                    f"Model & engine."})

    if backend == 'whisper_cpp':
        from .whisper_engine_cpp import WhisperEngineCpp
        return WhisperEngineCpp(
            model_key=whisper_config['model'],
            device=whisper_config['device'],
            compute_type=whisper_config['compute_type'],
            language=whisper_config['language'],
            beam_size=whisper_config['beam_size'],
            initial_prompt=whisper_config.get('initial_prompt', ''),
            hotwords=whisper_config.get('hotwords', []),
            task=whisper_config.get('task', 'transcribe'),
            vad_manager=vad_manager,
            model_registry=model_registry,
            log_transcriptions=log_transcriptions
        )

    WhisperEngine.vad_filter = whisper_config.get('vad_filter', True) is not False
    try:
        return WhisperEngine(
            model_key=whisper_config['model'],
            device=whisper_config['device'],
            compute_type=whisper_config['compute_type'],
            language=whisper_config['language'],
            beam_size=whisper_config['beam_size'],
            initial_prompt=whisper_config.get('initial_prompt', ''),
            hotwords=whisper_config.get('hotwords', []),
            task=whisper_config.get('task', 'transcribe'),
            vad_manager=vad_manager,
            model_registry=model_registry,
            log_transcriptions=log_transcriptions,
            device_index=int(whisper_config.get('device_index') or 0),
            language_model=language_model_choice(whisper_config, model_registry),
            allowed_languages=whisper_config.get('languages') or [],
        )
    except RuntimeError as e:
        if whisper_config['device'] != 'cuda' or not config_manager:
            raise
        return _handle_gpu_failure(e, whisper_config, vad_manager, model_registry, log_transcriptions, config_manager,
                                   ask)

def setup_clipboard_manager(clipboard_config):
    manager = ClipboardManager(
        auto_paste=clipboard_config['auto_paste'],
        delivery_method=clipboard_config['delivery_method'],
        paste_hotkey=clipboard_config['paste_hotkey'],
        paste_pre_paste_delay=clipboard_config['paste_pre_paste_delay'],
        paste_preserve_clipboard=clipboard_config['paste_preserve_clipboard'],
        paste_clipboard_restore_delay=clipboard_config['paste_clipboard_restore_delay'],
        type_also_copy_to_clipboard=clipboard_config['type_also_copy_to_clipboard'],
        type_auto_enter_delay=clipboard_config['type_auto_enter_delay'],
        type_auto_enter_delay_per_100_chars=clipboard_config['type_auto_enter_delay_per_100_chars'],
        macos_key_simulation_delay=clipboard_config['macos_key_simulation_delay'],
        auto_send_delay=clipboard_config.get('auto_send_delay', 0),
        send_key=clipboard_config.get('send_key', 'enter'),
        trailing_space=clipboard_config.get('trailing_space', False),
        smart_space=clipboard_config.get('smart_space', True),
    )
    # The countdown presses Enter through the manager, so it is wired after.
    manager.delayed_send = DelayedSend(send_enter=manager.send_enter_key)
    return manager

def setup_audio_feedback(audio_feedback_config):
    return AudioFeedback(
        enabled=audio_feedback_config['enabled'],
        transcription_complete_enabled=audio_feedback_config['transcription_complete_enabled'],
        ready_enabled=audio_feedback_config['ready_enabled'],
        start_sound=audio_feedback_config['start_sound'],
        stop_sound=audio_feedback_config['stop_sound'],
        cancel_sound=audio_feedback_config['cancel_sound'],
        transcription_complete_sound=audio_feedback_config['transcription_complete_sound'],
        ready_sound=audio_feedback_config['ready_sound']
    )

def setup_voice_commands(voice_commands_config, clipboard_manager, log_transcriptions=False):
    return VoiceCommandManager(
        enabled=voice_commands_config['enabled'],
        clipboard_manager=clipboard_manager,
        log_transcriptions=log_transcriptions,
        open_apps_by_name=voice_commands_config.get('open_apps_by_name', True),
    )

def setup_system_tray(tray_config, config_manager, state_manager, model_registry, console_config=None):
    return SystemTray(
        state_manager=state_manager,
        tray_config=tray_config,
        config_manager=config_manager,
        model_registry=model_registry,
        console_config=console_config
    )

def run_gpu_onboarding(config_manager, whisper_config):
    gpu_status = config_manager.config.get('onboarding', {}).get('gpu', 'pending')
    if gpu_status != 'pending':
        return whisper_config
    # GPU onboarding is interactive (reads a keypress). Under a windowless launch
    # (pythonw / autostart, no console) there's no way to answer the prompt, so
    # defer it — leave status 'pending' and let the next normal (console) launch
    # handle it. Without this, a first-ever windowless launch on a GPU machine
    # could hang on the prompt. (sys.stdout is reassigned to devnull earlier under
    # pythonw, so sys.stdin is the reliable no-console signal here.)
    if sys.stdin is None:
        logging.getLogger(__name__).info("Skipping GPU onboarding prompt (no console); deferring to next launch")
        return whisper_config
    gpu_class, gpu_name, ct2_works = detect_hardware(whisper_config['device'])
    check_gpu(gpu_class, gpu_name, ct2_works, whisper_config['device'], config_manager)
    return config_manager.get_whisper_config()


def _handle_gpu_failure(error, whisper_config, vad_manager, model_registry, log_transcriptions, config_manager,
                        ask=True):
    from .onboarding import handle_gpu_failure
    handle_gpu_failure(error, config_manager, ask=ask)
    if not ask:
        STARTUP_NOTICES.append({'kind': 'gpu', 'message': f"The graphics card couldn't be used, so dictation runs on the "
                                f"CPU for now. {error}", 'action': {'label': 'Install GPU support', 'action': 'gpu_install'}})
    whisper_config['device'] = 'cpu'
    whisper_config['compute_type'] = 'int8'
    return setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions)


def setup_signal_handlers(shutdown_event):
    def signal_handler(signum, frame):
        shutdown_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

# A shortcut saved with a key this computer can't register (an older version
# accepted "~") would stop the app from starting. Put that one back to its
# default, save the fix, and tell the user once the window opens.
def repair_unusable_hotkeys(hotkey_config, config_manager):
    from .platform import hotkeys
    from .settings.service import HOTKEY_PATHS
    defaults = config_manager._defaults_baseline.get('hotkey', {})
    for path in HOTKEY_PATHS:
        name = path.split('.', 1)[1]
        saved = hotkey_config.get(name)
        bad = hotkeys.unsupported_keys(saved) if saved else []
        if not bad:
            continue
        fallback = defaults.get(name)
        if fallback and hotkeys.unsupported_keys(fallback):
            fallback = None
        hotkey_config[name] = fallback
        config_manager.set_path(path, fallback)
        shown = ', '.join(f"“{k}”" for k in bad)
        replacement = f"“{fallback}”" if fallback else "nothing"
        logging.getLogger(__name__).warning(f"Hotkey {name} '{saved}' has unusable key(s) {bad}; reset to {fallback!r}")
        print(f"   ⚠ The shortcut '{saved}' uses {shown}, which can't be a hotkey here; set to {replacement}.")
        STARTUP_NOTICES.append({'kind': 'hotkey', 'message': f"Your shortcut “{saved}” uses {shown}, which can't be "
                                f"used as a hotkey on this computer, so it was set to {replacement}. Pick another "
                                f"in Settings → Hotkeys."})


# A --test copy started while your Koli runs must not act on the desktop too:
# both would hear the hotkey, record, transcribe and paste, so every
# dictation came out twice (2026-11-02, an agent's test copy). It keeps its
# window and engine for testing, without hotkeys, auto-dictation, the wake
# word, meeting detection or the local API.
def test_copy_is_hands_off(test_mode: bool, main_instance: str = "Koli") -> bool:
    if not test_mode:
        return False
    try:
        return bool(instance_lock.is_held(main_instance))
    except Exception:
        return False


def setup_hotkey_listener(hotkey_config, state_manager, voice_commands_enabled=True):
    return HotkeyListener(
        state_manager=state_manager,
        recording_hotkey=hotkey_config['recording_hotkey'],
        stop_key=hotkey_config['stop_key'],
        auto_send_key=hotkey_config.get('auto_send_key'),
        cancel_combination=hotkey_config.get('cancel_combination'),
        command_hotkey=hotkey_config.get('command_hotkey') if voice_commands_enabled else None,
        rephrase_hotkey=hotkey_config.get('rephrase_hotkey'),
        pause_hotkey=hotkey_config.get('pause_hotkey'),
        transforms_manager=getattr(state_manager, 'transforms_manager', None),
        recording_mode=hotkey_config.get('recording_mode', 'push_to_talk'),
        paste_last_hotkey=hotkey_config.get('paste_last_hotkey'),
        meeting_hotkey=hotkey_config.get('meeting_hotkey'),
        meeting_mute_hotkey=hotkey_config.get('meeting_mute_hotkey'),
        meeting_screenshot_hotkey=hotkey_config.get('meeting_screenshot_hotkey'),
        double_tap_to_lock=bool(hotkey_config.get('double_tap_to_lock', False)),
        double_tap_window_ms=_int_setting(hotkey_config.get('double_tap_window_ms'), 400),
    )

# A numeric setting from hand-edited YAML, falling back to `default` rather
# than crashing startup over a typo.
def _int_setting(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

# Whether to run the app window. Returns (use_ui, reason it can't, or '').
def _decide_ui(args) -> tuple:
    if args.legacy_ui:
        return False, ''
    from .ui.host import ui_available
    return ui_available()


# True when these flags start the app itself rather than a one-off command.
def _is_app_launch(args) -> bool:
    one_off = ('doctor', 'version', 'quit', 'export_settings', 'import_settings', 'stats', 'setup',
               'export_transcripts', 'import_vocab', 'add_word', 'remove_word', 'list_dictionary',
               'settings', 'history', 'window', 'enable_autostart', 'disable_autostart', 'selftest',
               'cheat_sheet', 'serve', 'uninstall', 'import_model')
    if any(getattr(args, name, None) for name in one_off):
        return False
    if args.bundle_logs is not None or args.export_model is not None or args.transcribe_system is not None:
        return False
    return True


# Auto-dictation (a focused text field starts the recording). Off by default;
# the settings applier and profiles start or stop it later, so a failure here
# must never take the hotkeys down with it.
def setup_auto_dictation(state_manager: StateManager, config_manager: ConfigManager, logger: logging.Logger):
    from .auto_dictation import AutoDictation
    coordinator = AutoDictation(state_manager, config_manager, state_manager.app_rules)
    state_manager.set_auto_dictation(coordinator)
    try:
        coordinator.start()
    except Exception as e:
        logger.warning(f"Auto-dictation not started: {e}")
    return coordinator


# Wake word ("Hey Koli, next song"). Off by default; the settings applier
# starts or stops it later. Like auto-dictation, a failure here must never
# take the hotkeys down with it. Design: docs/design/wake-word.md
def setup_wake_word(state_manager: StateManager, config_manager: ConfigManager, logger: logging.Logger):
    from .wake_word import WakeListener
    listener = WakeListener(state_manager, config_manager)
    state_manager.set_wake_listener(listener)
    try:
        listener.start()
    except Exception as e:
        logger.warning(f"Wake word not started: {e}")
    return listener


# Self-learning: keeps each dictation's clip while "Learn from my dictations"
# is on (off by default; the recorder checks the switch on every dictation).
# Design: docs/design/self-learning.md
def setup_learning(state_manager: StateManager, config_manager: ConfigManager, logger: logging.Logger):
    try:
        from .learning.recorder import ClipRecorder
        recorder = ClipRecorder(config_manager, state_manager.app_rules)
        recorder.start()
        state_manager.clip_recorder = recorder
        # Phase 3 auto-learner: mines trusted clips, gates on holdout, watches 7-day trials.
        from . import learned_vocabulary
        from .learning.auto_learn import AutoLearner
        recorder.auto_learn = AutoLearner(
            recorder,
            vocab_provider=learned_vocabulary.get,
            on_vocab_changed=state_manager._wire_learned_vocabulary,
        )
        # Phase 5 LoRA voice model manager (runs in an isolated training venv).
        from .learning.lora import LoraManager
        recorder.lora = LoraManager(
            recorder,
            on_switch_model=state_manager.request_model_change,
        )
        # Hears the kept clips again while nobody is using the PC.
        from .learning.night import NightModel
        from .learning.night_pass import NightPass
        recorder.night_pass = NightPass(recorder, NightModel(lambda: state_manager.whisper_engine),
                                        is_busy=state_manager.night_pass_must_wait,
                                        on_finished=recorder.auto_learn.maybe_run)
        recorder.night_pass.start()
        return recorder
    except Exception as e:
        logger.warning(f"Learning from dictations not started: {e}")
        return None


def shutdown_app(hotkey_listener: HotkeyListener, state_manager: StateManager, logger: logging.Logger):
    try:
        if hotkey_listener and hotkey_listener.is_active():
            logger.info("Stopping hotkey listener...")
            hotkey_listener.stop_listening()
    except Exception as ex:
        logger.error(f"Error stopping hotkey listener: {ex}")

    try:
        coordinator = getattr(state_manager, '_auto_dictation', None) if state_manager else None
        if coordinator is not None:
            coordinator.stop()
    except Exception as ex:
        logger.error(f"Error stopping auto-dictation: {ex}")

    try:
        listener = getattr(state_manager, '_wake_listener', None) if state_manager else None
        if listener is not None:
            listener.stop()
    except Exception as ex:
        logger.error(f"Error stopping the wake word: {ex}")

    recorder = getattr(state_manager, 'clip_recorder', None) if state_manager else None
    if recorder is not None:
        try:
            recorder.stop()   # the last clip finishes writing
        except Exception as ex:
            logger.error(f"Error stopping the clip recorder: {ex}")

    meetings = getattr(state_manager, 'meetings', None) if state_manager else None
    if meetings is not None:
        try:
            meetings.shutdown()
        except Exception as ex:
            logger.error(f"Error stopping meeting mode: {ex}")

    if state_manager:
        state_manager.shutdown()

def main():
    # Under pythonw.exe (windowless launch — autostart shortcuts, the pyapp .exe
    # before it allocates a console, etc.) there is no console, so sys.stdout and
    # sys.stderr are None and every print() in the app would raise AttributeError.
    # Route them to a null sink; real diagnostics still go to app.log via the
    # logging handlers configured in setup_logging().
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8', errors='replace')
    else:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8', errors='replace')

    # Started by Restart Koli: the old copy closes first.
    from .utils import wait_for_restarted_copy
    wait_for_restarted_copy()

    # Opt-in spawn probe (set WHISPER_DEBUG_SPAWN=1) — records pid/ppid/interpreter
    # at every main() entry so a duplicate-instance/relaunch can be diagnosed.
    if os.environ.get('WHISPER_DEBUG_SPAWN'):
        try:
            import datetime as _dt
            with open(os.path.join(get_user_app_data_path(), 'spawn-debug.log'), 'a', encoding='utf-8') as _f:
                _f.write(f"{_dt.datetime.now().isoformat()} pid={os.getpid()} "
                         f"ppid={os.getppid()} exe={sys.executable} argv={sys.argv}\n")
        except Exception:
            pass

    parser = argparse.ArgumentParser()
    parser.add_argument('--test', action='store_true', help='Run as separate test instance')
    parser.add_argument('--doctor', action='store_true', help='Run diagnostics and exit')
    parser.add_argument('--version', action='store_true', help='Print version and exit')
    parser.add_argument('--quit', action='store_true', help='Stop a running instance and exit')
    parser.add_argument('--export-settings', metavar='PATH', help='Export user settings + commands to a directory')
    parser.add_argument('--import-settings', metavar='PATH', help='Restore user settings + commands from an export directory')
    parser.add_argument('--stats', action='store_true', help='Show transcription stats and exit')
    parser.add_argument('--setup', action='store_true', help='Run interactive setup wizard')
    parser.add_argument('--export-transcripts', metavar='PATH', help='Export transcription history to .txt / .md / .csv')
    parser.add_argument('--import-vocab', metavar='PATH', help='Scan a folder for terms and merge into whisper.hotwords')
    parser.add_argument('--add-word', metavar='WORD', help='Add a word to your hotwords dictionary')
    parser.add_argument('--remove-word', metavar='WORD', help='Remove a word from your hotwords dictionary')
    parser.add_argument('--list-dictionary', action='store_true', help='Show all words in your hotwords dictionary')
    parser.add_argument('--settings', action='store_true', help='Open the settings window')
    parser.add_argument('--history', action='store_true', help='Browse transcript history')
    # Internal: how window_launcher opens a Tk window in its own process where Tk
    # must own the main thread (macOS). Not meant to be typed by users.
    parser.add_argument('--window', choices=('cheat-sheet', 'add-word', 'fallback', 'history'),
                        help=argparse.SUPPRESS)
    parser.add_argument('--enable-autostart', action='store_true', help='Launch Koli automatically at login')
    parser.add_argument('--disable-autostart', action='store_true', help='Stop launching at login')
    parser.add_argument('--selftest', action='store_true', help='Run automated self-test (mic, model, transcription, clipboard)')
    parser.add_argument('--cheat-sheet', action='store_true', help='Show your currently configured hotkeys in a window')
    parser.add_argument('--bundle-logs', metavar='PATH', nargs='?', const='', help='Create a redacted diagnostic zip for bug reports')
    parser.add_argument('--serve', action='store_true', help='Run a local OpenAI-compatible Whisper API server')
    parser.add_argument('--serve-host', default='127.0.0.1', help='Server bind host (default: 127.0.0.1)')
    parser.add_argument('--serve-port', type=int, default=7777, help='Server bind port (default: 7777)')
    parser.add_argument('--uninstall', action='store_true',
                        help='Remove settings, data, autostart entry and (optionally) downloaded models')
    parser.add_argument('--export-model', metavar='DEST', nargs='?', const='',
                        help='Copy the configured model into a portable folder for an offline '
                             'machine (defaults to your Desktop)')
    parser.add_argument('--import-model', metavar='SRC',
                        help='Install a model folder produced by --export-model and make it active')
    parser.add_argument('--keep-in-place', action='store_true',
                        help='With --import-model: reference the folder where it is (e.g. a network share) instead of copying')
    parser.add_argument('--transcribe-system', metavar='SECONDS', nargs='?', const=10, type=int,
                        help='Transcribe N seconds of system audio / loopback (default 10). '
                             'Needs the loopback extra: pip install koli[loopback]. EXPERIMENTAL.')
    parser.add_argument('--open', action='store_true', help='Open the app window at start')
    parser.add_argument('--page', metavar='PAGE',
                        help='With --open: the screen to show, e.g. settings/audio, history, live')
    parser.add_argument('--ui-dev', action='store_true',
                        help='App window with developer tools and verbose UI logging')
    parser.add_argument('--legacy-ui', action='store_true',
                        help='Use the classic tray + Tk windows instead of the app window')
    parser.add_argument('--replace', action='store_true',
                        help='Replace a running instance instead of opening its window')
    args = parser.parse_args()

    instance_name = "Koli_test" if args.test else "Koli"
    use_ui, ui_reason = _decide_ui(args)

    # With the app window, these flags open its screens instead of the old
    # windows and console reports.
    if use_ui:
        page_flags = (('settings', 'settings'), ('history', 'history'), ('stats', 'history'),
                      ('cheat_sheet', 'diagnostics'), ('doctor', None), ('selftest', None))
        for flag, page in page_flags:
            if getattr(args, flag) and page:
                setattr(args, flag, False)
                args.open, args.page = True, page

    # Launching again while the app runs opens its window (unless --replace).
    if use_ui and not args.replace and _is_app_launch(args):
        from .ui.instance_ipc import send_open
        if send_open(instance_name, args.page if args.open else None):
            print("Koli is already running; opened its window.")
            sys.exit(0)

    # '' means the flag was given with no path → export_model picks the default.
    if args.uninstall:
        from .uninstall import run_uninstall
        sys.exit(run_uninstall())

    if args.export_model is not None:
        from .model_transfer import export_model
        sys.exit(export_model(args.export_model or None))

    if args.import_model:
        from .model_transfer import import_model
        sys.exit(import_model(args.import_model, keep_in_place=args.keep_in_place))

    if args.transcribe_system is not None:  # 0 is a valid (if silly) value; None = flag absent
        from .system_audio import run_cli
        sys.exit(run_cli(args.transcribe_system))

    if args.version:
        print(f"koli {get_version()}")
        sys.exit(0)

    if args.doctor:
        from .doctor import run_doctor
        sys.exit(run_doctor())

    if args.quit:
        # The app window version answers on its instance channel and shuts down
        # cleanly; older instances only have the PID file.
        from .ui.instance_ipc import send_quit
        if send_quit(instance_name, timeout=5.0):
            print("Asked Koli to quit.")
            sys.exit(0)
        sys.exit(_send_quit_to_running_instance(instance_name))

    if args.export_settings:
        from .settings_io import export_settings
        sys.exit(export_settings(args.export_settings))

    if args.import_settings:
        from .settings_io import import_settings
        sys.exit(import_settings(args.import_settings))

    if args.stats:
        from .stats import show_stats
        sys.exit(show_stats())

    if args.setup:
        from .setup_wizard import run_wizard
        sys.exit(run_wizard())

    if args.export_transcripts:
        from .stats import export_transcripts
        sys.exit(export_transcripts(args.export_transcripts))

    if args.import_vocab:
        from .vocab_import import import_vocab
        sys.exit(import_vocab(args.import_vocab))

    if args.add_word:
        from .dictionary import add_word
        sys.exit(0 if add_word(args.add_word) else 1)

    if args.remove_word:
        from .dictionary import remove_word
        sys.exit(0 if remove_word(args.remove_word) else 1)

    if args.list_dictionary:
        from .dictionary import show_dictionary
        sys.exit(show_dictionary())

    if args.window:
        from .window_launcher import run_window
        sys.exit(run_window(args.window, sys.stdin))

    if args.settings:
        from .settings_ui import run_settings_window
        run_settings_window()
        sys.exit(0)

    if args.history:
        from .history_window import show_history
        from .utils import tk_requires_main_thread
        # Wait for the window to close. It runs on a daemon thread, so exiting
        # here would kill it on the spot — the window opened and vanished
        # immediately when launched from the tray (issue #10). On macOS Tk must
        # own the main thread, so there it runs right here instead.
        window = show_history(blocking=tk_requires_main_thread())
        if window:
            window.join()
        sys.exit(0)

    if args.enable_autostart:
        from . import autostart
        if autostart.enable():
            print("✓ Koli will now start automatically when you log in.")
            sys.exit(0)
        print("✗ Could not enable autostart on this platform. See docs/distribution.md.")
        sys.exit(1)

    if args.disable_autostart:
        from . import autostart
        autostart.disable()
        print("✓ Koli will no longer start automatically at login.")
        sys.exit(0)

    if args.selftest:
        from .selftest import run_selftest
        sys.exit(run_selftest())

    if args.cheat_sheet:
        from .cheat_sheet import show_cheat_sheet
        from .utils import tk_requires_main_thread
        # Same daemon-thread trap (and macOS main-thread rule) as --history above.
        window = show_cheat_sheet(blocking=tk_requires_main_thread())
        if window:
            window.join()
        sys.exit(0)

    if args.bundle_logs is not None:
        from .bundle_logs import bundle_logs
        sys.exit(bundle_logs(args.bundle_logs or None))

    if args.serve:
        from .local_server import run_server
        sys.exit(run_server(args.serve_host, args.serve_port))

    console.setup()
    sys.stdout.write("\033]0;Koli\007")
    sys.stdout.flush()
    app.setup()

    if not use_ui and not args.legacy_ui and ui_reason:
        print(f"ℹ Using the classic interface: {ui_reason}.")
    # Keep this handle referenced for the whole process lifetime. It looks unused
    # (linters flag it), but dropping it would close the mutex/flock and let a
    # second instance start alongside this one. Do NOT "clean up" this variable.
    mutex_handle = guard_against_multiple_instances(instance_name)  # noqa: F841

    mode_label = " [TEST]" if args.test else ""
    print(f"Starting Koli [{get_version()}]{mode_label}...")
    hands_off = test_copy_is_hands_off(args.test)
    if hands_off:
        print("   Your Koli is running, so this test copy is hands-off: no hotkeys, auto-dictation,\n"
              "   wake word, meeting detection or local API (quit your Koli to test those here).")
    
    shutdown_event = threading.Event()
    setup_signal_handlers(shutdown_event)
    
    hotkey_listener = None
    state_manager = None
    logger = None
    
    try:
        config_manager = ConfigManager()
        setup_logging(config_manager)
        if not use_ui and not args.legacy_ui and ui_reason:
            logging.getLogger(__name__).warning(f"App window unavailable, using the classic interface: {ui_reason}")

        # Self-heal an autostart entry left broken by the pre-0.16.2 pyapp bug
        # (issue #2): it pointed at a bare interpreter, so boot opened a Python
        # console instead of the app. Runs after logging is up so the repair is
        # recorded; a no-op for everyone whose entry is absent or already correct.
        try:
            from . import autostart
            if autostart.repair_if_broken():
                print("   ✓ Repaired a broken 'start on login' entry from an earlier version")
        except Exception as e:
            logging.getLogger(__name__).debug(f"Autostart repair skipped: {e}")
        logger = logging.getLogger(__name__)
        setup_exception_handler()

        whisper_config = config_manager.get_whisper_config()
        audio_config = config_manager.get_audio_config()
        hotkey_config = config_manager.get_hotkey_config()
        clipboard_config = config_manager.get_clipboard_config()
        tray_config = config_manager.get_system_tray_config()
        audio_feedback_config = config_manager.get_audio_feedback_config()
        vad_config = config_manager.get_vad_config()
        streaming_config = config_manager.get_streaming_config()
        voice_commands_config = config_manager.get_voice_commands_config()
        console_config = config_manager.get_console_config()
        log_config = config_manager.get_logging_config()
        log_transcriptions = log_config.get('log_transcriptions', False)

        # The app window asks about the GPU in its welcome flow instead of a
        # blocking console prompt.
        if not use_ui:
            whisper_config = run_gpu_onboarding(config_manager, whisper_config)

        model_registry = ModelRegistry(
            whisper_models_config=whisper_config.get('models', {}),
            streaming_models_config=streaming_config.get('models', {}),
            speaker_models_config=(config_manager.config.get('meeting') or {}).get('speaker_models') or {},
        )
        vad_manager = setup_vad(vad_config)
        streaming_manager = setup_streaming(streaming_config, model_registry,
                                            config_manager.get_path('live_words.engine') or 'off')
        # The online budget decides which local model online mode loads.
        from .usage import budget as usage_budget
        usage_budget.configure(config_manager)
        whisper_engine = setup_whisper_engine(whisper_config, vad_manager, model_registry, log_transcriptions, config_manager,
                                              ask=not use_ui)
        streaming_manager.initialize()
        clipboard_manager = setup_clipboard_manager(clipboard_config)
        audio_feedback = setup_audio_feedback(audio_feedback_config)
        voice_command_manager = setup_voice_commands(voice_commands_config, clipboard_manager, log_transcriptions)

        # AI features read their models and addresses from the live config;
        # subscription logins and client versions are kept fresh in the background.
        from . import llm
        llm.configure(config_manager)
        llm.start_background()

        # Terminal tab title mirrors app state for people running in a visible
        # terminal. Self-disables when stdout isn't a TTY, so it costs nothing
        # under a windowless launch.
        terminal_title = TerminalTitle(config_manager.get_terminal_title_config())
        state_manager = StateManager(
            audio_recorder=None,
            whisper_engine=whisper_engine,
            clipboard_manager=clipboard_manager,
            system_tray=None,
            config_manager=config_manager,
            audio_feedback=audio_feedback,
            vad_manager=vad_manager,
            voice_command_manager=voice_command_manager,
            terminal_title=terminal_title
        )
        # The state manager owns the engine from here. Keeping this name would
        # hold the first engine (and its graphics memory) for the whole session,
        # even after a model switch replaced it.
        del whisper_engine
        audio_recorder = setup_audio_recorder(audio_config, state_manager, vad_manager, streaming_manager)
        system_tray = setup_system_tray(tray_config, config_manager, state_manager, model_registry, console_config)
        ui_host = None
        if use_ui:
            from .ui.host import UiHost
            state_manager.overlay_factory = UiHost.overlay_factory
        state_manager.attach_components(audio_recorder, system_tray)
        state_manager.start_remote_desktop_watch()
        state_manager.start_idle_unload_watch()
        from .transcript_log import set_retention
        set_retention(config_manager.get_path('history.keep_days') or 0)
        
        if hands_off:
            logger.warning("Test copy alongside your Koli: hotkeys, auto-dictation, wake word, "
                           "meetings and the local API stay off")
        else:
            repair_unusable_hotkeys(hotkey_config, config_manager)
        try:
            if not hands_off:
                hotkey_listener = setup_hotkey_listener(hotkey_config, state_manager, voice_commands_config['enabled'])
                state_manager.set_hotkey_listener(hotkey_listener)
                setup_auto_dictation(state_manager, config_manager, logger)
                setup_wake_word(state_manager, config_manager, logger)
            setup_learning(state_manager, config_manager, logger)
        except Exception as hotkey_error:
            logger.error(f"Hotkey registration failed: {hotkey_error}")
            print(f"\n❌ Could not register hotkeys ({hotkey_error}).")
            print("   Likely cause: another app is holding the same combination.")
            print(f"   Check the recording_hotkey in user_settings.yaml: {hotkey_config.get('recording_hotkey')}")
            raise

        if tray_config.get('enabled', True):
            system_tray.start()
        terminal_title.start()

        if use_ui:
            from .local_server import ServerController
            from .settings.appliers import AppContext
            ctx = AppContext(
                state_manager, config_manager, system_tray=system_tray, model_registry=model_registry,
                streaming_manager=streaming_manager,
                server=ServerController(lambda: state_manager.whisper_engine),
                reconfigure_logging=lambda: setup_logging(config_manager),
            )
            ui_host = UiHost(ctx, open_page=(args.page or '') if args.open else None,
                             dev=args.ui_dev, instance_name=instance_name, notices=STARTUP_NOTICES)
            ui_host.attach()
            # Meeting mode needs the app window for its panel, so it only runs here.
            # A hands-off test copy leaves calls to your Koli.
            try:
                if not hands_off:
                    from .services.meetings import MeetingService
                    ctx.meetings = MeetingService(ctx, autostart=False)   # detection starts once the window is up
                    state_manager.meetings = ctx.meetings
            except Exception as e:
                logger.error(f"Meeting mode not started: {e}", exc_info=True)
            server_cfg = config_manager.config.get('server') or {}
            if server_cfg.get('enabled') and not hands_off:
                try:
                    ctx.server.start(server_cfg.get('host', '127.0.0.1'), server_cfg.get('port', 7777))
                except Exception as e:
                    logger.warning(f"Local API not started: {e}")

        if clipboard_config['auto_paste']:
            if not permissions.check_accessibility_permission():
                if not permissions.handle_missing_permission(config_manager):
                    app.run_event_loop(shutdown_event)
                    return
                clipboard_manager.update_auto_paste(False)

        print("🚀 Koli ready!")
        # Audible counterpart to the message above: on a cold start the model
        # load is slow and the app has no window, so the chime is how a user
        # knows the hotkey is finally live without watching the console.
        audio_feedback.play_ready_sound()
        config_manager.print_startup_hotkey_instructions()
        print("   [CTRL+C] to quit", flush=True)

        try:
            if use_ui:
                raise RuntimeError("the app window shows its own welcome")
            from .onboarding_tutorial import needs_tutorial, show_console_welcome
            from .utils import beautify_hotkey
            if needs_tutorial():
                hk = {
                    'record': beautify_hotkey(hotkey_config.get('recording_hotkey', '')),
                    'rephrase': beautify_hotkey(hotkey_config.get('rephrase_hotkey', '')),
                    'command': beautify_hotkey(hotkey_config.get('command_hotkey', '')) if voice_commands_config['enabled'] else '',
                    'cancel': beautify_hotkey(hotkey_config.get('cancel_combination', '')),
                    'pause': beautify_hotkey(hotkey_config.get('pause_hotkey', '')),
                }
                show_console_welcome(hotkeys=hk, notify=lambda msg: system_tray.notify(msg))
        except Exception as e:
            logger.debug(f"Onboarding skipped: {e}")

        try:
            if use_ui:
                raise RuntimeError("the app window shows its own welcome")
            from .first_run import is_first_run, show_welcome_window
            from .utils import beautify_hotkey
            if is_first_run():
                # Blocks here on macOS, where Tk must own the main thread for
                # as long as the window is open (issue #14).
                show_welcome_window(
                    hotkey_label=beautify_hotkey(hotkey_config.get('recording_hotkey', 'ctrl+win')),
                    shutdown_event=shutdown_event,
                )
        except Exception as e:
            logger.debug(f"First-run welcome skipped: {e}")

        try:
            from .stats import maybe_show_daily_summary
            summary = maybe_show_daily_summary(lambda msg: system_tray.notify(msg))
            if summary:
                print(f"\n📈 {summary}")
        except Exception as e:
            logger.debug(f"Daily summary skipped: {e}")

        try:
            from .update_check import maybe_check_for_update
            update_cfg = config_manager.config.get('update_check') or {}
            maybe_check_for_update(lambda msg: system_tray.notify(msg), update_cfg)
        except Exception as e:
            logger.debug(f"Update check skipped: {e}")

        system_tray.apply_console_settings()

        if ui_host is not None:
            try:
                # Blocks on the main thread until the app quits.
                ui_host.run(shutdown_event)
            except Exception as e:
                # The windows failed; dictation, hotkeys and the tray carry on.
                logger.error(f"App window failed, continuing without it: {e}", exc_info=True)
                print(f"⚠ The app window could not start ({e}). Dictation keeps working; "
                      f"use --legacy-ui to hide this message.")
                app.run_event_loop(shutdown_event)
        else:
            app.run_event_loop(shutdown_event)
            
    except KeyboardInterrupt:
        logger.info("Application shutting down...")
        print("\nShutting down application...")
        
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        print(f"Error occurred: {e}")
        
    finally:
        shutdown_app(hotkey_listener, state_manager, logger)
        cleanup_pid_file(instance_name)

if __name__ == "__main__":
    main()
