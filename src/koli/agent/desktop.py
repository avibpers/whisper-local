# agent/desktop.py
# Koli's hands in other apps: the agent-desktop program
# (github.com/vercel-labs/agent-desktop) reads any app's buttons, fields and
# menus through Windows UI Automation (the accessibility tree on macOS and
# Linux) and presses them without moving the mouse or taking focus. Here:
# finding the program, running one command and reading its JSON answer,
# matching a spoken app name to a running app, finding a control, doing one
# step for real (with optional --headed keyboard/mouse fallback when headless
# isn't supported by an app), steps at a point of the screen (click, drag,
# draw, wheel) mapped from the window's picture, waiting, the clipboard,
# window management, Windows notifications, system surfaces, and what the AI
# sees of an app each round of the step-by-step loop. A Cancel kills the
# running program at once (a drawing too) and lets go of any mouse button.

import difflib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional

RUN_SECONDS = 15.0
FIND_TIMEOUT_MS = 8000        # Chromium and Electron apps read thin before they settle
APPEAR_SECONDS = 6.0          # how long a step waits for a control an earlier step makes appear
APPEAR_POLL_S = 0.5
FIND_LIMIT = 50
SEE_LIMIT = 150               # controls the AI sees of an app in one round
# How deep the controls are read. The program's own default, 10, stops inside
# a Chromium app's page: Spotify's search results (rows, their Play buttons
# and links) sit below it and were never seen. 20 reads them all (3.8 s
# instead of 1.9 s in Spotify; deeper finds nothing more).
SEE_DEPTH = 20
# Not listed for the AI: a table's cells repeat the button or link inside them
# ("cell: Play X" around "button: Play X"), plain text can't be pressed, and the
# document is the page itself. Spotify's results filled the list with them.
WRAPPER_ROLES = ('cell', 'gridcell', 'statictext', 'document')
PICTURE_WIDTH = 1280          # a window's picture is made at most this wide before it is sent
INSTALL_HINT = 'npm install -g agent-desktop'
UNCONFIRMED = "the app didn't confirm it"
# A ref the program no longer knows: find the control again and try once more.
# Only these, and only when the program says nothing was delivered.
REFIND_CODES = ('STALE_REF', 'SNAPSHOT_NOT_FOUND')

# The step names Koli uses → the program's commands, for steps on a control
# (a ref). Steps at a point of the screen are in POINT_ACTIONS below.
COMMANDS = {
    'click': 'click', 'set_text': 'set-value', 'toggle': 'toggle', 'select': 'select',
    'check': 'check', 'uncheck': 'uncheck',
    'right_click': 'right-click', 'clear': 'clear', 'focus': 'focus',
    'expand': 'expand', 'collapse': 'collapse', 'scroll': 'scroll', 'scroll_to': 'scroll-to',
    'press': 'press', 'double_click': 'double-click', 'triple_click': 'triple-click', 'hover': 'hover',
    'type': 'type', 'drag': 'drag',
}
# Steps at a point of the screen, not on a control: what isn't in the list of
# controls (a drawing canvas, a game, an icon with no name) is reached by
# where it is in the picture. Raw points name no window, so the window is
# brought to the front and checked before each one (_point_window_ready).
POINT_ACTIONS = {'mouse_click', 'mouse_move', 'mouse_wheel', 'drag_points', 'draw'}
# Actions that require physical input (--headed). agent-desktop's key-down,
# key-up, mouse-down and mouse-up are reserved and never deliver input, so a
# held key is a click's modifiers and a held button is a drag.
HEADED_ONLY = {'press', 'double_click', 'triple_click', 'hover', 'drag'} | POINT_ACTIONS
DRAG_MS = 250                 # how long a drag between two points takes
# One short line of a drawing. Measured on a Chrome canvas 2026-12-16: at 60 ms
# the release was lost (the next line joined it); 200 ms was straight and released.
STROKE_MS = 200
MAX_DRAW_LINES = 300          # short lines in one drawing step
# Lines a call: about 5 s, far inside RUN_SECONDS. A Cancel doesn't wait for
# the batch: run() kills the program mid-line and lets go of the button.
DRAW_BATCH = 8
WAIT_LIMIT_S = 10.0           # the longest one "wait" step holds (under RUN_SECONDS, the program's own limit)
MOVED_PX = 3                  # a window moved more than this since Koli looked: its points are stale
# Window-level actions that target an app/window rather than a control ref.
WINDOW_COMMANDS = {
    'window_focus': 'focus-window', 'window_minimize': 'minimize',
    'window_maximize': 'maximize', 'window_restore': 'restore',
    'window_move': 'move-window', 'window_resize': 'resize-window',
}
# Steps on a control that are tried again with real keyboard and mouse input when
# the control can't take them any other way.
HEADED_FALLBACK = {'set_text', 'click', 'right_click', 'scroll', 'focus', 'type'}
HEADED_OFF_MSG = 'Keyboard and mouse fallback is turned off (Settings › AI › AI actions)'


class DesktopError(Exception):
    """agent-desktop refused or failed; the message is for the bubble."""


class DesktopStopped(DesktopError):
    """You cancelled: the program was killed or never started."""


# The code of an envelope for a call you cancelled (run() below).
STOPPED = 'CANCELLED'
STOPPED_MSG = 'stopped by you'
# How often a running call looks at the Cancel, in seconds.
STOP_POLL_S = 0.1
# Her own key presses (agent-desktop's `press`) are real keys to the hotkey
# library, which reads the keyboard's state and can't tell who pressed them:
# while one runs and this long after, an Esc is taken for hers (see
# keys_sent_recently()).
OWN_KEYS_S = 0.5


# ── Finding and running the program ──────────────────────────────────────────

_program: Optional[str] = None


# The native program inside the npm package (no Node launcher in between:
# about 125 ms a call less), or whatever "agent-desktop" is on the PATH.
def program() -> Optional[str]:
    global _program
    if _program is None:
        _program = _locate() or ''
    return _program or None


