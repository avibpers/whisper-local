# platform/windows/input_watch.py
# Reports three things to its listeners (auto_dictation.py, delayed_send.py):
# "a text field got focus", "the user is typing" and "the user clicked" (not
# on Koli's own windows). A hook thread pumps Windows messages for a focus
# WinEvent hook and low-level keyboard and mouse hooks; a worker thread asks
# UI Automation what the focused element is, and which window a click landed
# on (never from inside a hook callback, which Windows forbids), and calls
# back. One set of hooks serves every listener. Nothing here knows about Koli
# state.
# macOS mirror: platform/macos/input_watch.py (no-op for now).
import ctypes
import ctypes.wintypes as wt
import logging
import os
import queue
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────
EVENT_OBJECT_FOCUS = 0x8005
WINEVENT_OUTOFCONTEXT = 0x0000
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN = 0x0201, 0x0204, 0x0207
LLMHF_INJECTED = 0x01
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x10
LLKHF_ALTDOWN = 0x20
GA_ROOT = 2
VK_CONTROL, VK_LWIN, VK_RWIN = 0x11, 0x5B, 0x5C

# UI Automation ids (UIAutomationClient.h)
UIA_COMBOBOX = 50003
UIA_EDIT = 50004
UIA_DOCUMENT = 50030
UIA_VALUE_IS_READONLY = 30046
UIA_VALUE_PATTERN_ID = 10002
UIA_TEXT_PATTERN_ID = 10014
UIA_TEXT_PATTERN2_ID = 10024
UIA_ENDPOINT_START = 0
UIA_ENDPOINT_END = 1
UIA_UNIT_CHARACTER = 0

FOCUS_SETTLE_SECONDS = 0.12   # focus storms (a window opening) collapse to the last element
TYPING_REPEAT_SECONDS = 0.25  # one typing report per burst, not per key

# Keys that are never "typing": modifiers, navigation, function and lock keys,
# media keys, Escape (the cancel hotkey handles it) and the menu key.
_MODIFIER_VKS = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, VK_LWIN, VK_RWIN}
_NOT_TYPING_VKS = _MODIFIER_VKS | {
    0x13, 0x14, 0x1B, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2F,
    0x5D, 0x90, 0x91,
} | set(range(0x70, 0x88)) | set(range(0xA6, 0xB8))


# Pure decision, importable on any OS for the tests. `flags` is the hook's
# KBDLLHOOKSTRUCT.flags; Ctrl and Win are read separately since the struct
# only carries Alt.
def classify_key(vk: int, flags: int, ctrl_down: bool = False, win_down: bool = False) -> bool:
    if flags & LLKHF_INJECTED:      # Koli's own paste, Enter and live typing
        return False
    if flags & LLKHF_ALTDOWN or ctrl_down or win_down:
        return False                # shortcuts and hotkeys
    if vk in _NOT_TYPING_VKS:
        return False
    return True


# ── Win32 bindings (resolved lazily so importing never touches user32) ───────
_user32 = None
_kernel32 = None
_WinEventProc = None
_KeyboardProc = None


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [('vkCode', wt.DWORD), ('scanCode', wt.DWORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('dwExtraInfo', ctypes.c_void_p)]


# Pure decision, like classify_key: which button a low-level mouse message
# pressed, or None for moves, releases, wheels and injected input.
_CLICKS = {WM_LBUTTONDOWN: 'left button', WM_RBUTTONDOWN: 'right button', WM_MBUTTONDOWN: 'middle button'}


def classify_click(message: int, flags: int) -> Optional[str]:
    if flags & LLMHF_INJECTED:
        return None
    return _CLICKS.get(message)


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [('pt', wt.POINT), ('mouseData', wt.DWORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('dwExtraInfo', ctypes.c_void_p)]


def _bind():
    global _user32, _kernel32, _WinEventProc, _KeyboardProc
    if _user32 is not None:
        return
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _WinEventProc = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
    _KeyboardProc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
    _user32.SetWinEventHook.restype = wt.HANDLE
    _user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, _WinEventProc, wt.DWORD, wt.DWORD, wt.DWORD]
    _user32.UnhookWinEvent.argtypes = [wt.HANDLE]
    _user32.SetWindowsHookExW.restype = wt.HHOOK
    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _KeyboardProc, wt.HINSTANCE, wt.DWORD]
    _user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    _user32.CallNextHookEx.restype = ctypes.c_ssize_t
    _user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    _user32.WindowFromPoint.restype = wt.HWND
    _user32.WindowFromPoint.argtypes = [wt.POINT]
    _user32.GetAncestor.restype = wt.HWND
    _user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    _kernel32.GetModuleHandleW.restype = wt.HMODULE
    _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]


