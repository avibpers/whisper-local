# ui/host.py
# Runs the app window and the floating bar (pywebview, WebView2 on Windows) on
# the main thread, and connects them to the running app:
#   - pushes engine events to the pages in small batches (~20 per second)
#   - keeps the bar from ever taking focus or showing a taskbar button
#   - hides the main window on close (the "closed" state is the bar)
#   - swaps the main window's title bar for the page's own (Windows)
#   - watches which app is in front, for the Live screen and app rules
#   - routes tray actions and second launches to the window
# Dictation never depends on the windows: if they fail, hotkeys keep working.

import json
import logging
import os
import queue
import threading
import time
from pathlib import Path

from ..settings import schema, simple_mode
from ..settings.appliers import Appliers
from ..settings.service import SettingsService
from . import win32
from .bridge import Bridge
from .events import get_bus, open_problems, publish
from .floating_bar import EDGE_MARGIN, FallbackToWindow, FloatingBar, bar_origin, dropped_spot, is_upright, panel_origin
from .tasks import get_task_manager

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / 'web'
APP_ICON = Path(__file__).resolve().parent.parent / 'platform' / 'windows' / 'assets' / 'koli-icon.ico'
APP_ID = 'Koli.App'
MAIN_TITLE = 'Koli'
BAR_TITLE = 'Koli · bubble'
PANEL_TITLE = 'Koli · meeting'
CHAT_TITLE = 'Koli · agent'
CHAT_SIZE = (360, 440)          # page pixels
CHAT_MARGIN = 16
CHAT_HIDE_DELAY = 2.5           # "Closed" stays this long
DESKTOP_FOLLOW_INTERVAL = 0.5   # seconds between checks that the panel and bubble are on your desktop
PANEL_HIDE_DELAY = 2.5
SUMMARY_READY_SECONDS = 30    # "Summary ready" with Open stays this long
SUMMARY_FAILED_SECONDS = 8    # "Summary didn't work" stays this long
SUMMARY_SKIPPED_SECONDS = 20  # "No summary" (too short, with Summarize anyway) stays this long


# After a meeting, the panel follows its automatic summary: (keep it shown,
# seconds until it hides or None to stay) for each phase the service sends.
def summary_panel_action(phase: str) -> tuple:
    if phase in ('waiting', 'countdown', 'writing'):
        return True, None
    if phase == 'skipped':
        return True, SUMMARY_SKIPPED_SECONDS
    if phase == 'ready':
        return True, SUMMARY_READY_SECONDS
    if phase == 'failed':
        return True, SUMMARY_FAILED_SECONDS
    return False, PANEL_HIDE_DELAY

# Topics each page cares about. Latest-wins topics are coalesced per batch.
BAR_TOPICS = {'state', 'bar', 'pipeline', 'notify', 'task', 'level', 'streaming_text', 'settings',
              'profile', 'window', 'auto_send', 'problem', 'meeting', 'meeting_shot', 'wake', 'agent',
              'live_words', 'usage'}
PANEL_TOPICS = {'meeting', 'meeting_turn', 'meeting_shot', 'meeting_summary', 'meeting_companion', 'settings', 'task', 'problem', 'usage'}
CHAT_TOPICS = {'chat', 'agent', 'settings'}
COALESCE = {'level', 'vad', 'foreground', 'streaming_text', 'live_words'}
PUSH_INTERVAL = 0.05


def ui_available() -> tuple:
    """(available, reason). The new UI needs pywebview and, on Windows, WebView2."""
    try:
        import webview  # noqa: F401
    except Exception as e:
        return False, f"pywebview is not installed ({e})"
    if win32.IS_WINDOWS and not win32.webview2_version():
        return False, "the Microsoft Edge WebView2 runtime is missing"
    if not (WEB_DIR / 'index.html').exists():
        return False, "the UI files are missing from the install"
    return True, ''


# Turns on WebView2's drag regions, so `app-region: drag` in the page acts as
# the title bar: native moving, snapping, double-click to maximize and the
# right-click window menu. pywebview has no option for it, so this wraps its
# WebView2 setup, which runs before the first page loads. Imported the way
# pywebview imports it (through its WinForms module). True when the wrapper is
# in place; _drag_regions_applied says whether WebView2 accepted the setting.
_drag_regions_applied = threading.Event()
# Each window's WebView2 wrapper, by pywebview window uid, caught in the same
# hook: print-to-PDF needs the CoreWebView2 that pywebview keeps to itself.
_chromes = {}


# Resizes the bubble or the panel, a WinForms window with the WebView2 docked
# inside. Resized straight from a page call's thread (pywebview gives each
# call its own), SetWindowPos raced the form's own layout and left the web
# view off the window: the menu's top cut off, then a 6 px tab whose page sat
# 1043 px below it, grey and deaf to the mouse until a recording resized it
# again (2026-10-29). So the resize runs in order on the window's own thread,
# and the web view is laid back over the whole window if it still strayed.
def _place_docked(window, hwnd, x, y, w, h):
    chrome = _chromes.get(getattr(window, 'uid', None))
    control = getattr(chrome, 'webview', None)
    if control is None:
        win32.place(hwnd, x, y, w, h)
        return

    def run():
        win32.place(hwnd, x, y, w, h)
        form = control.Parent
        if form is None:
            return
        if control.Left or control.Top or not control.Size.Equals(form.ClientSize):
            logger.debug(f"Web view off its window ({control.Left}, {control.Top}, {control.Width}x{control.Height} "
                         f"in {form.ClientSize.Width}x{form.ClientSize.Height}); laying it out again")
            form.PerformLayout()
            if control.Left or control.Top:
                control.Bounds = form.ClientRectangle
    try:
        from System import Action
        control.BeginInvoke(Action(run))
    except Exception as e:
        logger.debug(f"Resize on the window's thread failed ({e}); resizing directly")
        win32.place(hwnd, x, y, w, h)


def _enable_drag_regions() -> bool:
    if not win32.IS_WINDOWS:
        return False
    try:
        import webview.platforms.winforms  # noqa: F401  (loads edgechromium)
        from webview.platforms import edgechromium
    except Exception as e:
        logger.info(f"Custom title bar unavailable: {e}")
        return False
    original = edgechromium.EdgeChrome.on_webview_ready
    if getattr(original, 'koli_drag_regions', False):
        return True

    def on_webview_ready(chrome, sender, args):
        try:
            _chromes[chrome.pywebview_window.uid] = chrome
        except Exception:
            pass
        try:
            if args.IsSuccess:
                sender.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
                _drag_regions_applied.set()
        except Exception as e:
            logger.warning(f"WebView2 drag regions not enabled: {e}")
        return original(chrome, sender, args)

    on_webview_ready.koli_drag_regions = True
    edgechromium.EdgeChrome.on_webview_ready = on_webview_ready
    return True