def _locate() -> Optional[str]:
    system = {'win32': 'win32', 'darwin': 'darwin'}.get(sys.platform, 'linux')
    arch = 'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else 'x64'
    suffix = '.exe' if system == 'win32' else ''
    roots = []
    if system == 'win32' and os.environ.get('APPDATA'):
        roots.append(os.path.join(os.environ['APPDATA'], 'npm', 'node_modules'))
    else:
        roots += ['/opt/homebrew/lib/node_modules', '/usr/local/lib/node_modules',
                  os.path.expanduser('~/.npm-global/lib/node_modules')]
    for root in roots:
        exe = os.path.join(root, 'agent-desktop', 'bin', f'agent-desktop-{system}-{arch}{suffix}')
        if os.path.isfile(exe):
            return exe
    return shutil.which('agent-desktop')


def _failure(code: str, message: str) -> dict:
    return {'ok': False, 'error': {'code': code, 'message': message,
                                   'disposition': {'delivery': 'not_delivered', 'retry': 'safe'}}}


# One command → its JSON envelope ({'ok', 'data'} or {'ok': False, 'error'}).
# Never raises: a missing program, a timeout or a Cancel is an envelope too.
# `cancel`: when it is set the program isn't started, or is killed where it
# is (a drawing mid-line); after a kill of real mouse input (--headed) any
# mouse button it held is let go. `pause()` blocks before the program starts
# while a new message is decided on (a drawing waits between its batches).
def run(args: List[str], timeout: float = RUN_SECONDS, cancel: Optional[threading.Event] = None,
        pause: Optional[Callable[[], None]] = None) -> dict:
    exe = program()
    if not exe:
        return _failure('NOT_INSTALLED', f'agent-desktop is not installed ({INSTALL_HINT})')
    if pause is not None:
        pause()
    if cancel is not None and cancel.is_set():
        return _failure(STOPPED, STOPPED_MSG)
    args = [str(a) for a in args]
    presses_keys = 'press' in args[:2]
    headed = '--headed' in args
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
    if presses_keys:
        _keys_started()
    try:
        try:
            process = subprocess.Popen([exe, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       stdin=subprocess.DEVNULL, creationflags=flags)
        except OSError as e:
            return _failure('NOT_RUN', str(e))
        ended = _wait_for(process, timeout, cancel)
    finally:
        if presses_keys:
            _keys_ended()
    if ended in ('timeout', 'stopped'):
        if headed:
            release_mouse()
        if ended == 'stopped':
            # It may have acted (lines drawn before the kill): never "safe" to repeat.
            return {'ok': False, 'error': {'code': STOPPED, 'message': STOPPED_MSG,
                                           'disposition': {'delivery': 'unknown', 'retry': 'unsafe'}}}
        # It may have acted: never "safe" to repeat.
        return {'ok': False, 'error': {'code': 'TIMEOUT', 'message': f'it took longer than {int(timeout)} s',
                                       'disposition': {'delivery': 'unknown', 'retry': 'unsafe'}}}
    stdout, stderr = ended
    try:
        envelope = json.loads(stdout.decode('utf-8', errors='replace'))
    except ValueError:
        return _failure('BAD_ANSWER', stderr.decode('utf-8', errors='replace').strip()[:200] or 'no answer')
    return envelope if isinstance(envelope, dict) else _failure('BAD_ANSWER', 'no answer')


# Reads the program's output until it ends: (stdout, stderr), or 'timeout' /
# 'stopped' once it was killed. communicate() in short slices keeps reading
# while it waits, so a big answer (a screenshot) never fills the pipe.
def _wait_for(process: subprocess.Popen, timeout: float, cancel: Optional[threading.Event]):
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        try:
            return process.communicate(timeout=max(0.0, min(STOP_POLL_S if cancel is not None else left, left)))
        except subprocess.TimeoutExpired:
            pass
        stopped = cancel is not None and cancel.is_set()
        if stopped or time.monotonic() >= deadline:
            process.kill()
            try:
                process.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            return 'stopped' if stopped else 'timeout'


# Lets go of any mouse button left down: a killed drag would otherwise hold
# it, and your next move would draw or drag. The platform does it
# (platform/*/keyboard.py); never raises.
def release_mouse() -> None:
    try:
        from ..platform import keyboard
        keyboard.release_mouse_buttons()
    except Exception:
        pass


# ── Her own key presses ──
# A count of `press` calls running, and when the last one ended.
_keys_lock = threading.Lock()
_keys_running = 0
_keys_ended_at = -1e9


def _keys_started() -> None:
    global _keys_running
    with _keys_lock:
        _keys_running += 1


def _keys_ended() -> None:
    global _keys_running, _keys_ended_at
    with _keys_lock:
        _keys_running = max(0, _keys_running - 1)
        _keys_ended_at = time.monotonic()


# Whether she is pressing keys now or did within `seconds`: an Esc then may be
# her own, so it doesn't stop her (StateManager.cancel_recording_hotkey_pressed).
# Drawing and typing don't count: an Esc during them is always yours.
def keys_sent_recently(seconds: float = OWN_KEYS_S) -> bool:
    with _keys_lock:
        return _keys_running > 0 or time.monotonic() - _keys_ended_at < seconds


# Whether an envelope is a call you cancelled.
def is_stopped(envelope: dict) -> bool:
    return error_of(envelope).get('code') == STOPPED


# The error for a failed envelope: DesktopStopped for a Cancel, so loops that
# wait for something to appear end at once instead of trying again.
def _error_for(envelope: dict) -> DesktopError:
    return DesktopStopped(STOPPED_MSG) if is_stopped(envelope) else DesktopError(message_of(envelope))


def error_of(envelope: dict) -> dict:
    return envelope.get('error') or {} if not envelope.get('ok') else {}


def message_of(envelope: dict) -> str:
    error = error_of(envelope)
    return error.get('message') or error.get('code') or 'it failed'


def _safe_to_repeat(envelope: dict) -> bool:
    return (error_of(envelope).get('disposition') or {}).get('retry') == 'safe'


# ── Apps ─────────────────────────────────────────────────────────────────────

# The running apps' names as the program knows them, without ".exe"
# ("WhatsApp.Root", "chrome", "Notepad").
def running_apps(call: Callable[[List[str]], dict]) -> List[str]:
    envelope = call(['list-apps'])
    if not envelope.get('ok'):
        raise _error_for(envelope)
    names = []
    for app in (envelope.get('data') or {}).get('apps') or []:
        name = str(app.get('name') or '')
        name = name[:-4] if name.lower().endswith('.exe') else name
        if name and name not in names:
            names.append(name)
    return names


# The running app a spoken name means: "whatsapp" is "WhatsApp.Root",
# "word" is "WINWORD" only by its own words, so the name's words first, then
# its start, then a near spelling. None when nothing running fits.
def match_app(spoken: str, names: List[str]) -> Optional[str]:
    wanted = ' '.join(str(spoken or '').lower().replace('.exe', '').split())
    if not wanted:
        return None
    keyed = {n.lower(): n for n in names}
    if wanted in keyed:
        return keyed[wanted]
    words = lambda n: n.replace('.', ' ').replace('-', ' ').replace('_', ' ').split()
    by_word = [n for n in keyed if wanted in words(n) or wanted.replace(' ', '') in words(n)]
    starts = [n for n in keyed if n.startswith(wanted.replace(' ', ''))] if len(wanted) >= 3 else []
    close = difflib.get_close_matches(wanted.replace(' ', ''), list(keyed), n=1, cutoff=0.8)
    # "google chrome" is the process "chrome": one of the spoken words.
    spoken_words = [w for w in wanted.split() if len(w) >= 3]
    any_word = [n for n in keyed if any(w in words(n) for w in spoken_words)] if len(spoken_words) > 1 else []
    match = (sorted(by_word, key=len) or sorted(starts, key=len) or close or sorted(any_word, key=len) or [None])[0]
    return keyed[match] if match else None


# The screens, for moving a window to one ([{'x', 'y', 'width', 'height',
# 'main'}] in screen pixels); [] when the program can't say.
def displays(call: Callable[[List[str]], dict]) -> List[dict]:
    envelope = call(['list-displays'])
    if not envelope.get('ok') or not isinstance(envelope.get('data'), list):
        return []
    out = []
    for screen in envelope['data']:
        b = (screen or {}).get('bounds') or {}
        try:
            out.append({**{k: round(float(b[k])) for k in ('x', 'y', 'width', 'height')},
                        'main': bool(screen.get('is_primary'))})
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ── Controls ─────────────────────────────────────────────────────────────────

# Runs an observation of `app` (`args` without --app). Two windows of the
# app (two Notepads) make the program ask which: the focused one, else the
# first it lists (the one on top). `window`: a window chosen before, kept so
# the real run looks in the same one. Returns (envelope, window id or None).
def _observe(call, args: List[str], app: str, window: Optional[str] = None) -> tuple:
    target = ['--window-id', window] if window else ['--app', app]
    envelope = call([args[0], *target, *args[1:]])
    error = error_of(envelope)
    if not window and error.get('code') == 'AMBIGUOUS_TARGET':
        candidates = (error.get('details') or {}).get('candidates') or []
        pick = next((c for c in candidates if c.get('is_focused')), candidates[0] if candidates else None)
        if pick and pick.get('id'):
            window = pick['id']
            envelope = call([args[0], '--window-id', window, *args[1:]])
            error = error_of(envelope)
    if not envelope.get('ok'):
        if error.get('code') in ('APP_NOT_FOUND', 'WINDOW_NOT_FOUND'):
            raise DesktopError(f"{app} has no open window")
        raise _error_for(envelope)
    return envelope, window


# Controls of `app` by exact name (and role), or containing `text`: the
# program's matches ({'ref_id', 'role', 'name', 'value', 'states'}, and
# 'window' when the app has several and one was chosen).
def find(call: Callable[[List[str]], dict], app: str, name: str = None, role: str = None, text: str = None,
         exact: bool = True, limit: int = FIND_LIMIT, window: Optional[str] = None) -> List[dict]:
    args = ['find', '--timeout-ms', str(FIND_TIMEOUT_MS), '--limit', str(limit)]
    if name:
        args += ['--name', name] + (['--exact'] if exact else [])
    if text:
        args += ['--text', text]
    if role:
        args += ['--role', role]
    envelope, window = _observe(call, args, app, window)
    data = envelope.get('data') or {}
    matches = data.get('matches') if 'matches' in data else [data['match']] if data.get('match') else []
    return [{**m, 'window': window} if window else m for m in matches or [] if m.get('ref_id')]


# Controls you could reach now: scrolled out of view (Spotify's eight "Play"
# buttons on cards below the fold) or greyed out don't count.
def _usable(control: dict) -> bool:
    states = control.get('states') or []
    return 'offscreen' not in states and 'disabled' not in states


# Of several matches, the ones on screen when there are any: the player's
# button over a card's button scrolled away.
def _on_screen_first(matches: List[dict]) -> List[dict]:
    if len(matches) < 2:
        return matches
    return [m for m in matches if _usable(m)] or matches


# One control by its name: the exact name first, then a name containing it
# when that gives exactly one. [] or several are for the caller to judge.
def find_control(call, app: str, name: str, role: str = None, window: Optional[str] = None) -> List[dict]:
    found = find(call, app, name=name, role=role, exact=True, window=window)
    if found:
        return _on_screen_first(found)
    return _on_screen_first([m for m in find(call, app, text=name, role=role, window=window)
                             if m.get('interactive', True)])


# ── Seeing an app (the step-by-step loop, agent/app_steps.py) ────────────────

# What the AI sees of an app in one round: its controls, numbered, and a
# picture of its window. Controls on screen come first; one scrolled out of
# view is listed only when its label has words of the request ("Daily Mix 6"
# below the fold), a greyed-out one never. Each is {'n', 'role', 'name', 'ref',
# 'value', 'states', 'bounds'}; `window` is the window looked at (two Notepads:
# the focused one), `image` {'mime', 'data', 'width', 'height'} or None.
# `geometry` (with a picture) turns a point of the picture into a point of the
# screen; `hits` are every named control with where it is, so a step at a point
# is named after what it lands on (the password gate reads that name). An open
# menu, pop-up or dialog that is a surface of its own is read too, its controls
# marked `surface`, when `surfaces` is asked for. Reading the controls, the
# menus and taking the picture run side by side: each takes 1.5-3 s in a
# Chromium app. `order(app)` lists the app's window handles in the order you'd
# see them (see _main_window).
def see(call, app: str, words: List[str] = (), picture: bool = True, window: Optional[str] = None,
        surfaces: bool = True, order: Optional[Callable[[str], List[int]]] = None) -> dict:
    # One window for the controls and the picture: with fifteen Chrome
    # windows, "--app chrome" may read one and photograph another, and the
    # points of the picture would land on the wrong window.
    window = window or _main_window(call, app, order)
    shot, menus = {}, {'trees': []}

    def take_picture():
        shot['envelope'] = call(['screenshot', *(['--window-id', window] if window else ['--app', app])])

    def read_menus():
        menus['trees'] = _surfaces(call, app)
    painter = threading.Thread(target=take_picture, daemon=True) if picture else None
    reader = threading.Thread(target=read_menus, daemon=True) if surfaces else None
    for helper in (painter, reader):
        if helper:
            helper.start()
    envelope, window = _observe(call, ['snapshot', '-i', '--compact', '--include-bounds', '--max-depth', str(SEE_DEPTH),
                                       '--timeout-ms', str(FIND_TIMEOUT_MS)], app, window)
    data = envelope.get('data') or {}
    tree = data.get('tree')
    window_id = window or (data.get('window') or {}).get('id')
    hits: List[dict] = []
    if reader:
        reader.join(RUN_SECONDS)
    controls = _numbered([(tree, '')] + menus['trees'], words, hits)
    image, geometry = None, None
    if painter:
        painter.join(RUN_SECONDS)
        shot_envelope = shot.get('envelope') or {}
        if error_of(shot_envelope).get('code') == 'AMBIGUOUS_TARGET' and window:
            # Two windows: the picture of the one whose controls were read.
            shot_envelope = call(['screenshot', '--window-id', window])
        shot_data = (shot_envelope.get('data') or {}) if shot_envelope.get('ok') else {}
        image = _small_picture(shot_data.get('data'))
        geometry = _geometry((tree or {}).get('bounds'), shot_data, image, window_id)
    return {'app': app, 'window': window, 'controls': controls, 'image': image,
            'geometry': geometry, 'hits': hits}


# The app's window to work in: the focused one, else the first of `order(app)`
# (the windows as you'd see them: this desktop's first, most recently used
# first) that the program also lists and that isn't minimized, else the first
# the program lists. With thirteen Chrome windows the program's own first one
# can be hidden behind others. None when it can't say (the app is then read by
# name, as before).
def _main_window(call, app: str, order: Optional[Callable[[str], List[int]]] = None) -> Optional[str]:
    envelope = call(['list-windows', '--app', app])
    if not envelope.get('ok') or not isinstance(envelope.get('data'), list):
        return None
    windows = [w for w in envelope['data'] if isinstance(w, dict) and w.get('id') and not w.get('minimized')]
    focused = next((w for w in windows if w.get('is_focused')), None)
    if focused:
        return focused['id']
    listed = {w['id'] for w in windows}
    for handle in (order(app) if order else []):
        if f'w-{handle}' in listed:
            return f'w-{handle}'
    return windows[0]['id'] if windows else None


# Menus, pop-ups and dialogs the app has open as surfaces of their own
# ([(tree, kind)]): a right-click menu in Explorer isn't inside the window's
# tree. Nothing when the program can't list them.
SURFACE_KINDS = ('menu', 'popover', 'alert', 'sheet')


def _surfaces(call, app: str) -> List[tuple]:
    envelope = call(['list-surfaces', '--app', app])
    if not envelope.get('ok'):
        return []
    kinds = []
    for surface in (envelope.get('data') or {}).get('surfaces') or []:
        kind = str(surface.get('type') or '')
        if kind in SURFACE_KINDS and kind not in kinds:
            kinds.append(kind)
    out = []
    for kind in kinds:
        snap = call(['snapshot', '--app', app, '--surface', kind, '-i', '--compact', '--include-bounds',
                     '--timeout-ms', str(FIND_TIMEOUT_MS)])
        if snap.get('ok') and (snap.get('data') or {}).get('tree'):
            out.append((snap['data']['tree'], kind))
    return out


# Out of view, a label needs two of the request's words (one when it has only
# one): "Daily Mix 5" for "play daily mix 5", not every card's hidden "Play".
# `trees`: [(tree, surface kind or '')]; a surface's controls (an open menu)
# come first, since that is what the person looks at. `hits` collects every
# named control on screen with its bounds, listed or not.
def _numbered(trees, words, hits: Optional[List[dict]] = None) -> List[dict]:
    if isinstance(trees, dict) or trees is None:
        trees = [(trees, '')]
    wanted = list(dict.fromkeys(w for w in (str(w).lower() for w in words) if len(w) >= 3))
    needed = min(2, len(wanted))
    on_screen, hidden, in_surface = [], [], []

    def walk(node, surface):
        if not isinstance(node, dict):
            return
        name = ' '.join(str(node.get('name') or '').split())[:100]
        if node.get('ref_id') and name and node.get('role') not in WRAPPER_ROLES:
            entry = {'role': node.get('role') or 'control', 'name': name, 'ref': node['ref_id'],
                     'value': node.get('value'), 'states': node.get('states') or []}
            if node.get('bounds'):
                entry['bounds'] = node['bounds']
            if surface:
                entry['surface'] = surface
            if _usable(node):
                (in_surface if surface else on_screen).append(entry)
                if hits is not None and entry.get('bounds'):
                    hits.append(entry)
            elif needed and 'disabled' not in entry['states'] \
                    and sum(w in name.lower() for w in wanted) >= needed:
                hidden.append(entry)
        for child in node.get('children') or []:
            walk(child, surface)
    for tree, surface in trees:
        walk(tree, surface)
    controls = (in_surface + on_screen + hidden)[:SEE_LIMIT]
    for n, entry in enumerate(controls, 1):
        entry['n'] = n
    return controls


# A window's PNG (base64) made small enough to send each round: at most
# PICTURE_WIDTH wide, as JPEG, with the size sent (the AI points in it). The
# PNG as it is when Pillow can't read it.
def _small_picture(data: Optional[str]) -> Optional[dict]:
    if not data:
        return None
    try:
        import base64
        import io
        from PIL import Image
        picture = Image.open(io.BytesIO(base64.b64decode(data))).convert('RGB')
        if picture.width > PICTURE_WIDTH:
            picture = picture.resize((PICTURE_WIDTH, round(picture.height * PICTURE_WIDTH / picture.width)))
        out = io.BytesIO()
        picture.save(out, 'JPEG', quality=70)
        return {'mime': 'image/jpeg', 'data': base64.b64encode(out.getvalue()).decode('ascii'),
                'width': picture.width, 'height': picture.height}
    except Exception:
        return {'mime': 'image/png', 'data': data}


# ── Points: the picture ↔ the screen ─────────────────────────────────────────

# Where the picture sits on the screen. The window's bounds include Windows'
# invisible resize border, which the picture leaves out: 7 px left, right and
# bottom at 100% (none at the top), 9 px on every side of a maximized window
# at 125%. Both are in real screen pixels, the ones mouse input takes, so the
# border is half the width difference and the rest of the height difference is
# the top's. `scale`: screen pixels per pixel of the picture sent. None when
# the window's bounds or the picture's size are unknown: no pointing then.
def _geometry(bounds: Optional[dict], shot: dict, image: Optional[dict], window: Optional[str]) -> Optional[dict]:
    try:
        x, y, w, h = (float(bounds[k]) for k in ('x', 'y', 'width', 'height'))
        pw, ph = int(shot['width']), int(shot['height'])
        sent_w, sent_h = int(image['width']), int(image['height'])
    except (TypeError, KeyError, ValueError):
        return None
    if min(pw, ph, sent_w, sent_h) <= 0:
        return None
    border = max(0.0, (w - pw) / 2)
    top = y + max(0.0, max(0.0, h - ph) - border)
    return {'left': x + border, 'top': top, 'width': pw, 'height': ph, 'scale': pw / sent_w,
            'picture': [sent_w, sent_h], 'window': window,
            'bounds': {'x': x, 'y': y, 'width': w, 'height': h}}


# A point of the picture sent → (x, y) on the screen, kept inside the picture.
def to_screen(geometry: dict, px, py) -> tuple:
    sent_w, sent_h = geometry['picture']
    px = min(max(float(px), 0.0), sent_w - 1)
    py = min(max(float(py), 0.0), sent_h - 1)
    return round(geometry['left'] + px * geometry['scale']), round(geometry['top'] + py * geometry['scale'])


# A control's middle as a point of the picture, or None when it isn't in it.
def to_picture(geometry: dict, bounds: Optional[dict]) -> Optional[tuple]:
    try:
        cx = float(bounds['x']) + float(bounds['width']) / 2
        cy = float(bounds['y']) + float(bounds['height']) / 2
    except (TypeError, KeyError, ValueError):
        return None
    px = (cx - geometry['left']) / geometry['scale']
    py = (cy - geometry['top']) / geometry['scale']
    sent_w, sent_h = geometry['picture']
    if not (0 <= px < sent_w and 0 <= py < sent_h):
        return None
    return round(px), round(py)


# Every named control under a point of the screen, smallest first (the button,
# then the toolbar around it).
def controls_at(hits: List[dict], x: int, y: int) -> List[dict]:
    under = []
    for control in hits or []:
        b = control.get('bounds') or {}
        try:
            bx, by, bw, bh = (float(b[k]) for k in ('x', 'y', 'width', 'height'))
        except (KeyError, TypeError, ValueError):
            continue
        if bw > 0 and bh > 0 and bx <= x < bx + bw and by <= y < by + bh:
            under.append((bw * bh, control))
    return [control for _, control in sorted(under, key=lambda item: item[0])]


# The smallest named control under a point, or None.
def control_at(hits: List[dict], x: int, y: int) -> Optional[dict]:
    under = controls_at(hits, x, y)
    return under[0] if under else None


# Other names some apps go by when spoken ("edge" is the process "msedge").
SPOKEN_NAMES = {'msedge': ['edge', 'microsoft edge'], 'winword': ['word'], 'powerpnt': ['powerpoint'],
                'whatsapp.root': ['whatsapp'], 'olk': ['outlook'], 'ms-teams': ['teams']}


# The open app a sentence names, by its whole name or first word ("Spotify",
# "notepad", "WhatsApp" for "WhatsApp.Root") or a spoken name above; None when
# it names none. Stricter than match_app: "write a note to Dana" names no app.
def named_app(sentence: str, names: List[str]) -> Optional[str]:
    text = f" {' '.join(re.sub(r'[^\w]+', ' ', (sentence or '').lower()).split())} "
    for name in sorted(names, key=len, reverse=True):
        key = name.lower()
        first = re.split(r'[\s._-]+', key)[0]
        spoken = [key.replace('.', ' ')] + ([first] if len(first) >= 4 else []) + SPOKEN_NAMES.get(key, [])
        if any(f" {word} " in text for word in spoken):
            return name
    return None


# ── A step for real ──────────────────────────────────────────────────────────

# Waits for a control to appear (a menu item after the menu opened): exactly
# one match, or [] / several when time runs out.
def wait_for_control(call, app: str, name: str, role: str = None, seconds: float = APPEAR_SECONDS,
                     sleep: Callable[[float], None] = time.sleep, window: Optional[str] = None) -> List[dict]:
    deadline = time.monotonic() + seconds
    found: List[dict] = []
    while True:
        try:
            found = find_control(call, app, name, role, window=window)
        except DesktopStopped:
            return []
        except DesktopError:
            found = []
        if len(found) == 1 or time.monotonic() >= deadline:
            return found
        sleep(APPEAR_POLL_S)


# The running app a spoken name means, waiting for it to start (up to 10 s).
def wait_for_app(call, spoken: str, seconds: float = 10.0, sleep: Callable[[float], None] = time.sleep):
    deadline = time.monotonic() + seconds
    while True:
        try:
            app = match_app(spoken, running_apps(call))
        except DesktopStopped:
            return None
        except DesktopError:
            app = None
        if app or time.monotonic() >= deadline:
            return app
        sleep(APPEAR_POLL_S)


# Whether a headless failure is one where --headed physical fallback can help
# (unsupported accessibility pattern, zero-sized bounds, or actionability miss).
def _needs_headed_fallback(envelope: dict) -> bool:
    error = error_of(envelope)
    code = str(error.get('code') or '').upper()
    msg = str(error.get('message') or '').lower()
    # POLICY_DENIED is deliberately not here: a refusal is never retried
    # with real mouse and keyboard input.
    if code == 'POLICY_DENIED':
        return False
    if code in ('ACTION_NOT_SUPPORTED', 'NOT_ACTIONABLE', 'ELEMENT_NOT_ACTIONABLE'):
        return True
    return any(hint in msg for hint in (
        'not actionable', 'not available', 'not supported', 'requires --headed', 'zero-sized',
    ))


# Builds the extra CLI args for a ref-based action.
def _ref_extra(action: str, op: dict) -> List[str]:
    if action == 'set_text':
        return [op.get('text', '')]
    if action == 'select':
        return [op.get('option', '')]
    if action == 'scroll':
        direction = str(op.get('direction') or 'down').lower()
        if direction not in ('up', 'down', 'left', 'right'):
            direction = 'down'
        amount = max(1, min(20, int(op.get('amount') or 3)))
        return ['--direction', direction, '--amount', str(amount)]
    if action == 'type':
        return [op.get('text', '')]
    return []


# The command for a step on a control: most take the ref as their one
# argument; drag takes it as --from, with the control it goes to as --to.
def _ref_command(command: str, flags: List[str], ref: str, extra: List[str], op: dict) -> List[str]:
    if command == 'drag':
        return [command, *flags, '--from', ref, '--to', op.get('target_ref') or '',
                '--duration', str(DRAG_MS)]
    return [command, *flags, '--', ref, *extra]


# Runs a window-level command (focus, minimize, maximize, restore, move, resize).
# The program takes a negative number only written with "=" (a screen to the
# left of or above the main one).
def _perform_window(action: str, op: dict, call) -> tuple:
    cmd = WINDOW_COMMANDS[action]
    target = ['--window-id', op['window']] if op.get('window') else ['--app', op['app']]
    extra: List[str] = []
    if action == 'window_move':
        extra = [f"--x={int(op.get('x', 0))}", f"--y={int(op.get('y', 0))}"]
    elif action == 'window_resize':
        extra = [f"--width={max(100, int(op.get('width', 800)))}", f"--height={max(100, int(op.get('height', 600)))}"]
    envelope = call([cmd, *target, *extra])
    return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))