def _root_pid(hwnd: int) -> int:
    try:
        root = _user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


# ── UI Automation probe ──────────────────────────────────────────────────────
class _Probe:
    # One COM client per worker thread. comtypes generates the UIAutomation
    # wrapper module on first use; if that fails (read-only install) every
    # probe reports "not editable" with the reason in the log.
    def __init__(self):
        self.uia = None
        self.uiac = None
        self.error = ''
        try:
            import comtypes
            import comtypes.client
            # comtypes initialises COM on whichever thread first imports it
            # (single-threaded apartment). On any other thread this call is
            # needed; where it already happened it fails harmlessly.
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except OSError:
                pass
            comtypes.client.GetModule('UIAutomationCore.dll')
            from comtypes.gen import UIAutomationClient as uiac
            self.uiac = uiac
            self.uia = comtypes.client.CreateObject(uiac.CUIAutomation, interface=uiac.IUIAutomation)
        except Exception as e:
            self.error = str(e)
            logger.warning(f"Auto-dictation: UI Automation unavailable, fields will not be detected ({e})")

    def focused(self, hwnd: int) -> dict:
        info = {'id': (hwnd,), 'editable': False, 'password': False, 'hwnd': hwnd,
                'root_pid': _root_pid(hwnd), 'exe': _foreground_exe(), 'rect': None, 'why': ''}
        if self.uia is None:
            info['why'] = f'UI Automation unavailable: {self.error}'
            return info
        try:
            el = self.uia.GetFocusedElement()
            if el is None:
                info['why'] = 'no focused element'
                return info
            try:
                runtime_id = tuple(int(x) for x in (el.GetRuntimeId() or ()))
                if runtime_id:
                    info['id'] = runtime_id
            except Exception:
                pass
            native = int(el.CurrentNativeWindowHandle or 0)
            if native:
                info['hwnd'] = native
                info['root_pid'] = _root_pid(native)
            control_type = int(el.CurrentControlType)
            info['password'] = bool(el.CurrentIsPassword)
            # Where the field is on screen. Some apps re-create a box's DOM node
            # on every re-render, which changes its runtime id; the rectangle
            # is what tells the coordinator it is still the same field.
            try:
                r = el.CurrentBoundingRectangle
                info['rect'] = (int(r.left), int(r.top), int(r.right), int(r.bottom))
            except Exception:
                pass
            if not el.CurrentIsEnabled:
                info['why'] = 'disabled'
                return info
            read_only = _variant_bool(el, UIA_VALUE_IS_READONLY)
            if control_type in (UIA_EDIT, UIA_DOCUMENT):
                info['editable'] = read_only is not True
            elif control_type == UIA_COMBOBOX:
                info['editable'] = read_only is False
            if not info['editable']:
                info['why'] = f'control type {control_type}' + (', read-only' if read_only else '')
        except Exception as e:
            info['why'] = f'probe failed: {e}'
        return info

    # Text immediately before the caret in the focused editable field, or ''.
    # Never reads password or read-only controls. Tries TextPattern2 (exact caret),
    # then TextPattern selection (Chromium/Electron/Office), then ValuePattern.
    def text_before_cursor(self, max_chars: int = 300) -> str:
        if self.uia is None or self.uiac is None or max_chars <= 0:
            return ''
        try:
            el = self.uia.GetFocusedElement()
            if el is None or not el.CurrentIsEnabled or bool(el.CurrentIsPassword):
                return ''
            control_type = int(el.CurrentControlType)
            read_only = _variant_bool(el, UIA_VALUE_IS_READONLY)
            if control_type in (UIA_EDIT, UIA_DOCUMENT):
                if read_only is True:
                    return ''
            elif control_type == UIA_COMBOBOX:
                if read_only is not False:
                    return ''
            else:
                return ''

            # 1. TextPattern2: exact caret position in Win32/RichEdit/Chromium
            text = self._text_via_caret(el, max_chars)
            if text is not None:
                return text
            # 2. TextPattern: selection start when TextPattern2 isn't exposed
            text = self._text_via_selection(el, max_chars)
            if text is not None:
                return text
            # 3. ValuePattern: whole field tail (accurate when appending at end)
            return self._text_via_value(el, max_chars)
        except Exception as e:
            logger.debug(f"Read text before cursor failed: {e}")
            return ''

    def _slice_before_range(self, text_range, max_chars: int) -> Optional[str]:
        if text_range is None:
            return None
        before = text_range.Clone()
        before.MoveEndpointByRange(UIA_ENDPOINT_END, text_range, UIA_ENDPOINT_START)
        before.MoveEndpointByUnit(UIA_ENDPOINT_START, UIA_UNIT_CHARACTER, -max_chars)
        raw = before.GetText(max_chars)
        return raw if isinstance(raw, str) else ''

    def _text_via_caret(self, el, max_chars: int) -> Optional[str]:
        try:
            ptr = el.GetCurrentPattern(UIA_TEXT_PATTERN2_ID)
            if not ptr:
                return None
            tp2 = ptr.QueryInterface(self.uiac.IUIAutomationTextPattern2)
            res = tp2.GetCaretRange()
            caret_range = res[1] if isinstance(res, tuple) else res
            return self._slice_before_range(caret_range, max_chars)
        except Exception:
            return None

    def _text_via_selection(self, el, max_chars: int) -> Optional[str]:
        try:
            ptr = el.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
            if not ptr:
                return None
            tp = ptr.QueryInterface(self.uiac.IUIAutomationTextPattern)
            sel = tp.GetSelection()
            if sel is None or sel.Length <= 0:
                return None
            return self._slice_before_range(sel.GetElement(0), max_chars)
        except Exception:
            return None

    def _text_via_value(self, el, max_chars: int) -> str:
        try:
            ptr = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            if not ptr:
                return ''
            vp = ptr.QueryInterface(self.uiac.IUIAutomationValuePattern)
            val = vp.CurrentValue
            return val[-max_chars:] if isinstance(val, str) else ''
        except Exception:
            return ''