# Stands in for the meeting service until it exists (or under --legacy-ui).
class _NoMeetings:
    def toggle(self):
        logger.info("Meeting mode is not running")


class _PageChannel:
    def __init__(self, name, topics=None):
        self.name = name
        self.topics = topics
        self.window = None
        self.ready = False
        self.queue = queue.SimpleQueue()


class UiHost:
    chat_hwnd = 0              # the conversation's window, once it exists
    _chat_hide_timer = None

    def __init__(self, ctx, open_page=None, dev=False, instance_name='Koli', notices=None):
        self.ctx = ctx
        # Startup problems to show once the window opens (see main.STARTUP_NOTICES).
        self.notices = list(notices or [])
        self.dev = dev
        self.instance_name = instance_name
        self.settings = SettingsService(ctx.config_manager, Appliers(ctx))
        ctx.settings = self.settings
        self.bridge = Bridge(self)
        self.main = _PageChannel('main')
        self.bar = _PageChannel('bar', BAR_TOPICS)
        self.panel = _PageChannel('meeting', PANEL_TOPICS)
        self.chat = _PageChannel('agent', CHAT_TOPICS)
        self.chat_hwnd = 0
        self._chat_hide_timer = None
        self.main_visible = False
        self.bar_enabled = True
        self.bar_hwnd = 0
        self.main_hwnd = 0
        self.mic_testing = False
        self.last_external = {}
        self._last_external_hwnd = 0
        self._quitting = False
        self._shutdown_event = None
        self._open_page = open_page
        self._open_at_start = open_page is not None
        self._bar_size = (6, 44)    # the resting tab, until the page reports its size
        self._bar_resting = True    # the page says when it is the resting tab
        self._bar_upright = None    # last shape told to the page
        self._bar_thin = None       # last corner style applied
        self._field_rect = None     # the text field the tab follows (physical px)
        self._recording_field = None  # the field a dictation with words in the bubble is for
        self._live_id = None        # the bubble session the page shows
        self._bar_pane = False      # the page shows your words (its own opacity)
        self._focus_token = 0       # input_watch listener while following
        self._drag = None           # window rect where a drag began
        self._drag_seq = 0          # newest drag message handled
        self._drag_lock = threading.Lock()
        self._last_pipeline = []
        self._state = {'state': 'idle', 'mode': 'dictate', 'paused': False}
        self._listener = None
        self._unsubscribe = None
        self._maximized = False
        self._drag_regions = False   # WebView2 treats `app-region: drag` as the title bar
        self.custom_frame = False    # the page draws the title bar and window buttons
        self._meeting_state = 'idle'  # last meeting state seen, for the tray and the panel
        self._summary_pending = False  # an ended meeting's summary is on its way: the panel stays
        self.panel_hwnd = 0
        self._panel_visible = False
        self._panel_collapsed = False
        self._panel_pill = (160, 36)     # the collapsed pill, until the page reports its size
        self._panel_drag = None
        self._panel_drag_seq = 0
        self._panel_hide_timer = None
        self._panel_shown_in_sharing = False

    @property
    def main_window(self):
        return self.main.window

    # ── Wiring into the app ──────────────────────────────────────────────────

    # Called before components are attached, so StateManager builds the bar
    # adapter instead of the Tk overlay.
    @staticmethod
    def overlay_factory(**kwargs):
        return FloatingBar(**kwargs)

    def attach(self):
        sm = self.ctx.state_manager
        bar = sm.level_overlay if isinstance(sm.level_overlay, FloatingBar) else None
        if bar is not None:
            bar.host = self
            self.ctx.bar = bar
        sm.fallback_window = FallbackToWindow(self)
        self.bar_enabled = bool(self.settings.get('overlay.enabled', True))
        # The dictation bubble asks the host about focus (live_session_flow.py).
        sm.bubble_has_focus = self.bubble_has_focus
        sm.bubble_focus = self

        # Tray and hotkey actions that change settings go through the settings
        # service, so every window hears about them and Undo works.
        svc = self.settings
        sm.set_language = lambda code: svc.set('whisper.language', code)['applied'] != 'unchanged'
        sm.update_transcription_mode = lambda value: svc.set('clipboard.auto_paste', bool(value))
        sm.request_model_change = lambda key: bool(svc.set('whisper.model', key))
        sm.set_overlay_position = lambda name: bool(svc.set('overlay.position', name))
        sm.set_audio_host = lambda name: bool(svc.set('audio.host', name))
        # Saved by name: device numbers move when devices come and go.
        sm.request_audio_device_change = lambda device_id, name=None: bool(
            svc.set('audio.input_device', 'default' if device_id == -1 else (name or device_id)))

        def activate(name):
            from ..services import rules
            rules.activate_profile(sm.profile_manager, sm.profile_layer, name)
            sm.system_tray.refresh_menu()
            publish('profile', {'active': name})
            return True
        sm.activate_profile = activate
        sm.profile_layer.attach(svc.appliers)

        tray = self.ctx.system_tray
        if tray is not None:
            tray.on_open = lambda page=None: self.show_main(page)
            tray.on_quit = self.quit
            tray.on_pause = lambda paused: self.bridge.dictation_pause(paused)
            # The service is built after attach(), so it is looked up at call time.
            tray.on_meeting_toggle = lambda: (getattr(self.ctx, 'meetings', None) or _NoMeetings()).toggle()
            tray.meeting_live = lambda: self._meeting_state in ('live', 'paused')
            tray.refresh_menu()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def run(self, shutdown_event):
        import webview
        self._shutdown_event = shutdown_event
        self._previous_foreground = win32.foreground()
        cfg = self.settings
        self._choose_initial_mode()
        win = cfg.get('ui.window') or {}
        theme_dark = self._is_dark()
        first_run = not cfg.get('ui.welcome_done', False)
        if first_run or cfg.get('ui.open_on_start', False):
            self._open_at_start = True
            if first_run and not self._open_page:
                self._open_page = 'welcome'

        self._unsubscribe = get_bus().subscribe('*', self._on_event)
        win32.on_console_close(self.quit)
        win32.set_app_id(APP_ID)
        self._drag_regions = _enable_drag_regions()

        self.main.window = webview.create_window(
            MAIN_TITLE, url=str(WEB_DIR / 'index.html'), js_api=self.bridge,
            width=int(win.get('width') or 1280), height=int(win.get('height') or 860),
            x=win.get('x'), y=win.get('y'), min_size=(940, 640), hidden=True,
            text_select=True, background_color='#171C20' if theme_dark else '#ECEFF1')
        self.main.window.events.loaded += lambda: self._on_loaded(self.main)
        self.main.window.events.closing += self._on_main_closing
        # A window left maximized opens maximized next time (on its first show).
        self._restore_maximized = bool(win.get('maximized'))
        self.main.window.events.maximized += lambda: self._remember_maximized(True)
        self.main.window.events.restored += lambda: self._remember_maximized(False)
        self.main.window.events.resized += lambda w, h: self._remember_geometry()
        self.main.window.events.moved += lambda x, y: self._remember_geometry()

        # The Koli icon on the window and its taskbar button (pywebview's
        # Windows backend reads `icon` too, not just GTK/Qt as documented).
        icon = str(APP_ICON) if win32.IS_WINDOWS and APP_ICON.exists() else None
        webview.start(self._on_started, http_server=True, debug=self.dev, private_mode=True, icon=icon)
        self._teardown()

    # The bubble and the meeting panel are created once the GUI loop runs.
    # Created before start, pywebview gives the main window 10 s to show
    # before making them, and a slow first WebView2 start (a busy machine)
    # left the app without either for the whole session.
    def _create_child_windows(self):
        import webview
        theme_dark = self._is_dark()
        bx, by = self._bar_geometry(*self._bar_size)[:2]
        # Hidden until it is a tool window (_on_loaded). A normal window left on
        # a desktop you switched away from is hidden by Windows, and once it
        # becomes a tool window Windows never gives it back, on any desktop.
        self.bar.window = webview.create_window(
            BAR_TITLE, url=str(WEB_DIR / 'bar.html'), js_api=self.bridge,
            width=self._bar_size[0], height=self._bar_size[1], x=bx, y=by,
            frameless=True, easy_drag=False, resizable=False, on_top=True, focus=False,
            min_size=(4, 4), shadow=False, background_color='#1E252B' if theme_dark else '#FFFFFF',
            hidden=True)
        self.bar.window.events.loaded += lambda: self._on_loaded(self.bar)

        pw, ph = self._panel_size()
        px, py = self._panel_geometry()[:2]
        self.panel.window = webview.create_window(
            PANEL_TITLE, url=str(WEB_DIR / 'meeting.html'), js_api=self.bridge,
            width=pw, height=ph, x=px, y=py, frameless=True, easy_drag=False, resizable=False, on_top=True,
            focus=False, min_size=(120, 30), shadow=False, background_color='#0B0E11', hidden=True)
        self.panel.window.events.loaded += lambda: self._on_loaded(self.panel)

        # The conversation with the agent (agent/chat.py): dragged from anywhere.
        if getattr(self, 'chat', None) is None:
            self.chat = _PageChannel('agent', CHAT_TOPICS)
        cx, cy = self._chat_geometry()[:2]
        self.chat.window = webview.create_window(
            CHAT_TITLE, url=str(WEB_DIR / 'agent.html'), js_api=self.bridge,
            width=CHAT_SIZE[0], height=CHAT_SIZE[1], x=cx, y=cy, frameless=True, easy_drag=True, resizable=False,
            on_top=True, focus=False, min_size=(200, 120), shadow=False, background_color='#0B0E11', hidden=True)
        self.chat.window.events.loaded += lambda: self._on_loaded(self.chat)

    # New installs start in Simple mode. Someone upgrading who already tuned
    # settings by hand starts in Advanced, where those settings are visible.
    def _choose_initial_mode(self):
        cm = self.ctx.config_manager
        overrides = cm.user_overrides()
        if 'ui' in overrides:
            return
        if simple_mode.is_existing_user(overrides):
            cm.set_path('ui.mode', 'advanced')
            cm.set_path('ui.welcome_done', True)
            logger.info("Existing settings found; starting the app window in Advanced mode")

    def _on_started(self):
        try:
            self._create_child_windows()
        except Exception as e:
            logger.error(f"The bubble and meeting panel could not be created: {e}", exc_info=True)
        threading.Thread(target=self._pump, daemon=True, name='ui-pump').start()
        threading.Thread(target=self._follow_desktops, daemon=True, name='ui-desktops').start()
        threading.Thread(target=self._watch_shutdown, daemon=True, name='ui-shutdown').start()
        threading.Thread(target=self._watch_foreground, daemon=True, name='ui-foreground').start()
        self.settings.start_watching()
        try:
            from .instance_ipc import InstanceListener
            self._listener = InstanceListener(self.instance_name, lambda page: self.show_main(page),
                                              on_quit=self.quit)
            self._listener.start()
        except Exception as e:
            logger.debug(f"Instance listener not started: {e}")
        if self._open_at_start:
            self.show_main(self._open_page)

    def _on_loaded(self, channel):
        channel.ready = True
        if channel is self.bar:
            self.bar_hwnd = win32.find_window(BAR_TITLE)
            win32.make_tool_window(self.bar_hwnd)
            self.place_bar()
            self._apply_bar_opacity()
            self._apply_follow_focus()
            if self.bar_enabled:
                win32.show_no_activate(self.bar_hwnd)
            # WebView2 takes focus when a page loads; give it back to whatever
            # the user was typing into (Phase 0, spike B).
            if not self.main_visible and self._previous_foreground:
                win32.restore_foreground(self._previous_foreground)
        elif channel is self.chat:
            self.chat_hwnd = win32.find_window(CHAT_TITLE)
            win32.make_tool_window(self.chat_hwnd)
            win32.round_corners(self.chat_hwnd)
            win32.exclude_from_capture(self.chat_hwnd, True)    # what you ask the AI stays off a shared screen
            self.place_chat()
            if self.ctx.state_manager.agent_chat.is_open():
                self._show_chat()
        elif channel is self.panel:
            self.panel_hwnd = win32.find_window(PANEL_TITLE)
            win32.make_tool_window(self.panel_hwnd)
            win32.round_corners(self.panel_hwnd)
            self.apply_panel_setting('meeting.panel.opacity')
            self.apply_capture_flags()
            self.place_panel()
            if self._meeting_state in ('offered', 'live', 'paused'):
                self._show_panel()
        else:
            self.main_hwnd = win32.find_window(MAIN_TITLE)
            win32.set_dark_title_bar(self.main_hwnd, self._is_dark())
            # Without drag regions the page couldn't move the window, so the
            # normal frame stays.
            if self._drag_regions and _drag_regions_applied.is_set() and not self.custom_frame:
                self.custom_frame = win32.remove_title_bar(self.main_hwnd)
                logger.info(f"Custom title bar: {'on' if self.custom_frame else 'off'}")
            publish('window', {'action': 'frame', **self.frame_state()})
            meetings = getattr(self.ctx, 'meetings', None)
            if meetings is not None:
                meetings.ui_ready()
        logger.info(f"UI page ready: {channel.name}")

    def _watch_shutdown(self):
        while not self._shutdown_event.wait(0.2):
            pass
        self.quit()

    # Restart Koli: a new copy waits for this one to close, then starts.
    def restart(self):
        from ..utils import relaunch_after_exit
        logger.info("Restarting Koli")
        if relaunch_after_exit():
            self.quit()

    def quit(self):
        if self._quitting:
            return
        self._quitting = True
        logger.info("Closing the app window")
        if self._shutdown_event is not None:
            self._shutdown_event.set()
        for channel in (self.bar, self.panel, self.chat, self.main):
            try:
                if channel.window is not None:
                    channel.window.destroy()
            except Exception:
                pass

    def _teardown(self):
        self.settings.stop_watching()
        try:
            self.ctx.config_manager.flush()
        except Exception:
            pass
        if self._listener:
            self._listener.stop()
        if self._focus_token:
            from ..platform import input_watch
            input_watch.stop(self._focus_token)
            self._focus_token = 0
        if self._unsubscribe:
            self._unsubscribe()
        if self.ctx.server is not None:
            self.ctx.server.stop()

    # ── Main window ──────────────────────────────────────────────────────────

    def show_main(self, page=None):
        if self.main.window is None:
            return
        self.main_visible = True
        if page:
            publish('window', {'action': 'navigate', 'page': page})
        try:
            self.main.window.show()
            if getattr(self, '_restore_maximized', False) or getattr(self, '_maximized', False):
                self._restore_maximized = False
                self.main.window.maximize()
            else:
                self.main.window.restore()
        except Exception as e:
            logger.debug(f"Show window failed: {e}")
        if self.main_hwnd:
            win32.restore_foreground(self.main_hwnd)
        self._push_now(self.main, [{'topic': 'window', 'payload': {'action': 'shown', 'page': page}}])

    def hide_main(self):
        self.main_visible = False
        try:
            self.main.window.hide()
        except Exception:
            pass
        if self.mic_testing:
            self.ctx.state_manager.audio_recorder.level_preview = False
            self.mic_testing = False

    # Follows the maximized/restored events, so it is right after a snap or
    # Win+Up too, not only after our own button.
    def toggle_maximize(self):
        if self._maximized:
            self.main.window.restore()
        else:
            self.main.window.maximize()

    # What the page needs to draw its title bar: whether to draw the window
    # buttons at all, and which icon the middle one shows.
    def frame_state(self):
        return {'custom': bool(self.custom_frame), 'maximized': bool(self._maximized)}

    def _on_main_closing(self):
        if self._quitting:
            return True
        # The close button hides the window; the bar (closed state) remains.
        threading.Thread(target=self.hide_main, daemon=True).start()
        return False

    def _remember_maximized(self, maximized):
        self._maximized = maximized
        publish('window', {'action': 'frame', **self.frame_state()})
        try:
            self.ctx.config_manager.set_path('ui.window.maximized', bool(maximized))
        except Exception:
            pass

    def _remember_geometry(self):
        w = self.main.window
        # The size to come back to is the normal one, not the maximized one.
        if w is None or not self.main_visible or getattr(self, '_maximized', False):
            return
        cm = self.ctx.config_manager
        try:
            cm.set_path('ui.window.width', int(w.width), save=False)
            cm.set_path('ui.window.height', int(w.height), save=False)
            cm.set_path('ui.window.x', int(w.x), save=False)
            cm.set_path('ui.window.y', int(w.y))
        except Exception:
            pass

    # The main window's page as a PDF at `path`, through WebView2's own
    # print-to-PDF (the page's print styles decide what is in it). Runs the
    # call on the window's thread and waits for the file. True when written.
    def print_pdf(self, path, timeout=60.0) -> bool:
        chrome = _chromes.get(getattr(self.main.window, 'uid', None))
        if chrome is None:
            raise RuntimeError('PDF export needs the app window (WebView2)')
        from System import Action
        started = {}

        def start():
            core = chrome.webview.CoreWebView2
            settings = core.Environment.CreatePrintSettings()
            settings.ShouldPrintBackgrounds = True
            settings.ShouldPrintHeaderAndFooter = False
            started['task'] = core.PrintToPdfAsync(str(path), settings)

        chrome.webview.Invoke(Action(start))
        task = started.get('task')
        deadline = time.monotonic() + timeout
        while task is not None and not task.IsCompleted and time.monotonic() < deadline:
            time.sleep(0.05)
        ok = bool(task is not None and task.IsCompleted and not task.IsFaulted and task.Result)
        logger.info(f"Meeting brief PDF {'written' if ok else 'failed'}: {path}")
        return ok

    # A file or folder dialog: one path, a list of paths with multiple=True,
    # or None when cancelled.
    def pick(self, kind, title, types=None, filename='', multiple=False):
        import webview
        dialog = {'folder': webview.FileDialog.FOLDER, 'open': webview.FileDialog.OPEN,
                  'save': webview.FileDialog.SAVE}[kind]
        kwargs = {}
        if types:
            kwargs['file_types'] = tuple(types)
        if filename:
            kwargs['save_filename'] = filename
        if multiple:
            kwargs['allow_multiple'] = True
        result = self.main.window.create_file_dialog(dialog, **kwargs)
        if not result:
            return None
        if multiple:
            return list(result) if isinstance(result, (list, tuple)) else [result]
        return result[0] if isinstance(result, (list, tuple)) else result

    # ── Floating bar ─────────────────────────────────────────────────────────

    # The spot you dragged the bubble to, or None while it is on no screen
    # (saved with other screens: at the desk, now over Remote Desktop). Then
    # the bubble takes bottom center here; the spot stays saved for later.
    def _custom_spot(self):
        x, y = self.settings.get('overlay.custom_x'), self.settings.get('overlay.custom_y')
        if x is None or y is None:
            return None
        spot = (int(x), int(y))
        return spot if win32.on_screen(spot) else None

    # Where the bubble goes for a page size of w x h, its physical size, and
    # whether the resting tab stands upright there (floating_bar has the rules).
    def _bar_geometry(self, w, h):
        scale = win32.dpi_scale(self.bar_hwnd) or 1.0
        size = (int(w * scale), int(h * scale))
        position = self.settings.get('overlay.position', 'right-edge') or 'right-edge'
        custom = self._custom_spot()
        field = self._recording_field or self._field_rect
        if field:
            area = win32.work_area(((field[0] + field[2]) // 2, (field[1] + field[3]) // 2))
        elif position == 'custom' and custom:
            area = win32.work_area(custom)
        else:
            area = win32.work_area()
        x, y = bar_origin(area, size, scale, position, custom=custom, field=field)
        return x, y, size, is_upright(position, custom, area, following=bool(field))

    # The tallest the bar may be (in page pixels) and still fit on screen with
    # its margins; the quick-actions menu scrolls past that.
    def _max_bar_height(self):
        left, top, right, bottom = win32.work_area()
        scale = win32.dpi_scale(self.bar_hwnd) or 1.0
        return max(20, int((bottom - top - 2 * int(EDGE_MARGIN * scale)) / scale))

    # The page reports its size after every change, and whether it is the
    # resting tab (which may be see-through).
    def resize_bar(self, width, height, resting=None, pane=False):
        width = max(4, min(width, 640))
        height = max(4, min(height, self._max_bar_height()))
        self._bar_size = (width, height)
        changed = bool(pane) != self._bar_pane
        self._bar_pane = bool(pane)
        if resting is not None and bool(resting) != self._bar_resting:
            self._bar_resting = bool(resting)
            changed = True
        if changed:
            self._apply_bar_opacity()
        self.place_bar()

    def place_bar(self):
        if not self.bar_hwnd or self._drag is not None:
            return
        w, h = self._bar_size
        x, y, size, upright = self._bar_geometry(w, h)
        _place_docked(self.bar.window, self.bar_hwnd, x, y, *size)
        # Small corners on the thin tab, the normal ones on the bubble.
        thin = min(w, h) < 16
        if thin != self._bar_thin:
            self._bar_thin = thin
            win32.round_corners(self.bar_hwnd, thin=thin)
        if upright != self._bar_upright:
            self._bar_upright = upright
            publish('bar', {'cmd': 'shape', 'upright': upright})

    # The resting tab and the pane with your words take their chosen
    # opacity; anything else is solid.
    def _apply_bar_opacity(self):
        if self._bar_resting:
            percent = self.settings.get('overlay.rest_opacity', 100) or 100
        elif self._bar_pane:
            percent = self.settings.get('overlay.live_opacity', 90) or 90
        else:
            percent = 100
        win32.set_opacity(self.bar_hwnd, percent / 100.0)

    # ── The dictation bubble: where it sits, and keyboard focus ──

    # A dictation with words in the bubble began: the bubble goes beside the
    # text field you are writing in, wherever it usually rests. It ended: back.
    def _on_live_words(self, snapshot):
        live_id = snapshot.get('id')
        if live_id == self._live_id:
            return
        self._live_id = live_id
        if live_id is None:
            if self._recording_field is not None:
                self._recording_field = None
                self.place_bar()
            return

        def probe():
            try:
                from ..platform import input_watch
                info = input_watch.probe_focused() if hasattr(input_watch, 'probe_focused') else {}
            except Exception as e:
                logger.debug(f"Bubble: field probe failed: {e}")
                info = {}
            rect = info.get('rect')
            if info.get('editable') and rect and rect[2] > rect[0] and info.get('root_pid') != os.getpid():
                self._recording_field = tuple(rect)
                self.place_bar()
        threading.Thread(target=probe, daemon=True, name='bubble-field').start()

    def bubble_has_focus(self) -> bool:
        return bool(self.bar_hwnd) and win32.foreground() == self.bar_hwnd

    # You clicked into the bubble's words: it takes the keyboard.
    def take(self):
        if not self.bar_hwnd:
            return
        win32.set_activatable(self.bar_hwnd, True)
        win32.restore_foreground(self.bar_hwnd)

    # Writing the text: the keyboard goes back to the app it is for. False
    # when that window is gone (the text then goes to the fallback window).
    def give_back(self, window) -> bool:
        if self.bar_hwnd:
            win32.set_activatable(self.bar_hwnd, False)
        hwnd = (window or {}).get('hwnd') or self._last_external_hwnd
        if not hwnd or not win32.is_window(hwnd):
            return False
        win32.restore_foreground(hwnd)
        time.sleep(0.15)
        return win32.foreground() == hwnd

    # ── Following the text field ──

    def _apply_follow_focus(self):
        from ..platform import input_watch
        want = bool(self.settings.get('overlay.follow_focus', False))
        if want and not self._focus_token:
            self._focus_token = input_watch.start(self._on_field_focus, None)
        elif not want and self._focus_token:
            input_watch.stop(self._focus_token)
            self._focus_token = 0
            self._field_rect = None
            self.place_bar()

    # A text field in another app got focus: the tab moves to its right end.
    # Anything else (a button, the desktop) leaves it at the last field.
    def _on_field_focus(self, info):
        rect = info.get('rect')
        if not info.get('editable') or info.get('password') or not rect or rect[2] <= rect[0]:
            return
        if info.get('root_pid') == os.getpid():
            return
        self._field_rect = tuple(rect)
        self.place_bar()

    # ── Dragging ──

    # The page numbers its drag messages; pywebview delivers each on its own
    # thread, so an older one arriving late is dropped. dx, dy are page pixels
    # from where the press began. The drop is remembered as the bubble's spot,
    # and a followed field gives way until the next one gets focus.
    def drag_bar(self, seq, dx, dy, done):
        if not self.bar_hwnd:
            return
        with self._drag_lock:
            if seq <= self._drag_seq:
                return
            self._drag_seq = seq
            if self._drag is None:
                self._drag = win32.window_rect(self.bar_hwnd)
            scale = win32.dpi_scale(self.bar_hwnd) or 1.0
            left, top, right, bottom = self._drag
            x, y = left + int(dx * scale), top + int(dy * scale)
            w, h = right - left, bottom - top
            win32.place(self.bar_hwnd, x, y, w, h)
            if not done:
                return
            self._drag = None
        area = win32.work_area((x + w // 2, y + h // 2))
        cx, cy = dropped_spot(area, (x, y, x + w, y + h), scale)
        self._field_rect = None
        cm = self.ctx.config_manager
        cm.set_path('overlay.custom_x', cx, save=False)
        cm.set_path('overlay.custom_y', cy)
        logger.info(f"Bubble moved to {cx}, {cy}")
        if self.settings.set('overlay.position', 'custom', source='app').get('applied') == 'unchanged':
            self.place_bar()

    def set_bar_enabled(self, enabled):
        self.bar_enabled = bool(enabled)
        if not self.bar_hwnd:
            return
        if enabled:
            win32.show_no_activate(self.bar_hwnd)
            self.place_bar()
        else:
            win32.hide(self.bar_hwnd)

    # ── Meeting panel ────────────────────────────────────────────────────────
    # A third window, built like the bubble: frameless, on top, never focused,
    # translucent, and (by default) invisible to screen sharing.

    def _panel_size(self):
        if self._panel_collapsed:
            return self._panel_pill
        cfg = self.settings
        return (max(240, int(cfg.get('meeting.panel.width', 380) or 380)),
                max(160, int(cfg.get('meeting.panel.height', 420) or 420)))

    def _panel_geometry(self):
        scale = win32.dpi_scale(self.panel_hwnd) or 1.0
        w, h = self._panel_size()
        size = (int(w * scale), int(h * scale))
        position = self.settings.get('meeting.panel.position', 'right-edge') or 'right-edge'
        cx, cy = self.settings.get('meeting.panel.custom_x'), self.settings.get('meeting.panel.custom_y')
        custom = (int(cx), int(cy)) if cx is not None and cy is not None else None
        if custom and not win32.on_screen(custom):
            custom = None    # saved with other screens: the bubble's corner for now, the spot kept
        area = win32.work_area(custom) if position == 'custom' and custom else win32.work_area()
        x, y = panel_origin(area, size, scale, position, custom)
        return x, y, size

    # ── The conversation's window ─────────────────────────────────────────────
    # Bottom right of the screen, above the taskbar; drag it anywhere for now.

    def _chat_geometry(self):
        scale = win32.dpi_scale(self.chat_hwnd) or 1.0
        w, h = int(CHAT_SIZE[0] * scale), int(CHAT_SIZE[1] * scale)
        left, top, right, bottom = win32.work_area()
        margin = int(CHAT_MARGIN * scale)
        return max(left, right - w - margin), max(top, bottom - h - margin), (w, h)

    def place_chat(self):
        if not self.chat_hwnd:
            return
        x, y, size = self._chat_geometry()
        _place_docked(self.chat.window, self.chat_hwnd, x, y, *size)

    def _show_chat(self):
        if self._chat_hide_timer is not None:
            self._chat_hide_timer.cancel()
            self._chat_hide_timer = None
        if self.chat_hwnd:
            win32.show_no_activate(self.chat_hwnd)

    def _hide_chat(self):
        self._chat_hide_timer = None
        if self.chat_hwnd and not self.ctx.state_manager.agent_chat.is_open():
            win32.hide(self.chat_hwnd)

    # Shown when a conversation opens; hidden a moment after it ends.
    def _on_chat(self, payload):
        event = payload.get('event')
        if event == 'open':
            self.place_chat()
            self._show_chat()
        elif event == 'close':
            if self._chat_hide_timer is not None:
                self._chat_hide_timer.cancel()
            self._chat_hide_timer = threading.Timer(CHAT_HIDE_DELAY, self._hide_chat)
            self._chat_hide_timer.daemon = True
            self._chat_hide_timer.start()

    def place_panel(self):
        if not self.panel_hwnd or self._panel_drag is not None:
            return
        x, y, size = self._panel_geometry()
        _place_docked(self.panel.window, self.panel_hwnd, x, y, *size)

    def _show_panel(self):
        if self._panel_hide_timer is not None:
            self._panel_hide_timer.cancel()
            self._panel_hide_timer = None
        if not self.panel_hwnd:
            return
        self._panel_visible = True
        self.place_panel()
        win32.show_no_activate(self.panel_hwnd)
        self.place_panel()

    # Hidden a moment after the meeting ends, so "Saved" can be read.
    def _hide_panel_later(self, seconds: float = PANEL_HIDE_DELAY):
        if self._panel_hide_timer is not None:
            self._panel_hide_timer.cancel()
        self._panel_hide_timer = threading.Timer(seconds, self._hide_panel)
        self._panel_hide_timer.daemon = True
        self._panel_hide_timer.start()

    def _hide_panel(self):
        self._panel_hide_timer = None
        self._panel_visible = False
        self._panel_shown_in_sharing = False
        self.apply_capture_flags()
        if self.panel_hwnd:
            win32.hide(self.panel_hwnd)

    # The page's corner handle: a new size in page pixels, remembered.
    def resize_panel(self, width, height):
        cm = self.ctx.config_manager
        cm.set_path('meeting.panel.width', max(240, int(width)), save=False)
        cm.set_path('meeting.panel.height', max(160, int(height)))
        self.place_panel()

    # Collapsed to a pill: the page says how big the pill is.
    def set_panel_collapsed(self, collapsed, width=None, height=None):
        self._panel_collapsed = bool(collapsed)
        if width and height:
            self._panel_pill = (int(width), int(height))
        try:
            self.ctx.config_manager.set_path('meeting.panel.collapsed', self._panel_collapsed)
        except Exception:
            pass
        self.place_panel()

    # Like drag_bar: numbered moves from where the press began; the drop
    # becomes the panel's spot.
    def drag_panel(self, seq, dx, dy, done):
        if not self.panel_hwnd:
            return
        with self._drag_lock:
            if seq <= self._panel_drag_seq:
                return
            self._panel_drag_seq = seq
            if self._panel_drag is None:
                self._panel_drag = win32.window_rect(self.panel_hwnd)
            scale = win32.dpi_scale(self.panel_hwnd) or 1.0
            left, top, right, bottom = self._panel_drag
            x, y = left + int(dx * scale), top + int(dy * scale)
            w, h = right - left, bottom - top
            win32.place(self.panel_hwnd, x, y, w, h)
            if not done:
                return
            self._panel_drag = None
        cm = self.ctx.config_manager
        cm.set_path('meeting.panel.custom_x', x + w // 2, save=False)
        cm.set_path('meeting.panel.custom_y', y + h // 2)
        if self.settings.set('meeting.panel.position', 'custom', source='app').get('applied') == 'unchanged':
            self.place_panel()

    def apply_panel_setting(self, path):
        if not self.panel_hwnd:
            return
        if path == 'meeting.panel.opacity':
            percent = self.settings.get('meeting.panel.opacity', 85) or 85
            win32.set_opacity(self.panel_hwnd, max(0.4, min(1.0, percent / 100.0)))
        elif path == 'meeting.panel.hide_from_sharing':
            self.apply_capture_flags()
        else:
            self.place_panel()

    # Which of Koli's windows screen sharing may show.
    def apply_capture_flags(self):
        if self.panel_hwnd:
            hide = bool(self.settings.get('meeting.panel.hide_from_sharing', True)) and not self._panel_shown_in_sharing
            win32.exclude_from_capture(self.panel_hwnd, hide)
        if self.bar_hwnd:
            win32.exclude_from_capture(self.bar_hwnd, bool(self.settings.get('overlay.hide_from_sharing', False)))

    # The panel's menu: show it to the others for this meeting only.
    def show_panel_in_sharing(self, on):
        self._panel_shown_in_sharing = bool(on)
        self.apply_capture_flags()

    # ── Actions that need the user's app in front ────────────────────────────

    def restore_external_foreground(self):
        if self._last_external_hwnd:
            win32.restore_foreground(self._last_external_hwnd)

    def paste_last(self):
        sm = self.ctx.state_manager
        if not sm.last_transcription:
            raise ValueError("Nothing dictated yet")
        if self.main_visible and self._last_external_hwnd:
            win32.restore_foreground(self._last_external_hwnd)
            time.sleep(0.2)
        return sm.paste_last_transcription()

    # ── Data for the pages ───────────────────────────────────────────────────

    def _is_dark(self):
        theme = self.settings.get('ui.theme', 'light')
        if theme == 'system':
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                    return winreg.QueryValueEx(k, 'AppsUseLightTheme')[0] == 0
            except Exception:
                return False
        return theme == 'dark'

    def current_state(self):
        sm = self.ctx.state_manager
        state = dict(self._state)
        try:
            state['state'] = sm.get_current_state()
        except Exception:
            pass
        state['paused'] = bool(sm.is_paused)
        return state

    def audio_info(self):
        sm = self.ctx.state_manager
        host = sm.get_current_audio_host()
        devices = sm.get_available_audio_devices(host)
        return {'host': host, 'hosts': [h['name'] for h in sm.get_available_audio_hosts()],
                'devices': devices, 'current': sm.audio_recorder.describe()}

    def models_list(self):
        from ..services import models as svc
        cm = self.ctx.config_manager
        return {'models': svc.list_models(self.ctx.model_registry, cm.get_path('whisper.model'),
                                          cm.get_path('whisper.models') or {}),
                'groups': [{'id': g, 'title': svc.GROUP_TITLES[g]} for g in svc.GROUP_ORDER],
                'streaming': list((cm.get_path('streaming.models') or {}).keys())}

    def simple_context(self):
        cm = self.ctx.config_manager
        return {'language': cm.get_path('whisper.language') or 'auto',
                'gpu': cm.get_path('whisper.device') == 'cuda' or cm.get_path('onboarding.gpu') == 'complete',
                'available_models': list((cm.get_path('whisper.models') or {}).keys())}

    def simple_answers(self):
        from ..services import system
        answers = simple_mode.from_settings(self.settings.get, self.simple_context())
        answers['startup'] = system.autostart_state().get('enabled', False)
        return answers

    def bootstrap(self, which):
        from ..utils import get_version
        from .log_stream import get_handler
        cm = self.ctx.config_manager
        data = {
            'version': get_version(),
            'platform': os.name,
            'settings': self.settings.snapshot(),
            'state': self.current_state(),
            'tasks': get_task_manager().list(),
            'pipeline': list(self._last_pipeline),
            'recent': self.ctx.state_manager.get_recent_transcriptions(),
            'foreground': self.last_external,
            'profile': self.ctx.state_manager.profile_manager.get_active(),
            'dev': self.dev,
            'notices': self.notices,
        }
        if which == 'main':
            data['schema'] = schema.export(lambda p: self.settings.has(p))
            data['logs'] = get_handler().tail(300)
            data['webview2'] = win32.webview2_version()
            data['undo'] = self.settings.can_undo()
            data['frame'] = self.frame_state()
            # Problems from while the window was closed still need to be seen.
            data['problems'] = open_problems()
            data['meeting'] = self._meeting_payload()
        elif which == 'meeting':
            state = self._meeting_payload()
            svc = getattr(self.ctx, 'meetings', None)
            data['meeting'] = state
            data['turns'] = svc.turns(state['id']) if svc and state.get('id') else []
            data['screenshots'] = svc.get(state['id']).get('screenshots', []) if svc and state.get('id') else []
        else:
            # The resting tab's shape where the bubble sits now, and the
            # meeting (a detected call counts down in the bubble too).
            data['upright'] = self._bar_geometry(*self._bar_size)[3]
            data['meeting'] = self._meeting_payload()
            live = getattr(self.ctx.state_manager, 'live', None)
            if live is not None and live.session is not None:
                data['live'] = live.session.snapshot()
        return data

    def _meeting_payload(self):
        svc = getattr(self.ctx, 'meetings', None)
        return svc.state() if svc else {'state': 'idle'}

    # ── Event pump ───────────────────────────────────────────────────────────

    def _on_event(self, topic, payload):
        if topic == 'state' and isinstance(payload, dict):
            self._state.update(payload)
        elif topic == 'pipeline' and isinstance(payload, dict):
            if payload.get('stage') == 'captured':
                self._last_pipeline = []
            self._last_pipeline.append(payload)
        elif topic == 'settings' and isinstance(payload, dict):
            self._on_setting(payload)
        elif topic == 'meeting' and isinstance(payload, dict):
            self._on_meeting_state(payload.get('state', 'idle'))
        elif topic == 'meeting_summary' and isinstance(payload, dict):
            self._on_summary_status(payload.get('phase', 'none'))
        elif topic == 'live_words' and isinstance(payload, dict):
            self._on_live_words(payload)
        elif topic == 'chat' and isinstance(payload, dict):
            self._on_chat(payload)
        item = {'topic': topic, 'payload': payload}
        self.main.queue.put(item)
        if topic in self.bar.topics:
            self.bar.queue.put(item)
        if topic in self.panel.topics:
            self.panel.queue.put(item)
        if topic in self.chat.topics:
            self.chat.queue.put(item)

    # A meeting began, paused or ended: the tray's item changes with it, and
    # the panel is shown for an offer and while live or paused, hidden a
    # moment after the end.
    def _on_meeting_state(self, state):
        changed = state != self._meeting_state
        self._meeting_state = state
        tray = self.ctx.system_tray
        if changed and tray is not None:
            try:
                tray.refresh_menu()
            except Exception:
                pass
        if state in ('offered', 'live', 'paused'):
            self._summary_pending = False
            self._show_panel()
        elif state == 'ended':
            self._hide_panel_later()
        elif state == 'idle' and self._panel_hide_timer is None and self._panel_visible and not self._summary_pending:
            self._hide_panel()

    # The ended meeting's summary: "Summarizing the meeting…" keeps the panel
    # up, "Summary ready" (with Open) stays a while, no summary lets it go.
    def _on_summary_status(self, phase: str):
        if self._meeting_state in ('offered', 'live', 'paused'):
            return     # a new call took the panel over
        show, hide_after = summary_panel_action(phase)
        self._summary_pending = show and hide_after is None
        if show:
            self._show_panel()
        if hide_after is not None:
            self._hide_panel_later(hide_after)

    def _on_setting(self, payload):
        path = payload.get('path', '')
        if path == 'ui.theme' and self.main_hwnd:
            win32.set_dark_title_bar(self.main_hwnd, self._is_dark())
        if path == 'overlay.position':
            self.place_bar()
        elif path == 'overlay.follow_focus':
            self._apply_follow_focus()
        elif path in ('overlay.rest_opacity', 'overlay.live_opacity'):
            self._apply_bar_opacity()
        elif path == 'overlay.hide_from_sharing':
            self.apply_capture_flags()
        elif path.startswith('meeting.panel.'):
            self.apply_panel_setting(path)
        tray = self.ctx.system_tray
        if tray is not None and path.split('.')[0] in ('whisper', 'clipboard', 'audio', 'overlay'):
            try:
                tray.refresh_menu()
            except Exception:
                pass

    # The meeting panel and the bubble on every virtual desktop: twice a
    # second, either one Windows left on a desktop you switched away from
    # moves to the one you're on (ui/win32.follow_current_desktop). The same
    # check notices the screens changing (Remote Desktop connecting or
    # ending, a monitor or resolution change) and fits both on the new ones.
    def _follow_desktops(self):
        layout = win32.screen_layout()
        while not self._quitting:
            time.sleep(DESKTOP_FOLLOW_INTERVAL)
            moved = win32.follow_current_desktop([self.panel_hwnd, self.bar_hwnd])
            if moved:
                logger.debug(f"Moved {len(moved)} window(s) to the current virtual desktop")
            now = win32.screen_layout()
            if now != layout:
                layout = now
                logger.info(f"Screens changed ({len(now)} now): placing the bubble and the meeting panel again")
                self.place_bar()
                self.place_panel()

    def _pump(self):
        while not self._quitting:
            time.sleep(PUSH_INTERVAL)
            self._sample_levels()
            for channel in (self.bar, self.panel, self.chat, self.main):
                if not channel.ready:
                    continue
                if channel is self.main and not self.main_visible:
                    # Keep only what a page needs on reopen; it re-bootstraps.
                    self._drain(channel)
                    continue
                batch = self._drain(channel)
                if batch:
                    self._push_now(channel, batch)

    def _sample_levels(self):
        sm = self.ctx.state_manager
        try:
            recorder = sm.audio_recorder
            recording = recorder.get_recording_status()
        except Exception:
            return
        if recording or self.mic_testing:
            publish('level', {'level': round(recorder.get_current_level(), 4)})
            vad = getattr(recorder, 'continuous_vad', None)
            if recording and vad is not None:
                publish('vad', vad.snapshot())

    def _drain(self, channel):
        items, latest = [], {}
        try:
            while True:
                item = channel.queue.get_nowait()
                if item['topic'] in COALESCE:
                    latest[item['topic']] = item
                else:
                    items.append(item)
        except queue.Empty:
            pass
        logs = [i for i in items if i['topic'] == 'log']
        if len(logs) > 300:
            drop = set(id(i) for i in logs[:-300])
            items = [i for i in items if id(i) not in drop]
        return items + list(latest.values())

    def _push_now(self, channel, batch):
        try:
            script = 'window.wl && window.wl.receive(' + json.dumps(batch, default=str) + ')'
            runner = getattr(channel.window, 'run_js', None) or channel.window.evaluate_js
            runner(script)
        except Exception as e:
            logger.debug(f"Push to {channel.name} failed: {e}")

    # ── Foreground app ───────────────────────────────────────────────────────

    def _watch_foreground(self):
        from ..platform import foreground
        sm = self.ctx.state_manager
        last_key = None
        while not self._quitting:
            time.sleep(0.5)
            hwnd = win32.foreground()
            if not hwnd or win32.is_own_window(hwnd):
                continue
            self._last_external_hwnd = hwnd
            try:
                info = foreground.get_foreground_app() or {}
            except Exception:
                continue
            key = (info.get('exe'), info.get('title'))
            if key == last_key:
                continue
            last_key = key
            rule = None
            try:
                matched = sm.app_rules.match_for(info.get('exe') or '', info.get('title') or '')
                if matched:
                    rule = matched.get('id') or ', '.join(map(str, matched.get('match') or []))
            except Exception:
                pass
            self.last_external = {'exe': info.get('exe', ''), 'title': info.get('title', ''), 'rule': rule}
            publish('foreground', self.last_external)