# ── Steps at a point of the screen ──

def _xy(point) -> str:
    return f"{int(point[0])},{int(point[1])}"


# ── Input only into a window that is in front ──

# The handle in an agent-desktop window id ("w-197518"), or None.
def _window_handle(window_id) -> Optional[int]:
    match = re.fullmatch(r'w-(\d+)', str(window_id or ''))
    return int(match.group(1)) if match else None


# Brings the window an op is aimed at to the front and says whether it is
# there: None when it is, else the sentence to report (the caller adds what
# was not sent). With `bring_front` (Windows' own way, the one "app Soul"
# uses, which also works from a background process) the handle is the number
# in the window id, found from the app's main window when the op names only
# the app; without it (tests, macOS) agent-desktop's focus-window and its answer
# decide. Keys and points are never sent on a guess.
def _window_in_front(op: dict, call, bring_front=None) -> Optional[str]:
    app, window = op.get('app', ''), op.get('window')
    name = app or 'the window'
    refused = f"Windows didn't let Koli bring {name} to the front"
    if bring_front is None:
        target = ['--window-id', window] if window else ['--app', app]
        return None if call(['focus-window', *target]).get('ok') else refused
    handle = _window_handle(window or _main_window(call, app))
    if handle is None:
        return refused
    return None if bring_front(handle) else refused


