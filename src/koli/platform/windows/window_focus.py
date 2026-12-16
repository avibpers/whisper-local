# platform/windows/window_focus.py
# Sends a voice command's keys somewhere other than the app in front: to a
# chosen app's window, or to "windows", an invisible Koli window that ignores
# keys, so only Windows' own shortcuts and other programs' global shortcuts
# react. Focus goes back to where the user was. Also lists the open apps for
# the command editor's picker, and brings up a window by name ("app Soul").
# macOS mirror: platform/macos/window_focus.py.
#
# The desktop is not used as the "no app" target on purpose: it acts on
# Ctrl+Shift+1..4 (icon size) and Delete, F2, Ctrl+Shift+N...

import ctypes
import ctypes.wintypes as wt
import logging
import os
import re
import threading
import time
import uuid

from ...utils import normalize_spoken
from . import keyboard

logger = logging.getLogger(__name__)

# Own DLL handles, so the argtypes set here can't change how other modules'
# calls through ctypes.windll behave.
_user32 = ctypes.WinDLL('user32', use_last_error=True)
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
_dwmapi = ctypes.WinDLL('dwmapi')

SEND_TO_WINDOWS = 'windows'
FOCUS_SETTLE_SECONDS = 0.08    # the new window takes the keyboard
KEYS_SETTLE_SECONDS = 0.15     # the target reads the keys before focus leaves
FOREGROUND_WAIT_SECONDS = 0.3
# How long after a round trip its focus reports may still arrive (they come
# through the focus watcher's queue, a little late).
FOCUS_REPORT_GRACE_SECONDS = 0.6
# How long a desktop switcher (Ctrl+Win+Right, or a tool's own keys) may take
# to move to another virtual desktop after its keys are pressed.
DESKTOP_SWITCH_WAIT_SECONDS = 0.4
# Between two desktop-switch key presses, so Windows finishes one slide first.
DESKTOP_KEY_GAP_SECONDS = 0.15

GWL_EXSTYLE = -20
GW_OWNER = 4
SW_RESTORE = 9
SW_SHOWNOACTIVATE = 4
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
LWA_ALPHA = 0x2
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x1
WM_CLOSE = 0x0010
WM_SYSCOMMAND = 0x0112
SC_CLOSE = 0xF060
SC_KEYMENU = 0xF100

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
ENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

_user32.GetForegroundWindow.restype = wt.HWND
_user32.SetForegroundWindow.argtypes = [wt.HWND]
_user32.BringWindowToTop.argtypes = [wt.HWND]
_user32.IsIconic.argtypes = [wt.HWND]
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.IsWindowVisible.argtypes = [wt.HWND]
_user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
_user32.GetWindow.restype = wt.HWND
_user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.GetWindowTextLengthW.argtypes = [wt.HWND]
_user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_user32.GetWindowThreadProcessId.restype = wt.DWORD
_user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
_user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t
_user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
_user32.CreateWindowExW.restype = wt.HWND
_user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.COLORREF, wt.BYTE, wt.DWORD]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
_kernel32.GetModuleHandleW.restype = wt.HMODULE
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
_dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD]


# ── Open apps ────────────────────────────────────────────────────────────────

def _exe_of(hwnd) -> str:
    pid = wt.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value or pid.value == os.getpid():
        return ''
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wt.DWORD(520)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ''
    finally:
        _kernel32.CloseHandle(handle)


# A window the user would call an app: visible, titled, not a tool or owned
# popup, and not one of the hidden "cloaked" windows modern apps keep around.
# Windows on another virtual desktop are cloaked too: `every_desktop` keeps them.
def _is_app_window(hwnd, every_desktop: bool = False) -> bool:
    if not _user32.IsWindowVisible(hwnd) or not _user32.GetWindowTextLengthW(hwnd):
        return False
    if _user32.GetWindow(hwnd, GW_OWNER) or _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
        return False
    cloaked = wt.DWORD()
    _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return not cloaked.value or (every_desktop and not _on_current_desktop(hwnd))


# A window's class name ('' when Windows can't say).
def _class_of(hwnd) -> str:
    name = ctypes.create_unicode_buffer(256)
    try:
        return name.value if _user32.GetClassNameW(hwnd, name, 256) else ''
    except Exception:
        return ''


