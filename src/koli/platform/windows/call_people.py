# platform/windows/call_people.py
# Who is in a call, read from the call app's own window through UI Automation.
# Supports Discord ("Becky (direct message), Ongoing Call", "In a call (Becky)",
# and per-person tiles with mute state), 3CX Softphone (caller name/number
# above the "MM:SS - Connected" status line), and WhatsApp Desktop (pop-out
# call window's PeerStreamVm and CallParticipantVm list items). None expose who is speaking, so
# voices stay the job of the meeting's voiceprints. A read takes up to a few
# seconds: never call it from the detector's tick. macOS mirror:
# platform/macos/call_people.py (stub).

import ctypes
import ctypes.wintypes as wt
import logging
import os
import re
import threading

logger = logging.getLogger(__name__)

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

DISCORD = 'discord.exe'
THREECX = '3cxsoftphone.exe'
WHATSAPP = 'whatsapp.root.exe'
WHATSAPP_CLASSIC = 'whatsapp.exe'
UIA_NAME = 30005
UIA_CLASS_NAME = 30012
TREE_SCOPE_DESCENDANTS = 4
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# The call in the side list ("unread, Becky (direct message), Ongoing Call,
# Online"), or the label shown under it ("In a call (Becky)").
DM_CALL = re.compile(r'^(?:unread, )?(?P<name>.+?) \(direct message\), Ongoing Call')
CALL_LABEL = re.compile(r'^In a call \((?P<name>[^)]+)\)')
TILE_CLASS = 'focusTarget__'
MUTED = ', Muted'

# 3CX Softphone (WinUI 3): the active call pane places the caller's name/number
# TextBlocks (and an optional "Add Contact" action for unknown numbers) right
# before the timer/status TextBlock ("00:10 - Connected", "01:05:12 - On Hold").
THREECX_STATUS = re.compile(r'^\d{1,2}:\d{2}(?::\d{2})?\s*[-–]\s*(?P<state>\S.*)$')
THREECX_HEADER_ACTIONS = frozenset({'add contact', 'add to contacts'})

# WhatsApp Desktop (WinUI 3): active calls open a dedicated pop-out window
# ("Voice call" / "Video call") where each remote participant is a ListViewItem
# named "WhatsApp.PeerStreamVm" followed by their display-name TextBlock.
WHATSAPP_PEER_ITEM = 'PeerStreamVm'
# In a group call only the person on the big tile is a PeerStreamVm; everyone
# else is a "WhatsApp.CallParticipantVm" item (seen live, 2026-12-09).
WHATSAPP_PARTICIPANT_ITEM = 'CallParticipantVm'
# The pop-out's title ("Group voice call", "Group video call") says a group
# call even while only one other person has joined.
WHATSAPP_GROUP_TITLE = 'group'
# A (class name, name) row read() puts before each window's elements, so a
# parser can see the window's title too.
WINDOW_ROW = '#window'
# Main chat windows whose WebView2 DOM holds thousands of elements and never
# needs to be walked when the call lives in its own pop-out window.
SKIP_WINDOW_TITLES = {WHATSAPP: frozenset({'whatsapp'}), WHATSAPP_CLASSIC: frozenset({'whatsapp'})}

_client = threading.local()


# ── Pure ─────────────────────────────────────────────────────────────────────

# {'with': name, 'direct': bool, 'people': [{'name', 'muted'}]} from the
# (class name, name) rows of Discord's window, or {} when no call shows.
# `direct` is True when the call is a direct-message call (one other person);
# a bare "In a call (...)" label can be any call, so it is False.
def parse_discord(rows: list) -> dict:
    with_name = ''
    direct = False
    people = []
    for cls, name in rows:
        cls, name = cls or '', (name or '').strip()
        if not direct:
            found = DM_CALL.match(name)
            if found:
                with_name, direct = found.group('name').strip(), True
            elif not with_name:
                found = CALL_LABEL.match(name)
                if found:
                    with_name = found.group('name').strip()
        if TILE_CLASS in cls and name:
            muted = name.endswith(MUTED)
            person = name[:-len(MUTED)] if muted else name
            if all(p['name'] != person for p in people):
                people.append({'name': person, 'muted': muted})
    if not with_name and not people:
        return {}
    return {'with': with_name, 'direct': direct, 'people': people}