# Before a step at a point: the window it was planned on is brought to the
# front and must still be where it was when Koli looked, or the point would
# land on something else (another window, another place). (status, why) when
# it isn't ready, None when it is.
def _point_window_ready(op: dict, call, bring_front=None) -> Optional[tuple]:
    window, seen = op.get('window'), op.get('window_bounds')
    if not window or not seen:
        # Nothing to check against: a point that names no window isn't sent.
        return 'skipped', "it isn't known which window the point is in"
    refusal = _window_in_front(op, call, bring_front)
    if refusal:
        return 'skipped', f'{refusal}: nothing was clicked'
    envelope = call(['list-windows', '--app', op.get('app', '')])
    if not envelope.get('ok'):
        return 'skipped', "the window's place couldn't be checked"
    now = next((w for w in (envelope.get('data') or []) if isinstance(w, dict) and w.get('id') == window), None)
    if now is None or now.get('minimized'):
        return 'skipped', "the window isn't there any more"
    b = now.get('bounds') or {}
    if any(abs(float(b.get(k, 0)) - float(seen.get(k, 0))) > MOVED_PX for k in ('x', 'y', 'width', 'height')):
        return 'skipped', 'the window moved since Koli looked at it'
    return None


# The modifiers a click holds ("ctrl", "shift", "alt", "meta"), each once.
def _modifier_flags(op: dict) -> List[str]:
    flags: List[str] = []
    for key in op.get('modifiers') or []:
        key = str(key).lower().strip()
        if key in ('ctrl', 'shift', 'alt', 'meta') and f'--modifiers={key}' not in flags:
            flags.append(f'--modifiers={key}')
    return flags