# Every app window as (hwnd, exe, title), the most recently used first.
def _app_windows(every_desktop: bool = False) -> list:
    found = []

    def visit(hwnd, _):
        if _is_app_window(hwnd, every_desktop):
            exe = _exe_of(hwnd)
            if exe:
                length = _user32.GetWindowTextLengthW(hwnd)
                title = ctypes.create_unicode_buffer(length + 1)
                _user32.GetWindowTextW(hwnd, title, length + 1)
                found.append((hwnd, exe, title.value))
        return True
    _user32.EnumWindows(ENUMPROC(visit), 0)
    return found


# The open apps for the picker: [{'exe': 'chrome.exe', 'title': '...'}], one
# per app, the most recently used first. Koli's own windows are left out.
def open_apps() -> list:
    apps = {}
    for _, exe, title in _app_windows():
        apps.setdefault(exe, {'exe': exe, 'title': title})
    return list(apps.values())


def _find_app(exe: str):
    wanted = exe if exe.endswith('.exe') else exe + '.exe'
    return next((hwnd for hwnd, name, _ in _app_windows() if name == wanted), None)


# ── Opening a window by name ─────────────────────────────────────────────────
# "app Soul" or "app Cursor". A title reads "<document> - <main name> - <app>",
# and only the main name and the app count: a document or chat that happens to
# mention the name is not the window you meant.

_TITLE_SEPARATOR = re.compile(r'\s+[-–—]\s+')


# The names a window answers to: its .exe, the app in its title, its main name.
def _names_of(exe: str, title: str) -> list:
    parts = _TITLE_SEPARATOR.split(title)
    main = parts[-2] if len(parts) >= 3 else parts[0]
    return [exe[:-4] if exe.endswith('.exe') else exe, parts[-1], main]


# The window `name` opens, or None: the most recently used one with that name,
# from any desktop. The one already in front only when it's the only one, so
# saying it again moves on to the next. A name may be the start of a word.
def find_window(name: str):
    wanted = re.compile(r'(?<!\w)' + re.escape(normalize_spoken(name)))
    matches = [hwnd for hwnd, exe, title in _app_windows(every_desktop=True)
               if any(wanted.search(normalize_spoken(part)) for part in _names_of(exe, title))]
    if not matches:
        return None
    front = _user32.GetForegroundWindow()
    return next((hwnd for hwnd in matches if hwnd != front), matches[0])


# Brings up the window `name` opens. Raises LookupError, with a message for the
# user, when there is none or Windows refuses.
def open_window(name: str) -> None:
    hwnd = find_window(name)
    if not hwnd:
        raise LookupError(f"no open app is called “{name}”")
    if hwnd == _user32.GetForegroundWindow():
        return
    if not show_window(hwnd):
        raise LookupError(f"Windows didn't let Koli switch to “{name}”")


# The handles of an app's windows, the ones on the desktop you're looking at
# first, each group most recently used first: "the window you see" for an app
# with many (thirteen Chrome windows). `exe` may be "chrome" or "Chrome.exe".
def window_order(exe: str) -> list:
    wanted = exe.strip().lower()
    wanted = wanted if wanted.endswith('.exe') else wanted + '.exe'
    mine = [hwnd for hwnd, name, _ in _app_windows(every_desktop=True) if name == wanted]
    here = [hwnd for hwnd in mine if _on_current_desktop(hwnd)]
    return here + [hwnd for hwnd in mine if hwnd not in here]


# Brings the window `hwnd` to the front and says whether it is there. The
# move is announced, so auto-dictation doesn't take it for the user's own.
def show_window(hwnd: int) -> bool:
    _begin_move()
    try:
        return _bring_to_front(hwnd)
    finally:
        _end_move()


# ── The "no app" window ──────────────────────────────────────────────────────
# A 1x1 fully transparent popup on its own thread with a message loop. Keys
# reaching it do nothing: there is no TranslateMessage (so no characters and
# no beep), and Alt+F4 or the Alt menu key are swallowed.

_sink = {'hwnd': None}
_sink_lock = threading.Lock()