def _variant_bool(element, property_id: int):
    try:
        value = element.GetCurrentPropertyValue(property_id)
    except Exception:
        return None
    if value is None or value == '':
        return None
    return bool(value)


def _foreground_exe() -> str:
    try:
        from .foreground import get_foreground_app
        return (get_foreground_app() or {}).get('exe', '') or ''
    except Exception:
        return ''


# ── The watcher ──────────────────────────────────────────────────────────────
class _Watcher:
    # `wants_focus` says whether any listener cares about focus; when none does
    # (only the delayed send is listening), the UI Automation probe is skipped.
    # `wants_click` likewise: the mouse hook reports nothing unless a listener
    # asked for clicks.
    def __init__(self, on_focus: Callable[[dict], None], on_typing: Callable[..., None],
                 wants_focus: Callable[[], bool], on_click: Optional[Callable[..., None]] = None,
                 wants_click: Optional[Callable[[], bool]] = None):
        self.on_focus = on_focus
        self.on_typing = on_typing
        self.wants_focus = wants_focus
        self.on_click = on_click or (lambda button='': None)
        self.wants_click = wants_click or (lambda: False)
        self._events: "queue.Queue" = queue.Queue()
        self._hook_thread: Optional[threading.Thread] = None
        self._worker: Optional[threading.Thread] = None
        self._hook_thread_id = 0
        self._ready = threading.Event()
        self._failed = ''
        self._stopping = False
        self._last_typing = 0.0
        # The callbacks must outlive the hooks; Windows holds raw pointers.
        self._focus_proc = None
        self._key_proc = None
        self._mouse_proc = None

    def start(self) -> bool:
        _bind()
        self._hook_thread = threading.Thread(target=self._pump, name='auto-dictation-hooks', daemon=True)
        self._hook_thread.start()
        self._worker = threading.Thread(target=self._work, name='auto-dictation-probe', daemon=True)
        self._worker.start()
        self._ready.wait(3.0)
        if self._failed:
            self.stop()
            raise RuntimeError(self._failed)
        return self._ready.is_set()

    def stop(self):
        self._stopping = True
        if self._hook_thread_id:
            _user32.PostThreadMessageW(self._hook_thread_id, WM_QUIT, 0, 0)
        self._events.put(('quit',))
        for t in (self._hook_thread, self._worker):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(2.0)

    # Hook thread: install both hooks, pump until WM_QUIT.
    def _pump(self):
        self._hook_thread_id = _kernel32.GetCurrentThreadId()
        focus_hook = key_hook = mouse_hook = None
        try:
            self._focus_proc = _WinEventProc(self._on_win_event)
            focus_hook = _user32.SetWinEventHook(EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS, None,
                                                 self._focus_proc, 0, 0, WINEVENT_OUTOFCONTEXT)
            if not focus_hook:
                raise OSError('SetWinEventHook failed')
            self._key_proc = _KeyboardProc(self._on_key)
            key_hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._key_proc,
                                                 _kernel32.GetModuleHandleW(None), 0)
            if not key_hook:
                raise OSError(f'keyboard hook failed ({ctypes.get_last_error()})')
            # Clicks only matter to the delayed send; without them focus and
            # typing still work, so a failed mouse hook is not fatal.
            self._mouse_proc = _KeyboardProc(self._on_mouse)   # LowLevelMouseProc has the same signature
            mouse_hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc,
                                                   _kernel32.GetModuleHandleW(None), 0)
            if not mouse_hook:
                logger.warning(f"Mouse hook unavailable ({ctypes.get_last_error()}): a click won't cancel an auto-send")
            self._ready.set()
            msg = wt.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as e:
            self._failed = str(e)
            self._ready.set()
        finally:
            if mouse_hook:
                _user32.UnhookWindowsHookEx(mouse_hook)
            if key_hook:
                _user32.UnhookWindowsHookEx(key_hook)
            if focus_hook:
                _user32.UnhookWinEvent(focus_hook)

    def _on_win_event(self, hook, event, hwnd, id_object, id_child, thread_id, event_time):
        if event == EVENT_OBJECT_FOCUS and hwnd:
            self._events.put(('focus', int(hwnd)))

    def _on_key(self, code, wparam, lparam):
        try:
            if code >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                ctrl = bool(_user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                win = bool((_user32.GetAsyncKeyState(VK_LWIN) | _user32.GetAsyncKeyState(VK_RWIN)) & 0x8000)
                if classify_key(kb.vkCode, kb.flags, ctrl, win):
                    now = time.monotonic()
                    if now - self._last_typing >= TYPING_REPEAT_SECONDS:
                        self._last_typing = now
                        self._events.put(('typing', f'key 0x{kb.vkCode:02X} flags 0x{kb.flags:02X}'))
        except Exception:
            pass
        return _user32.CallNextHookEx(None, code, wparam, lparam)

    # Kept short: Windows drops a hook that is slow. Only the position goes
    # to the worker, which decides whose window it was.
    def _on_mouse(self, code, wparam, lparam):
        try:
            if code >= 0 and self.wants_click():
                ms = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                button = classify_click(wparam, ms.flags)
                if button:
                    self._events.put(('click', button, ms.pt.x, ms.pt.y))
        except Exception:
            pass
        return _user32.CallNextHookEx(None, code, wparam, lparam)

    # A click on one of Koli's own windows (the bubble's Cancel or Send now,
    # the app window) is Koli's business, not "I'll do it myself".
    def _report_click(self, button: str, x: int, y: int) -> None:
        try:
            hwnd = _user32.WindowFromPoint(wt.POINT(x, y))
            if hwnd and _root_pid(hwnd) == os.getpid():
                return
        except Exception:
            pass
        self._call(self.on_click, button)

    # Worker thread: let a focus storm settle, probe the last element, report.
    def _work(self):
        probe = _Probe()
        while not self._stopping:
            item = self._events.get()
            if item[0] == 'quit':
                break
            if item[0] == 'typing':
                self._call(self.on_typing, item[1])
                continue
            if item[0] == 'click':
                self._report_click(*item[1:])
                continue
            hwnd = item[1]
            deadline = time.monotonic() + FOCUS_SETTLE_SECONDS
            quit_seen = False
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    later = self._events.get(timeout=remaining)
                except queue.Empty:
                    break
                if later[0] == 'quit':
                    quit_seen = True
                    break
                if later[0] == 'typing':
                    self._call(self.on_typing, later[1])
                elif later[0] == 'click':
                    self._report_click(*later[1:])
                elif later[0] == 'focus':
                    hwnd = later[1]
            if quit_seen:
                break
            if not self.wants_focus():
                continue
            info = probe.focused(hwnd)
            if not info['editable']:
                logger.debug(f"Auto-dictation: focus in {info['exe'] or '?'} is not a text field ({info['why']})")
            self._call(self.on_focus, info)

    def _call(self, fn, *args):
        try:
            fn(*args)
        except Exception as e:
            logger.debug(f"Auto-dictation callback failed: {e}")


# ── Listeners ────────────────────────────────────────────────────────────────
_watcher: Optional[_Watcher] = None
_listeners: dict = {}          # token -> (on_focus, on_typing, on_click), each may be None
_next_token = 1
_lock = threading.Lock()


def _dispatch_focus(info: dict) -> None:
    for on_focus, _, _ in list(_listeners.values()):
        if on_focus is not None:
            on_focus(info)


def _dispatch_typing(key: str = '') -> None:
    for _, on_typing, _ in list(_listeners.values()):
        if on_typing is not None:
            on_typing(key)


def _dispatch_click(button: str = '') -> None:
    for _, _, on_click in list(_listeners.values()):
        if on_click is not None:
            on_click(button)


def _wants_focus() -> bool:
    return any(on_focus is not None for on_focus, _, _ in list(_listeners.values()))


def _wants_click() -> bool:
    return any(on_click is not None for _, _, on_click in list(_listeners.values()))


# Platform contract: start(on_focus, on_typing, on_click=None) -> token (0 on
# failure), stop(token), is_running(). Any callback may be None. `on_typing`
# gets a short description of the key ("key 0x41"), so the console can say
# which key ended a recording when it was not what the user expected;
# `on_click` gets the button ("left button"). The hooks run while at least
# one listener is registered.
def start(on_focus: Optional[Callable[[dict], None]], on_typing: Optional[Callable[..., None]],
          on_click: Optional[Callable[..., None]] = None) -> int:
    global _watcher, _next_token
    with _lock:
        if _watcher is None:
            watcher = _Watcher(_dispatch_focus, _dispatch_typing, _wants_focus,
                               on_click=_dispatch_click, wants_click=_wants_click)
            if not watcher.start():
                return 0
            _watcher = watcher
        token = _next_token
        _next_token += 1
        _listeners[token] = (on_focus, on_typing, on_click)
        return token


def stop(token: int = 0) -> None:
    global _watcher
    with _lock:
        _listeners.pop(token, None)
        if _listeners:
            return
        watcher, _watcher = _watcher, None
    if watcher is not None:
        watcher.stop()


def is_running() -> bool:
    return _watcher is not None


_probe_local = threading.local()


def _thread_probe() -> _Probe:
    probe = getattr(_probe_local, 'probe', None)
    if probe is None:
        probe = _probe_local.probe = _Probe()
    return probe


# The focused element right now, without a listener: the dictation bubble
# asks where the text field is when a recording starts. One UI Automation
# object per calling thread (COM objects stay on their thread).
def probe_focused() -> dict:
    return _thread_probe().focused(ctypes.windll.user32.GetForegroundWindow())


# Text immediately before the cursor in the focused editable field (never
# password or read-only controls), or '' when unavailable.
def read_text_before_cursor(max_chars: int = 300) -> str:
    from ...utils import drop_lone_surrogates   # the slice may cut an emoji in half
    return drop_lone_surrogates(_thread_probe().text_before_cursor(max_chars))