# A drawing: each stroke is a list of points joined by short straight drags,
# one after another, so a line through many points is a curve and a stroke of
# one point is a dot. The lines go to the program in batches (one start of it
# for many lines: 0.6 s a line instead of 1 s), each batch well inside its
# 15 s, and stop at the first that fails. A Cancel kills the batch drawing
# now (run()) and no batch starts after it: 'cancelled', saying how much of
# the drawing was made.
def _draw(op: dict, call) -> tuple:
    entries: List[dict] = []
    for stroke in op.get('strokes') or []:
        points = [p for p in stroke if isinstance(p, (list, tuple)) and len(p) == 2]
        if len(points) == 1:
            entries.append({'command': 'mouse-click', 'args': {'xy': _xy(points[0])}})
        for start, end in zip(points, points[1:]):
            entries.append({'command': 'drag', 'args': {'from_xy': _xy(start), 'to_xy': _xy(end),
                                                        'duration': STROKE_MS, 'drop_delay': 0}})
    stopped = len(entries) > MAX_DRAW_LINES
    entries = entries[:MAX_DRAW_LINES]
    for first in range(0, len(entries), DRAW_BATCH):
        envelope = call(['--headed', 'batch', json.dumps(entries[first:first + DRAW_BATCH]), '--stop-on-error'])
        if is_stopped(envelope):
            return 'cancelled', f'{STOPPED_MSG}: {_lines_drawn(first, len(entries))}'
        if not envelope.get('ok'):
            return 'failed', message_of(envelope)
        # The batch may answer ok with an entry that failed or never started.
        data = envelope.get('data') or {}
        broken = next((r for r in data.get('results') or [] if isinstance(r, dict) and not r.get('ok')), None)
        if broken is not None or data.get('not_started_entries'):
            return 'failed', message_of(broken or {}) if broken else 'a line of the drawing was not drawn'
    return 'done', f'stopped after {MAX_DRAW_LINES} lines' if stopped else ''


