# agent/desktop.py
# Koli's hands in other apps: the agent-desktop program
# (github.com/vercel-labs/agent-desktop) reads any app's buttons, fields and
# menus through Windows UI Automation (the accessibility tree on macOS and
# Linux) and presses them without moving the mouse or taking focus. Here:
# finding the program, running one command and reading its JSON answer,
# matching a spoken app name to a running app, finding a control, doing one
# step for real (with optional --headed keyboard/mouse fallback when headless
# isn't supported by an app), window management, Windows notifications, system
# surfaces, and what the AI sees of an app each round of the step-by-step loop.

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

# The step names Koli uses → the program's commands.
COMMANDS = {
    'click': 'click', 'set_text': 'set-value', 'toggle': 'toggle', 'select': 'select',
    'check': 'check', 'uncheck': 'uncheck',
    'right_click': 'right-click', 'clear': 'clear', 'focus': 'focus',
    'expand': 'expand', 'collapse': 'collapse', 'scroll': 'scroll', 'scroll_to': 'scroll-to',
    'press': 'press', 'double_click': 'double-click', 'hover': 'hover',
    'drag': 'drag', 'mouse_click': 'mouse-click',
}
# Actions that require physical input (--headed).
HEADED_ONLY = {'press', 'double_click', 'hover', 'drag', 'mouse_click'}
# Window-level actions that target an app/window rather than a control ref.
WINDOW_COMMANDS = {
    'window_focus': 'focus-window', 'window_minimize': 'minimize',
    'window_maximize': 'maximize', 'window_restore': 'restore',
    'window_move': 'move-window', 'window_resize': 'resize-window',
}
HEADED_OFF_MSG = 'Keyboard and mouse fallback is turned off (Settings › AI › AI actions)'


class DesktopError(Exception):
    """agent-desktop refused or failed; the message is for the bubble."""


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
# Never raises: a missing program or a timeout is an envelope too.
def run(args: List[str], timeout: float = RUN_SECONDS) -> dict:
    exe = program()
    if not exe:
        return _failure('NOT_INSTALLED', f'agent-desktop is not installed ({INSTALL_HINT})')
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
    try:
        done = subprocess.run([exe, *[str(a) for a in args]], capture_output=True, timeout=timeout,
                              creationflags=flags, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        # It may have acted: never "safe" to repeat.
        return {'ok': False, 'error': {'code': 'TIMEOUT', 'message': f'it took longer than {int(timeout)} s',
                                       'disposition': {'delivery': 'unknown', 'retry': 'unsafe'}}}
    except OSError as e:
        return _failure('NOT_RUN', str(e))
    try:
        envelope = json.loads(done.stdout.decode('utf-8', errors='replace'))
    except ValueError:
        return _failure('BAD_ANSWER', done.stderr.decode('utf-8', errors='replace').strip()[:200] or 'no answer')
    return envelope if isinstance(envelope, dict) else _failure('BAD_ANSWER', 'no answer')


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
        raise DesktopError(message_of(envelope))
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
        raise DesktopError(message_of(envelope))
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
# 'value', 'states'}; `window` is the window looked at (two Notepads: the
# focused one), `image` {'mime', 'data'} or None. Reading the controls and
# taking the picture run side by side: each takes 1.5-3 s in a Chromium app.
def see(call, app: str, words: List[str] = (), picture: bool = True, window: Optional[str] = None) -> dict:
    shot = {}

    def take_picture():
        shot['envelope'] = call(['screenshot', *(['--window-id', window] if window else ['--app', app])])
    painter = threading.Thread(target=take_picture, daemon=True) if picture else None
    if painter:
        painter.start()
    envelope, window = _observe(call, ['snapshot', '-i', '--compact', '--max-depth', str(SEE_DEPTH),
                                       '--timeout-ms', str(FIND_TIMEOUT_MS)], app, window)
    controls = _numbered((envelope.get('data') or {}).get('tree'), words)
    image = None
    if painter:
        painter.join(RUN_SECONDS)
        shot_envelope = shot.get('envelope') or {}
        if error_of(shot_envelope).get('code') == 'AMBIGUOUS_TARGET' and window:
            # Two windows: the picture of the one whose controls were read.
            shot_envelope = call(['screenshot', '--window-id', window])
        image = _small_picture(((shot_envelope.get('data') or {}) if shot_envelope.get('ok') else {}).get('data'))
    return {'app': app, 'window': window, 'controls': controls, 'image': image}


# Out of view, a label needs two of the request's words (one when it has only
# one): "Daily Mix 5" for "play daily mix 5", not every card's hidden "Play".
def _numbered(tree, words) -> List[dict]:
    wanted = list(dict.fromkeys(w for w in (str(w).lower() for w in words) if len(w) >= 3))
    needed = min(2, len(wanted))
    on_screen, hidden = [], []

    def walk(node):
        if not isinstance(node, dict):
            return
        name = ' '.join(str(node.get('name') or '').split())[:100]
        if node.get('ref_id') and name and node.get('role') not in WRAPPER_ROLES:
            entry = {'role': node.get('role') or 'control', 'name': name, 'ref': node['ref_id'],
                     'value': node.get('value'), 'states': node.get('states') or []}
            if _usable(node):
                on_screen.append(entry)
            elif needed and 'disabled' not in entry['states'] \
                    and sum(w in name.lower() for w in wanted) >= needed:
                hidden.append(entry)
        for child in node.get('children') or []:
            walk(child)
    walk(tree)
    controls = (on_screen + hidden)[:SEE_LIMIT]
    for n, entry in enumerate(controls, 1):
        entry['n'] = n
    return controls


# A window's PNG (base64) made small enough to send each round: at most
# PICTURE_WIDTH wide, as JPEG. The PNG as it is when Pillow can't read it.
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
        return {'mime': 'image/jpeg', 'data': base64.b64encode(out.getvalue()).decode('ascii')}
    except Exception:
        return {'mime': 'image/png', 'data': data}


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
    if action == 'drag' and op.get('target_ref'):
        return [op['target_ref']]
    return []


# Runs a window-level command (focus, minimize, maximize, restore, move, resize).
def _perform_window(action: str, op: dict, call) -> tuple:
    cmd = WINDOW_COMMANDS[action]
    target = ['--window-id', op['window']] if op.get('window') else ['--app', op['app']]
    extra: List[str] = []
    if action == 'window_move':
        extra = [str(int(op.get('x', 0))), str(int(op.get('y', 0)))]
    elif action == 'window_resize':
        extra = [str(int(op.get('width', 800))), str(int(op.get('height', 600)))]
    envelope = call([cmd, *target, *extra])
    return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))