def _sink_proc(hwnd, msg, wparam, lparam):
    if msg == WM_CLOSE:
        return 0
    if msg == WM_SYSCOMMAND and (wparam & 0xFFF0) in (SC_CLOSE, SC_KEYMENU):
        return 0
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_sink_proc_ref = WNDPROC(_sink_proc)   # kept alive for as long as the window


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', wt.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int), ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON),
                ('hCursor', wt.HANDLE), ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR),
                ('lpszClassName', wt.LPCWSTR)]


def _run_sink(ready: threading.Event):
    instance = _kernel32.GetModuleHandleW(None)
    window_class = _WNDCLASSW(lpfnWndProc=_sink_proc_ref, hInstance=instance, lpszClassName='KoliKeySink')
    _user32.RegisterClassW(ctypes.byref(window_class))
    # No title: ui/win32.find_window looks Koli's windows up by title. Created
    # hidden and shown without activating: a visible window made from scratch
    # takes the foreground, and the user's typing with it.
    hwnd = _user32.CreateWindowExW(WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT, 'KoliKeySink', '',
                                   WS_POPUP, 0, 0, 1, 1, None, None, instance, None)
    if hwnd:
        _user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    _sink['hwnd'] = hwnd
    ready.set()
    msg = wt.MSG()
    while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        _user32.DispatchMessageW(ctypes.byref(msg))


def _sink_window():
    with _sink_lock:
        if not _sink['hwnd']:
            ready = threading.Event()
            threading.Thread(target=_run_sink, args=(ready,), name='koli-key-sink', daemon=True).start()
            ready.wait(2.0)
        return _sink['hwnd']


# ── Switching windows ────────────────────────────────────────────────────────