# "12 of 40 lines drawn": the lines of the batches that ended before the
# Cancel (the killed batch may have drawn a few more).
def _lines_drawn(finished: int, total: int) -> str:
    if not finished:
        return f'the drawing had just started ({total} lines planned)'
    return f'{finished} of {total} lines drawn'


def _perform_point(op: dict, call, bring_front=None) -> tuple:
    not_ready = _point_window_ready(op, call, bring_front)
    if not_ready:
        return not_ready
    action = op['action']
    if action == 'mouse_click':
        args = ['mouse-click', '--headed', f"--xy={_xy((op['x'], op['y']))}",
                '--button', str(op.get('button') or 'left'), '--count', str(max(1, min(3, int(op.get('count') or 1)))),
                *_modifier_flags(op)]
    elif action == 'mouse_move':
        args = ['mouse-move', '--headed', f"--xy={_xy((op['x'], op['y']))}"]
    elif action == 'mouse_wheel':
        args = ['mouse-wheel', '--headed', f"--x={int(op['x'])}", f"--y={int(op['y'])}",
                f"--dx={int(op.get('dx') or 0)}", f"--dy={int(op.get('dy') or 0)}", *_modifier_flags(op)]
    elif action == 'drag_points':
        args = ['drag', '--headed', f"--from-xy={_xy(op['from'])}", f"--to-xy={_xy(op['to'])}",
                '--duration', str(DRAG_MS)]
    else:
        return _draw(op, call)
    envelope = call(args)
    return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))