# {'with': caller, 'direct': bool, 'people': []} from the (class name, name)
# rows of 3CX Softphone's window, or {} when no active call shows. Prefers a
# Connected call over one on hold if more than one call pane is visible.
def parse_3cx(rows: list) -> dict:
    matches = []
    for idx, (cls, name) in enumerate(rows):
        if cls != 'TextBlock':
            continue
        found = THREECX_STATUS.match((name or '').strip())
        if found:
            connected = 'connected' in found.group('state').lower()
            matches.append((0 if connected else 1, idx))
    if not matches:
        return {}
    matches.sort()
    for _, status_idx in matches:
        header = []
        i = status_idx - 1
        while i >= 0 and (rows[i][0] or '') == 'TextBlock':
            text = (rows[i][1] or '').strip()
            if text and text.lower() not in THREECX_HEADER_ACTIONS:
                header.append(text)
            i -= 1
        header.reverse()
        unique = []
        seen = set()
        for item in header:
            key = item.lower()
            if key not in seen:
                seen.add(key)
                unique.append(item)
        if unique:
            with_name = ' · '.join(unique)
            direct = all(item.lower() != 'conference' for item in unique)
            return {'with': with_name, 'direct': direct, 'people': []}
    return {}


# {'with': caller, 'direct': bool, 'people': [{'name', 'muted'}]} from the
# (class name, name) rows of WhatsApp Desktop's pop-out call window, or {}
# when no remote participant tiles show.
def parse_whatsapp(rows: list) -> dict:
    people = []
    seen = set()
    group = False
    i = 0
    while i < len(rows):
        cls, name = rows[i][0] or '', (rows[i][1] or '').strip()
        if cls == WINDOW_ROW and WHATSAPP_GROUP_TITLE in name.lower():
            group = True
        if cls == 'ListViewItem' and (WHATSAPP_PEER_ITEM in name or WHATSAPP_PARTICIPANT_ITEM in name):
            j = i + 1
            person = ''
            muted = False
            while j < len(rows) and (rows[j][0] or '') == 'TextBlock':
                text = (rows[j][1] or '').strip()
                if text:
                    if not person:
                        person = text
                    elif 'muted' in text.lower():
                        muted = True
                j += 1
            if person and person.lower() not in seen:
                seen.add(person.lower())
                people.append({'name': person, 'muted': muted})
            i = j
            continue
        i += 1
    if not people:
        return {}
    if len(people) == 1:
        return {'with': people[0]['name'], 'direct': not group, 'people': people}
    shown = ', '.join(p['name'] for p in people[:3])
    if len(people) > 3:
        shown += f' +{len(people) - 3}'
    return {'with': shown, 'direct': False, 'people': people}


PARSERS = {DISCORD: parse_discord, THREECX: parse_3cx, WHATSAPP: parse_whatsapp, WHATSAPP_CLASSIC: parse_whatsapp}


# ── Windows ──────────────────────────────────────────────────────────────────

def _exe_of(pid: int) -> str:
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ''
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ''
    finally:
        _kernel32.CloseHandle(handle)


def _window_title(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if not length:
        return ''
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


# Visible top-level windows of one program that have a title, optionally
# skipping windows whose title (lowercased) is in `skip_titles`.
def _windows_of(exe: str, skip_titles: frozenset = frozenset()) -> list:
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def each(hwnd, _):
        if not _user32.IsWindowVisible(hwnd) or not _user32.GetWindowTextLengthW(hwnd):
            return True
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _exe_of(pid.value) == exe:
            if skip_titles and _window_title(hwnd).lower() in skip_titles:
                return True
            found.append(int(hwnd))
        return True
    _user32.EnumWindows(each, 0)
    return found


# One UI Automation client per thread, the way browser_tabs builds its own.
def _uia():
    if getattr(_client, 'uia', None) is not None:
        return _client.uia
    if getattr(_client, 'failed', False):
        return None
    try:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass
        comtypes.client.GetModule('UIAutomationCore.dll')
        from comtypes.gen import UIAutomationClient as uiac
        _client.uia = comtypes.client.CreateObject(uiac.CUIAutomation, interface=uiac.IUIAutomation)
        return _client.uia
    except Exception as e:
        _client.failed = True
        logger.warning(f"Call people: UI Automation unavailable ({e})")
        return None


# (class name, name) of every element in a window, fetched in one cached call.
def _rows(uia, hwnd: int) -> list:
    request = uia.CreateCacheRequest()
    request.AddProperty(UIA_NAME)
    request.AddProperty(UIA_CLASS_NAME)
    root = uia.ElementFromHandle(hwnd)
    found = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, uia.CreateTrueCondition(), request)
    rows = []
    for i in range(found.Length):
        element = found.GetElement(i)
        rows.append((element.CachedClassName or '', element.CachedName or ''))
    return rows


# Who is in the call `exe` is on, or {} (another app, no window, no call,
# or UI Automation failing).
def read(exe: str) -> dict:
    app = (exe or '').lower()
    parser = PARSERS.get(app)
    if parser is None:
        return {}
    uia = _uia()
    if uia is None:
        return {}
    try:
        rows = []
        for hwnd in _windows_of(app, SKIP_WINDOW_TITLES.get(app, frozenset())):
            rows.append((WINDOW_ROW, _window_title(hwnd)))
            rows += _rows(uia, hwnd)
        return parser(rows)
    except Exception as e:
        logger.debug(f"Call people: {app} window unreadable ({e})")
        return {}