# Runs one recorded step ({'op': 'ui', 'action', 'app', 'name', 'role', 'ref',
# 'text', 'option', ...}). Returns (status, detail): 'done', 'skipped' (the
# control isn't there, nothing was pressed) or 'failed'. A step that may have
# landed is never repeated: only a stale ref the program says it didn't use is
# found again and tried once more. When `headed=True`, headless-only failures
# automatically fall back to --headed physical delivery.
def perform(op: dict, call, sleep: Callable[[float], None] = time.sleep, headed: bool = False) -> tuple:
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
    if action in HEADED_ONLY and not headed:
        return 'failed', HEADED_OFF_MSG
    if action == 'press':
        # Focus the target app first when one is named so keys land there.
        if app or op.get('window'):
            target = ['--window-id', op['window']] if op.get('window') else ['--app', app]
            call(['focus-window', *target])
        envelope = call(['press', '--headed', str(op.get('keys') or op.get('text') or '')])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))
    if action == 'mouse_click':
        envelope = call(['mouse-click', '--headed', str(int(op.get('x', 0))), str(int(op.get('y', 0)))])
        return ('done', '') if envelope.get('ok') else ('failed', message_of(envelope))

    extra = _ref_extra(action, op)
    command = COMMANDS[action]
    flags = ['--headed'] if action in HEADED_ONLY else []
    ref = op.get('ref')
    envelope = call([command, *flags, '--', ref, *extra]) if ref else None
    if envelope is not None and not envelope.get('ok'):
        if error_of(envelope).get('code') in REFIND_CODES and _safe_to_repeat(envelope):
            envelope = None
    if envelope is None:
        found = wait_for_control(call, app, op['name'], op.get('role'), sleep=sleep, window=op.get('window'))
        if not found:
            return 'skipped', f"“{op['name']}” isn't in {app}"
        if len(found) > 1:
            return 'skipped', f"{len(found)} controls in {app} are called “{op['name']}”"
        ref = found[0]['ref_id']
        envelope = call([command, *flags, '--', ref, *extra])
    # Automatic --headed fallback when headless delivery isn't supported by the control.
    if not envelope.get('ok') and headed and action not in HEADED_ONLY and ref and _needs_headed_fallback(envelope):
        if action == 'set_text':
            envelope = call(['type', '--headed', '--', ref, op.get('text', '')])
        elif action in ('click', 'right_click', 'scroll', 'focus'):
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
        raise DesktopError(message_of(envelope))
    data = envelope.get('data') or {}
    return list(data.get('notifications') or [])