# ── Starting an app by name ──

# agent-desktop's `launch` starts a bare name only from System32 or the
# Windows folder (it can't start Store apps by name), and that is where the
# shells and admin tools live (cmd, PowerShell, diskpart, shutdown...). So
# only these harmless built-in apps are started by name; anything else is a
# Start-menu shortcut or a system() command, which the reviewer rates. A name a
# page talked the AI into can't reach more. {spoken name: program}.
LAUNCHABLE = {'notepad': 'notepad', 'paint': 'mspaint', 'mspaint': 'mspaint', 'calculator': 'calc',
              'calc': 'calc', 'character map': 'charmap', 'charmap': 'charmap', 'magnifier': 'magnify',
              'magnify': 'magnify', 'on-screen keyboard': 'osk', 'osk': 'osk', 'wordpad': 'write',
              'snipping tool': 'snippingtool', 'snippingtool': 'snippingtool'}


# The program to start for a spoken name, or None when Koli doesn't start it
# by name. One check for every way an app is started by name (a script's
# open_app(), the loop's "open_app" step).
def launchable(name: str) -> Optional[str]:
    return LAUNCHABLE.get(' '.join(str(name or '').lower().replace('.exe', '').split()))


# ── Waiting and the clipboard ──

# A pause, or until a text shows in the app (a page that loads, "Saved").
def _perform_wait(op: dict, call) -> tuple:
    ms = int(min(WAIT_LIMIT_S, max(0.1, float(op.get('seconds') or 2))) * 1000)
    text = str(op.get('text') or '').strip()
    if text:
        target = ['--window-id', op['window']] if op.get('window') else ['--app', op.get('app', '')]
        envelope = call(['wait', '--text', text, *target, '--timeout', str(ms)])
        if envelope.get('ok'):
            return 'done', f'“{text}” is there'
        if error_of(envelope).get('code') == 'TIMEOUT':
            return 'failed', f'“{text}” didn\'t show in {ms / 1000:g} s'
        return 'failed', message_of(envelope)
    envelope = call(['wait', str(ms)])
    return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))


# What the clipboard holds, read for the next round (the AI copied something
# in one app to use in another), or text put on it. The text read goes on the
# op as `read_text`, which the loop takes off before the op is kept: it reaches
# the AI's next round only, never the history or the log (it may be a password).
CLIPBOARD_SHOWN = 500


def _perform_clipboard(op: dict, call) -> tuple:
    if op['action'] == 'clipboard_set':
        envelope = call(['clipboard-set', '--', str(op.get('text') or '')])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    envelope = call(['clipboard-get'])
    if not envelope.get('ok'):
        return 'failed', message_of(envelope)
    data = envelope.get('data') or {}
    text = str(data.get('text') or '') if data.get('found', True) else ''
    if not text:
        return 'done', 'the clipboard has no text'
    shown = ' '.join(text.split())
    op['read_text'] = f'{shown[:CLIPBOARD_SHOWN]}{"…" if len(shown) > CLIPBOARD_SHOWN else ""}'
    return 'done', f'read {len(text)} characters'


# A control planned unseen (an earlier step was to make it appear) is judged
# by the name it really has before it is pressed: the planned "Place" may be
# "Place order". Returns that name when it may not be pressed: it differs from
# the planned one and is on the danger list, or differs and the reviewer never
# rated the step. The planned name itself was judged before the run (with your
# password when it asked), so the same name passes. None when it may.
def _unchecked_real_name(op: dict, control: dict) -> Optional[str]:
    if op.get('seen') is not False:
        return None
    from .policy import NOT_HARMLESS_LABELS, ui_dangers
    planned, real = str(op.get('name') or ''), str(control.get('name') or '')
    if ' '.join(real.lower().split()) == ' '.join(planned.lower().split()):
        return None
    # A real name that leaves, unsubscribes or archives wasn't what was rated either.
    risky = ui_dangers(real) or any(label.search(real) for label in NOT_HARMLESS_LABELS)
    return real if risky or not op.get('risk') else None