class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [('dx', wt.LONG), ('dy', wt.LONG), ('mouseData', wt.DWORD), ('dwFlags', wt.DWORD),
                ('time', wt.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    _fields_ = [('type', wt.DWORD), ('mi', _MOUSEINPUT)]


# Windows only lets the process that made the last input change the window
# in front. A mouse move of zero makes Koli that process without doing
# anything the user could see.
def _claim_last_input():
    nudge = _INPUT(type=INPUT_MOUSE, mi=_MOUSEINPUT(dwFlags=MOUSEEVENTF_MOVE))
    _user32.SendInput(1, ctypes.byref(nudge), ctypes.sizeof(nudge))


def _wait_foreground(hwnd) -> bool:
    deadline = time.monotonic() + FOREGROUND_WAIT_SECONDS
    while time.monotonic() < deadline:
        if _user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.01)
    return False


def _bring_to_front(hwnd) -> bool:
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    if _user32.SetForegroundWindow(hwnd) and _wait_foreground(hwnd):
        return True
    _claim_last_input()
    if _user32.SetForegroundWindow(hwnd) and _wait_foreground(hwnd):
        return True
    # Last try: share the keyboard state of the window in front for a moment.
    front_thread = _user32.GetWindowThreadProcessId(_user32.GetForegroundWindow(), None)
    own_thread = _kernel32.GetCurrentThreadId()
    attached = bool(front_thread) and _user32.AttachThreadInput(own_thread, front_thread, True)
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(own_thread, front_thread, False)
    return _wait_foreground(hwnd)


# ── Virtual desktops ─────────────────────────────────────────────────────────
# Keys sent to Windows can switch the virtual desktop (Ctrl+Win+Right, or a
# switcher's own shortcut). Going back to the window you started in would
# then drag you back to its desktop, so after such keys you stay where they
# took you. The key window itself belongs to no desktop (Windows doesn't track
# tool windows), so bringing it up never moves you.

_VIRTUAL_DESKTOP_MANAGER = '{aa509086-5ca9-4c25-8f95-589d3c07b48a}'
_com_ready = threading.local()


def _desktop_manager():
    import comtypes
    import comtypes.client
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IVirtualDesktopManager(IUnknown):
        _iid_ = GUID('{a5cd92ff-29be-454c-8d04-d82879fb3f1b}')
        # The order is the interface's vtable order: a method may not be left out before another.
        _methods_ = [COMMETHOD([], HRESULT, 'IsWindowOnCurrentVirtualDesktop',
                               (['in'], wt.HWND, 'hwnd'), (['out', 'retval'], ctypes.POINTER(wt.BOOL), 'on')),
                     COMMETHOD([], HRESULT, 'GetWindowDesktopId',
                               (['in'], wt.HWND, 'hwnd'), (['out', 'retval'], ctypes.POINTER(GUID), 'desktopId')),
                     COMMETHOD([], HRESULT, 'MoveWindowToDesktop',
                               (['in'], wt.HWND, 'hwnd'), (['in'], ctypes.POINTER(GUID), 'desktopId'))]
    if not getattr(_com_ready, 'done', False):
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass
        _com_ready.done = True
    return comtypes.client.CreateObject(GUID(_VIRTUAL_DESKTOP_MANAGER), interface=IVirtualDesktopManager)


# Whether a window is on the virtual desktop you're looking at. When Windows
# can't say (no such window, the API missing), it counts as here: the old
# behaviour, going back to it.
def _on_current_desktop(hwnd) -> bool:
    try:
        return bool(_desktop_manager().IsWindowOnCurrentVirtualDesktop(hwnd))
    except Exception:
        return True


# Waits briefly for keys that switch desktops to do so: True when the window
# you started in is no longer on the desktop you're looking at.
def _desktop_switched_away_from(hwnd) -> bool:
    deadline = time.monotonic() + DESKTOP_SWITCH_WAIT_SECONDS
    while True:
        if not _on_current_desktop(hwnd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


# ── Every window with its desktop ────────────────────────────────────────────
# The agent works across many windows on many virtual desktops, so it needs to
# see them all, say which desktop each is on, and move between desktops. A
# desktop is told by its GUID; its number is its place in the registry's list.

_DESKTOPS_REGISTRY_KEY = r'Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops'
_GUID_BYTES = 16


# A desktop GUID as one comparable text, whatever its source (COM GUID, registry bytes).
def _guid_key(guid) -> str:
    return str(guid).strip('{}').lower()


# The desktops in order and the one in view, as GUID keys: ([...], current or None).
# Both are empty when the registry doesn't say (one desktop, an older Windows).
def _read_desktop_registry():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DESKTOPS_REGISTRY_KEY) as key:
            def value(name):
                try:
                    return winreg.QueryValueEx(key, name)[0]
                except OSError:
                    return b''
            order, current = value('VirtualDesktopIDs'), value('CurrentVirtualDesktop')
    except OSError:
        return [], None
    if not isinstance(order, (bytes, bytearray)):
        return [], None
    ids = [_guid_key(uuid.UUID(bytes_le=bytes(order[start:start + _GUID_BYTES])))
           for start in range(0, len(order) - _GUID_BYTES + 1, _GUID_BYTES)]
    current_key = (_guid_key(uuid.UUID(bytes_le=bytes(current[:_GUID_BYTES])))
                   if isinstance(current, (bytes, bytearray)) and len(current) >= _GUID_BYTES else None)
    return ids, current_key


# (current or None, count) of the virtual desktops, 1-based. The current one is
# None when Windows doesn't say which it is; the count is 1 when it says nothing.
def _desktop_position() -> tuple:
    try:
        ids, current = _read_desktop_registry()
    except Exception:
        return None, 1
    if not ids:
        return None, 1
    return (ids.index(current) + 1 if current in ids else None), len(ids)


# (current, count) of the virtual desktops, 1-based, for showing; (1, 1) when
# Windows can't say (the first, when only the current one is unknown).
def desktops() -> tuple:
    current, count = _desktop_position()
    return current or 1, count


# Every app window of every desktop, the most recently used first, as
# {'hwnd', 'exe', 'title', 'desktop' (1-based, None when unknown), 'minimized', 'front',
# 'class' (the window class: a command line's is known whatever hosts it)}.
# Koli's own windows are left out.
def windows() -> list:
    try:
        ids, _ = _read_desktop_registry()
    except Exception:
        ids = []
    try:
        manager = _desktop_manager()
    except Exception:
        manager = None
    front = _user32.GetForegroundWindow()
    found = []
    for hwnd, exe, title in _app_windows(every_desktop=True):
        desktop = None
        if manager is not None:
            try:
                key = _guid_key(manager.GetWindowDesktopId(hwnd))
                desktop = ids.index(key) + 1 if key in ids else None
            except Exception:
                desktop = None
        found.append({'hwnd': int(hwnd), 'exe': exe, 'title': title, 'desktop': desktop,
                      'minimized': bool(_user32.IsIconic(hwnd)), 'front': hwnd == front,
                      'class': _class_of(hwnd)})
    return found


# Moves to virtual desktop `number` (1-based) with Ctrl+Win+Left/Right and says
# whether the desktop in view is now that one. Nothing is pressed for a number
# there is no desktop for, or when the desktop in view is unknown (the number
# of presses would be a guess). The move is announced, so auto-dictation ignores it.
def switch_desktop(number: int) -> bool:
    if not isinstance(number, int) or isinstance(number, bool):
        return False
    current, count = _desktop_position()
    if current is None or not 1 <= number <= count:
        return False
    if number == current:
        return True
    arrow = 'right' if number > current else 'left'
    _begin_move()
    try:
        for _ in range(abs(number - current)):
            keyboard.send_hotkey('ctrl', 'win', arrow)
            time.sleep(DESKTOP_KEY_GAP_SECONDS)
        # Windows records the new desktop a moment after the slide: look again for a while.
        deadline = time.monotonic() + DESKTOP_SWITCH_WAIT_SECONDS
        while _desktop_position()[0] != number and time.monotonic() < deadline:
            time.sleep(0.05)
        return _desktop_position()[0] == number
    finally:
        _end_move()


# The most recently used app on the desktop you're looking at, or None.
def _top_app_window_here():
    return next((hwnd for hwnd, _, _ in _app_windows() if _on_current_desktop(hwnd)), None)


# ── Koli's own focus moves ───────────────────────────────────────────────────
# Auto-dictation watches focus to start listening in a text field. The hops
# of a round trip are Koli's, not the user's, so it asks here and ignores them.

_moving = {'depth': 0, 'until': 0.0}
_moving_lock = threading.Lock()


def koli_moving_focus() -> bool:
    with _moving_lock:
        return _moving['depth'] > 0 or time.monotonic() < _moving['until']


def _begin_move():
    with _moving_lock:
        _moving['depth'] += 1


def _end_move():
    with _moving_lock:
        _moving['depth'] -= 1
        _moving['until'] = time.monotonic() + FOCUS_REPORT_GRACE_SECONDS


# Back to the window you were in, or, when the keys moved you to another
# virtual desktop, to the top app there (never the invisible key window,
# where your typing would vanish).
def _return_focus(previous):
    if _desktop_switched_away_from(previous):
        here = _top_app_window_here()
        logger.info("The keys moved to another virtual desktop; staying there")
        if here is not None:
            _bring_to_front(here)
        return
    if not _bring_to_front(previous):
        logger.debug("Couldn't return focus to the previous window")


# Run `press` (the key presses) with `target` in front: "windows" or an app's
# .exe ("chrome.exe", or "chrome"). Afterwards the window that was in front
# gets focus back, unless the keys moved you to another virtual desktop: then
# the top app there gets it. Raises LookupError, with a message for the user,
# when the app isn't open or Windows refuses the switch; nothing is pressed then.
def run_focused(target: str, press):
    target = str(target or '').strip().lower()
    # Read first: nothing below may change it before it is known.
    previous = _user32.GetForegroundWindow()
    if target == SEND_TO_WINDOWS:
        hwnd = _sink_window()
        if not hwnd:
            raise LookupError("Koli couldn't make its key window")
    else:
        hwnd = _find_app(target)
        if not hwnd:
            raise LookupError(f"{target} isn't open")
    if hwnd == previous:
        time.sleep(FOCUS_SETTLE_SECONDS)
        press()
        return
    _begin_move()
    try:
        if not _bring_to_front(hwnd):
            raise LookupError(f"Windows didn't let Koli switch to {target}")
        time.sleep(FOCUS_SETTLE_SECONDS)
        try:
            press()
        finally:
            if previous:
                time.sleep(KEYS_SETTLE_SECONDS)
                _return_focus(previous)
    finally:
        _end_move()