# Runs one recorded step ({'op': 'ui', 'action', 'app', 'name', 'role', 'ref',
# 'text', 'option', ...}). Returns (status, detail): 'done', 'skipped' (the
# control isn't there, nothing was pressed), 'failed' or 'cancelled' (you
# stopped it while it ran). A step that may have
# landed is never repeated: only a stale ref the program says it didn't use is
# found again and tried once more. When `headed=True`, headless-only failures
# automatically fall back to --headed physical delivery.
def perform(op: dict, call, sleep: Callable[[float], None] = time.sleep, headed: bool = False,
            bring_front: Optional[Callable[[int], bool]] = None) -> tuple:
    # A Cancel during the step (the program killed, or not started) ends it
    # 'cancelled', not 'failed' or 'skipped': you stopped it, and it may have
    # done part of its work (it counts as a change, never repeated).
    cut = []

    def watched(args):
        envelope = call(args)
        if is_stopped(envelope):
            cut.append(True)
        return envelope

    status, detail = _perform(op, watched, sleep, headed, bring_front)
    if cut and status != 'done':
        return 'cancelled', detail if status == 'cancelled' else STOPPED_MSG
    return status, detail


def _perform(op: dict, call, sleep: Callable[[float], None], headed: bool,
             bring_front: Optional[Callable[[int], bool]]) -> tuple:
    if op.get('pending_app'):
        # Opened by an earlier step: its running name, once it is there. The
        # op keeps it, so the history and Undo name the real app.
        app = wait_for_app(call, op['app'], sleep=sleep)
        if app is None:
            return 'skipped', f"{op['app']} didn't open"
        op['app'] = app
        op.pop('pending_app', None)
    action, app = op['action'], op.get('app', '')
    if action == 'close_app':
        envelope = call(['close-app', app])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action in WINDOW_COMMANDS:
        return _perform_window(action, op, call)
    if action == 'open_surface':
        envelope = call(['open-system-surface', str(op.get('name') or 'start-menu')])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action == 'dismiss_notification':
        if op.get('index') is not None:
            envelope = call(['dismiss-notification', str(int(op['index']))])
        else:
            args = ['dismiss-all-notifications'] + (['--app', app] if app else [])
            envelope = call(args)
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action == 'notification_action':
        envelope = call(['notification-action', str(int(op.get('index', 0))), str(op.get('option') or '')])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action == 'notifications':
        # Read for the AI's next round only (`read_text`, like the clipboard).
        try:
            items = list_notifications(call)
        except DesktopError as e:
            return 'failed', str(e)
        lines = [f"[{i}] {n.get('app') or n.get('title') or 'Notification'}: "
                 f"{' '.join(str(n.get('body') or n.get('text') or '').split())[:160]}" for i, n in enumerate(items[:20])]
        if lines:
            op['read_text'] = ' | '.join(lines)
        return 'done', f'{len(items)} notification{"s" if len(items) != 1 else ""}'
    if action == 'wait':
        return _perform_wait(op, call)
    if action in ('clipboard_get', 'clipboard_set'):
        return _perform_clipboard(op, call)
    if action == 'launch':
        name = str(op.get('name') or app).strip()
        program_name = launchable(name)
        if not program_name:
            return 'failed', f"Koli doesn't start {name} by name: open it from the Start menu"
        envelope = call(['launch', '--activate', '--', program_name])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action in HEADED_ONLY and not headed:
        return 'failed', HEADED_OFF_MSG
    if action == 'press':
        # Keys go only into a window confirmed in front. With no app and no
        # window named they go where the user is, as before.
        if app or op.get('window'):
            refusal = _window_in_front(op, call, bring_front)
            if refusal:
                return 'skipped', f'{refusal}: no key was pressed'
        envelope = call(['press', '--headed', str(op.get('keys') or op.get('text') or '')])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action in POINT_ACTIONS:
        return _perform_point(op, call, bring_front)

    # A step on a control that is sent as real mouse input (--headed) lands
    # wherever the control is on screen: only in a window confirmed in front.
    # Steps by name without --headed keep working in a background window.
    if action in HEADED_ONLY:
        refusal = _window_in_front(op, call, bring_front)
        if refusal:
            return 'skipped', f'{refusal}: nothing was sent'
    extra = _ref_extra(action, op)
    command = COMMANDS[action]
    flags = ['--headed'] if action in HEADED_ONLY else []
    ref = op.get('ref')
    envelope = call(_ref_command(command, flags, ref, extra, op)) if ref else None
    if envelope is not None and not envelope.get('ok'):
        if error_of(envelope).get('code') in REFIND_CODES and _safe_to_repeat(envelope):
            envelope = None
    if envelope is None:
        found = wait_for_control(call, app, op['name'], op.get('role'), sleep=sleep, window=op.get('window'))
        if not found:
            return 'skipped', f"“{op['name']}” isn't in {app}"
        if len(found) > 1:
            return 'skipped', f"{len(found)} controls in {app} are called “{op['name']}”"
        unchecked = _unchecked_real_name(op, found[0])
        if unchecked:
            return 'skipped', f'it is called “{unchecked}”: not pressed without a check'
        ref = found[0]['ref_id']
        envelope = call(_ref_command(command, flags, ref, extra, op))
    # Automatic --headed fallback when headless delivery isn't supported by the control.
    # The real keyboard and mouse go only into a window confirmed in front.
    if not envelope.get('ok') and headed and action not in HEADED_ONLY and ref and _needs_headed_fallback(envelope):
        if action in HEADED_FALLBACK:
            refusal = _window_in_front(op, call, bring_front)
            if refusal:
                return 'skipped', f'{refusal}: nothing was sent'
            if action == 'set_text':
                envelope = call(['type', '--headed', '--', ref, op.get('text', '')])
            else:
                envelope = call([command, '--headed', '--', ref, *extra])
    if envelope.get('ok'):
        return 'done', ''
    # It landed, but reading it back didn't show the change (a Notepad menu
    # item says nothing about being on): done, and the bubble says so.
    if (error_of(envelope).get('details') or {}).get('kind') == 'post_action_verification':
        return 'done', UNCONFIRMED
    return 'failed', message_of(envelope)


# ── Notifications (read-only) ────────────────────────────────────────────────

# Lists Windows Notification Center items (optionally filtered by app name).
def list_notifications(call: Callable[[List[str]], dict], app: str = '') -> List[dict]:
    args = ['list-notifications'] + (['--app', app] if app else [])
    envelope = call(args)
    if not envelope.get('ok'):
        raise _error_for(envelope)
    data = envelope.get('data') or {}
    return list(data.get('notifications') or [])
