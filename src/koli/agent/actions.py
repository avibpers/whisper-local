# agent/actions.py
# Koli's actions, the only things an AI-written script can call. A script runs
# once, in rehearsal: the Recorder finds files for real (read-only) and writes
# down every change it would make as an operation, without touching anything.
# replay() then runs that list for real, checking each source again, and
# returns what each step did with what undoes it. Nothing here overwrites a
# file: a taken name becomes "name (2)". Text works the same way: the
# selection, the clipboard and the AI's answer are read in rehearsal, the
# paste and the copy happen in replay.

import difflib
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from .world import World

logger = logging.getLogger(__name__)

MAX_RESULTS = 500
MAX_DEPTH = 3
FIND_SECONDS = 3.0
MAX_OPEN = 10
MAX_SYSTEM = 5            # system commands in one request
PLAIN_VALUE = re.compile(r'[\w .,:+\-]{1,200}')   # what may fill {before} in an undo
MISSING_LIKE = 0.5        # how alike a real folder's name must be to offer it ("API" → "avi")
MAX_WEIGHT_COUNT = 1000
# Calls into agent-desktop while rehearsing one request (each can take 2-3 s in
# a Chromium app; a ui() whose exact label misses makes two).
MAX_UI_READS = 24
MAX_UI_STEPS = 20         # steps in other apps in one request
MAX_UNDO_TEXT = 2000      # a field's old text kept so Undo can put it back
MAX_TEXT = 20000          # characters of selected or clipboard text one request works on
MAX_AI_CALLS = 3          # ai() calls in one request (translate, then shorten...)
MAX_SAID = 4000           # an answer say() shows: a translation is as long as its text
# Command lines: Ctrl+C stops the running program when nothing is selected,
# and text typed there runs. Also every WSL distribution's own exe (ubuntu*, debian*).
CONSOLES = {'cmd.exe', 'powershell.exe', 'pwsh.exe', 'windowsterminal.exe', 'conhost.exe', 'wsl.exe',
            'mintty.exe', 'wezterm-gui.exe', 'alacritty.exe', 'bash.exe', 'wt.exe', 'conemu.exe',
            'conemu64.exe', 'putty.exe', 'tabby.exe', 'hyper.exe'}
CONSOLE_PREFIXES = ('ubuntu', 'debian')


def is_console(exe: str) -> bool:
    exe = str(exe or '').lower()
    return exe in CONSOLES or exe.startswith(CONSOLE_PREFIXES)

KINDS = {
    'image': {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.heic', '.tif', '.tiff', '.svg', '.raw', '.cr2', '.nef'},
    'video': {'.mp4', '.mov', '.avi', '.mkv', '.webm', '.wmv', '.m4v'},
    'audio': {'.mp3', '.wav', '.flac', '.m4a', '.aac', '.ogg', '.wma', '.opus'},
    'document': {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.rtf', '.odt', '.csv', '.md'},
    'archive': {'.zip', '.rar', '.7z', '.tar', '.gz'},
}
# Opening one of these runs it.
EXECUTABLE = {'.exe', '.bat', '.cmd', '.ps1', '.vbs', '.vbe', '.js', '.jse', '.wsf', '.wsh', '.msi', '.msc',
              '.lnk', '.scr', '.com', '.reg', '.pif', '.cpl', '.hta', '.jar', '.url', '.appref-ms', '.py', '.pyw'}
# What open() opens: an allow-list, since any unknown extension may be tied
# to a program that runs it (.py opens in the Python launcher).
OPENABLE = set().union(*KINDS.values()) | {'.html', '.htm', '.json', '.log', '.xml', '.epub'}
OPEN_REFUSED = "Koli opens documents, pictures, music, videos, web pages and folders, not {name}"
KNOWN_FOLDERS = ('downloads', 'desktop', 'documents', 'pictures', 'music', 'videos', 'home')
# Why other apps can't be used, by Backend.desktop_missing().
DESKTOP_MISSING = {
    'off': "Using other apps is turned off (Settings › AI › AI actions › Use other apps)",
    'not installed': "Koli can't use other apps yet: install agent-desktop (npm install -g agent-desktop)",
}


class ActionError(Exception):
    """Something a script asked for that can't be done; the message is shown."""


# ── Records ──────────────────────────────────────────────────────────────────

class Item:
    # A file or folder. Scripts may read only these fields (sandbox.ATTRS).
    __slots__ = ('name', 'path', 'ext', 'size', 'modified', 'age_days', 'folder', 'is_dir')

    def __init__(self, path: str, is_dir: bool, stat=None):
        p = Path(path)
        self.path = str(p)
        self.name = p.name
        self.ext = '' if is_dir else p.suffix.lower()
        self.folder = str(p.parent)
        self.is_dir = is_dir
        mtime = stat.st_mtime if stat is not None else time.time()
        self.size = 0 if is_dir or stat is None else int(stat.st_size)
        self.modified = datetime.fromtimestamp(mtime).date().isoformat()
        self.age_days = round((time.time() - mtime) / 86400, 1)

    def __repr__(self):
        return f"{'Folder' if self.is_dir else 'File'}({self.path!r})"


# Roles whose on/off state agent-desktop reports ('checked' among the states).
TOGGLE_ROLES = ('checkbox', 'switch', 'togglebutton', 'radiobutton')


class DriveItem:
    # A file or folder in Google Drive. Scripts may read only .id, .name,
    # .url, .size and .modified (sandbox.ATTRS).
    __slots__ = ('id', 'name', 'url', 'size', 'modified', 'is_dir')

    def __init__(self, row: dict):
        self.id = str(row.get('id') or '')
        self.name = str(row.get('name') or '')
        self.url = str(row.get('webViewLink') or '')
        self.size = int(row.get('size') or 0)
        self.modified = str(row.get('modifiedTime') or '')[:10]
        self.is_dir = row.get('mimeType') == 'application/vnd.google-apps.folder'

    def __repr__(self):
        return f"DriveItem({self.name!r}, id={self.id!r})"


class Element:
    # A button, field, menu item... in another app. Scripts may read only
    # .name, .role, .value and .app (sandbox.ATTRS). `ref` is the program's
    # handle on it now; `found` is False for one a step before it makes
    # appear (a menu item after "File"), looked up when the steps really run.
    # `window`: which of the app's windows, when it has several. `.checked`:
    # True or False for a checkbox or switch, None when the control doesn't
    # say (Notepad's menu items don't).
    __slots__ = ('app', 'name', 'role', 'value', 'ref', 'found', 'window', 'checked')

    def __init__(self, app: str, name: str, role: str = '', value=None, ref: str = '', found: bool = True,
                 window: Optional[str] = None, states=None):
        self.app, self.name, self.role, self.ref, self.found = app, name, role or '', ref or '', found
        self.value = value if isinstance(value, str) else None
        self.window = window
        states = [str(s).lower() for s in states or []]
        self.checked = True if 'checked' in states else False if self.role in TOGGLE_ROLES else None

    def __repr__(self):
        return f"Element({self.app!r}, {self.role or 'control'} {self.name!r})"


def can_open(path: str) -> bool:
    return os.path.isdir(path) or (Path(path).suffix.lower() in OPENABLE and Path(path).suffix.lower() not in EXECUTABLE)


def _items(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out.extend(_items(v))
        return out
    return [value]


# ── The platform ─────────────────────────────────────────────────────────────

class Backend:
    # What the actions need from the system; tests pass a fake.
    # `desktop_enabled()`: the setting "Use other apps"; `pictures_enabled()`:
    # "Show the AI the app's screen" (and the model takes pictures);
    # `headed_enabled()`: allow --headed keyboard/mouse fallback in apps;
    # `meeting_finder()`: live MeetingSearch service (or None).
    def __init__(self, desktop_enabled: Callable[[], bool] = lambda: True,
                 pictures_enabled: Callable[[], bool] = lambda: True,
                 headed_enabled: Callable[[], bool] = lambda: True,
                 meeting_finder: Callable[[], object] = lambda: None):
        self.desktop_enabled = desktop_enabled
        self.pictures_enabled = pictures_enabled
        self.headed_enabled = headed_enabled
        self.meeting_finder = meeting_finder
        self.world = World(self._list_windows, self._list_desktops, self._probe_focus)
        # The runner's Cancel (AgentRunner sets it): an agent-desktop call
        # running when you cancel is killed, and none starts after it.
        self.stop_event: Optional[threading.Event] = None
        # The runner's pause (AgentRunner sets it): blocks while she waits for
        # the decision on a new message; no agent-desktop call starts then.
        self.pause_gate: Optional[Callable[[], None]] = None

    # What the live picture reads from the platform (imported when read).
    def _list_windows(self) -> List[dict]:
        from ..platform import window_focus
        return window_focus.windows()

    def _list_desktops(self) -> tuple:
        from ..platform import window_focus
        return window_focus.desktops()

    def _probe_focus(self) -> dict:
        from ..platform import input_watch
        return input_watch.probe_focused() or {}

    def known_folder(self, name: str) -> Optional[str]:
        from ..platform import files
        return files.known_folder(name)

    def apps(self) -> dict:
        from ..platform import files
        return files.start_menu_apps()

    def open_path(self, target: str):
        from ..platform import files
        files.open_path(target)

    def start_app(self, shortcut: str):
        from ..platform import files
        files.start_app(shortcut)

    def to_recycle_bin(self, paths: List[str]) -> bool:
        from ..platform import files
        return files.to_recycle_bin(paths)

    def can_recycle(self, path: str) -> bool:
        from ..platform import files
        return files.can_recycle(path)

    def open_recycle_bin(self):
        from ..platform import files
        files.open_recycle_bin()

    def reveal(self, path: str):
        from ..platform import files
        files.reveal(path)

    # (ok, output) of a system command the AI wrote (agent/system.py).
    def run_system(self, command: str) -> tuple:
        from . import system
        return system.run(command)

    # Other apps (agent/desktop.py): '' when Koli may use them, else why not.
    def desktop_missing(self) -> str:
        from . import desktop
        if not self.desktop_enabled():
            return 'off'
        return '' if desktop.program() else 'not installed'

    # Brings the window with this handle to the front the way "app Soul" does:
    # True once it is there, False when Windows refuses (and always on macOS).
    def bring_front(self, hwnd: int) -> bool:
        from ..platform import window_focus
        try:
            return bool(window_focus.show_window(hwnd))
        except Exception:
            logger.exception('Bringing window %s to the front failed', hwnd)
            return False

    # Moves to virtual desktop `number` (1-based): True once it is in view.
    def switch_desktop(self, number: int) -> bool:
        from ..platform import window_focus
        try:
            return bool(window_focus.switch_desktop(number))
        except Exception:
            logger.exception('Switching to desktop %s failed', number)
            return False

    # Presses Enter in the window in front (only Enter, whatever the send-key
    # setting says): True once the key was sent.
    def press_enter(self) -> bool:
        from ..platform import keyboard
        try:
            keyboard.send_key('enter')
            return True
        except Exception:
            logger.exception('Pressing Enter failed')
            return False

    # An app's window handles in the order you'd see them (this desktop's
    # first, most recently used first); [] when the platform can't say.
    def window_order(self, exe: str) -> List[int]:
        from ..platform import window_focus
        try:
            return list(window_focus.window_order(exe))
        except Exception:
            logger.exception('Listing the windows of %s failed', exe)
            return []

    # One agent-desktop command → its JSON envelope; cut short by a Cancel.
    def desktop(self, args: List[str]) -> dict:
        from . import desktop
        return desktop.run(args, cancel=self.stop_event, pause=self.pause_gate)

    # ── Text: the selection, the clipboard, the AI ──

    # {'exe', 'pid', 'hwnd', ...} of the window you are in ({} when unknown).
    def foreground(self) -> dict:
        from ..platform import foreground
        return foreground.get_foreground_app() or {}

    # Whether the focused field is a password field (nothing is pasted there).
    def focused_is_password(self) -> bool:
        try:
            from ..platform import input_watch
            return bool((input_watch.probe_focused() or {}).get('password'))
        except Exception:
            return False

    def read_selection(self) -> str:
        from ..clipboard_manager import read_selection
        return read_selection()

    def clipboard_text(self) -> str:
        import pyperclip
        try:
            return pyperclip.paste() or ''
        except Exception:
            return ''

    def set_clipboard(self, text: str) -> bool:
        import pyperclip
        pyperclip.copy(text)
        return True

    def paste(self, text: str) -> bool:
        from ..clipboard_manager import paste_through_clipboard
        from ..platform import IS_MACOS
        return paste_through_clipboard(text, ('cmd', 'v') if IS_MACOS else ('ctrl', 'v'))

    # (ok, text or why not): the Rewrite model does `instruction` with `text`,
    # as Rephrase does (the default model and its fallbacks when Rewrite has
    # none of its own).
    def ai_text(self, instruction: str, text: str) -> tuple:
        from .. import llm
        from ..llm import prompts
        result = llm.complete('rewrite', prompts.rewrite(instruction, text))
        return (True, result.text.strip()) if result.text else (False, result.error or 'The AI model gave no answer')

    # ── Koli internal tools: meetings, Drive, history, stats, web ──

    def ask_meetings(self, question: str) -> str:
        from . import koli_tools
        return koli_tools.ask_meetings(self.meeting_finder(), question)

    def search_meetings(self, query: str, limit: int = 5) -> str:
        from . import koli_tools
        return koli_tools.search_meetings(self.meeting_finder(), query, limit=limit)

    def drive_search(self, query: str = '', folder: str = '', limit: int = 20) -> List[dict]:
        from . import koli_tools
        return koli_tools.drive_search(query=query, folder=folder, limit=limit)

    def drive_upload(self, local_path: str, folder: str = '') -> dict:
        from . import koli_tools
        return koli_tools.drive_upload(local_path, folder=folder)

    def drive_download(self, file_id: str, target_dir: str) -> str:
        from . import koli_tools
        return koli_tools.drive_download(file_id, target_dir)

    def drive_share(self, file_id: str) -> str:
        from . import koli_tools
        return koli_tools.drive_share(file_id)

    def dictation_history(self, text: str = '', period: str = 'all', limit: int = 10) -> str:
        from . import koli_tools
        return koli_tools.dictation_history(text=text, period=period, limit=limit)

    def dictation_stats(self, days: int = 14) -> str:
        from . import koli_tools
        return koli_tools.dictation_stats(days=days)

    def read_web(self, url: str) -> str:
        from . import koli_tools
        return koli_tools.read_web(url, max_chars=MAX_TEXT)

    def web_search(self, query: str) -> str:
        from .. import llm
        messages = [
            {'role': 'system', 'content': 'Search the web and answer concisely and accurately with the requested facts.'},
            {'role': 'user', 'content': str(query or '').strip()},
        ]
        result = llm.complete('commands', messages, web=True)
        if not result.ok or not result.text:
            raise RuntimeError(result.error or 'Web search gave no answer')
        return result.text.strip()


# ── Rehearsal ────────────────────────────────────────────────────────────────

class Recorder:
    # Runs the actions in rehearsal. `ops` is the list of operations, `said`
    # what the script wants shown, `notes` what Koli found it needn't do (a
    # folder that's already there), `trace` each call with its literal
    # arguments (files left out), for telling repeats apart.
    # `command_exists(phrase)`: whether a fixed voice command has that phrase.
    # `previous`: where the last action put things, for last(). `aliases`:
    # folder names you confirmed ({'api': 'avi'}); `missing`: folders looked
    # for and not found, each with the closest real one (_note_missing).
    # `sentence`: what you said, for telling your own words from the AI's.
    def __init__(self, backend: Backend, command_exists: Callable[[str], bool] = lambda p: False,
                 previous: List[str] = (), aliases: Optional[dict] = None, sentence: str = ''):
        self.backend = backend
        self.sentence = str(sentence or '')
        self._target = None       # the window window() found: write() and send() go there
        self._desktop = None      # the desktop in view once the plan's desktop() steps ran
        self.command_exists = command_exists
        self.previous = list(previous or [])
        self.aliases = {str(k).lower(): v for k, v in (aliases or {}).items()}
        self.missing: List[dict] = []
        self.ops: List[dict] = []
        self.said: List[str] = []
        self.notes: List[str] = []
        self.trace: List[tuple] = []
        self._planned_dirs = set()
        self._taken = {}          # folder → names the plan will create there
        self._apps = None
        self._running = None      # apps open now, from agent-desktop
        self._ui_reads = 0
        self._ai_calls = 0
        self._text_window = None  # the window selection() read from: paste() goes there
        # Seconds spent waiting for agent-desktop or the AI model: not the
        # script's own time (sandbox.MAX_SECONDS), since one look into Chrome
        # takes 2-3 s and a translation several.
        self.waited = 0.0

    def functions(self) -> dict:
        names = (
            'folder', 'find_files', 'find_folders', 'newest', 'oldest', 'largest', 'last', 'open', 'open_app',
            'copy', 'move', 'rename', 'make_folder', 'delete', 'system', 'run_command', 'say',
            'apps_open', 'app_is_open', 'ui', 'ui_find', 'ui_click', 'ui_set_text', 'ui_toggle', 'ui_check', 'ui_select',
            'ui_right_click', 'ui_clear', 'ui_focus', 'ui_expand', 'ui_collapse', 'ui_scroll', 'ui_scroll_to',
            'ui_press', 'ui_double_click', 'ui_hover', 'ui_triple_click', 'ui_type', 'ui_drag', 'ui_wait',
            'window_focus', 'window_minimize', 'window_maximize', 'window_restore', 'window_move', 'window_resize',
            'notifications', 'dismiss_notification', 'notification_action', 'open_surface',
            'close_app', 'selection', 'clipboard', 'ai', 'paste', 'copy_text',
            'window', 'desktop', 'write', 'send',
            'ask_meetings', 'search_meetings', 'drive_search', 'drive_upload', 'drive_download', 'drive_share',
            'dictation_history', 'dictation_stats', 'read_web', 'web_search',
        )
        return {n: self._traced(n, getattr(self, n)) for n in names}

    # The argument that carries the text being worked on, which differs every
    # run: kept out of the trace like say()'s, so "translate the selection"
    # asked three times is seen as the same plan and offered as a command.
    # Not write()'s: its text is the script's own words, and three different
    # messages to Soul must not become one saved command with the last one.
    RUNTIME_TEXT = {'ai': 1, 'paste': 0, 'copy_text': 0}

    # say() isn't traced: its text carries counts ("Moved 12 photos") that
    # differ every run and would make the same plan look new each time.
    def _traced(self, name, fn):
        def call(*args, **kwargs):
            if name != 'say':
                literal = lambda v: v if isinstance(v, (str, int, float, bool, type(None))) else '<items>'
                shown = [literal(a) for a in args]
                if name in self.RUNTIME_TEXT and len(shown) > self.RUNTIME_TEXT[name]:
                    shown[self.RUNTIME_TEXT[name]] = '<text>'
                kept = {k: ('<text>' if k == 'text' else literal(v)) for k, v in kwargs.items()}
                self.trace.append((name, tuple(shown), tuple(sorted(kept.items()))))
            return fn(*args, **kwargs)
        return call

    # Your known folders, your home folder and drive roots are where Koli
    # works, never what it changes: renaming or moving Documents breaks
    # Windows' own links to it.
    def _protected(self) -> set:
        if getattr(self, '_protected_paths', None) is None:
            paths = set()
            for name in KNOWN_FOLDERS:
                try:
                    path = self.backend.known_folder(name)
                except Exception:
                    path = None
                if path:
                    paths.add(os.path.normcase(os.path.abspath(path)))
            self._protected_paths = paths
        return self._protected_paths

    def _guard(self, item: 'Item') -> 'Item':
        path = os.path.normcase(os.path.abspath(item.path))
        if path in self._protected() or os.path.dirname(path) == path:
            raise ActionError(f"Koli works inside your folders, not on {item.name or item.path} itself")
        return item

    # ── Where ──

    def folder(self, name: str) -> Item:
        name = str(name or '').strip()
        key = name.lower()
        if key in KNOWN_FOLDERS:
            path = self.backend.known_folder(key)
            if not path:
                raise ActionError(f"Can't find your {name} folder")
            return self._dir_item(path)
        if len(name) == 2 and name[1] == ':' and name[0].isalpha():
            return self._dir_item(name.upper() + os.sep)
        raise ActionError(f"Unknown folder “{name}”: use downloads, desktop, documents, pictures, music, videos, home or a drive like D:")

    def _dir(self, where) -> str:
        if isinstance(where, Item):
            if not where.is_dir:
                raise ActionError(f"“{where.name}” is a file, not a folder")
            return where.path
        text = str(where or '').strip()
        if text.lower() in KNOWN_FOLDERS or (len(text) == 2 and text[1] == ':'):
            return self.folder(text).path
        path = os.path.abspath(os.path.expanduser(text))
        alias = self.aliases.get(os.path.basename(path).lower())
        if alias:
            path = os.path.join(os.path.dirname(path), alias)
        if not (os.path.isdir(path) or os.path.normcase(path) in self._planned_dirs):
            self._note_missing(os.path.dirname(path), os.path.basename(path))
            raise ActionError(f"There's no folder {text}")
        return path

    def _dir_item(self, path: str) -> Item:
        try:
            return Item(path, True, os.stat(path))
        except OSError:
            if os.path.normcase(path) in self._planned_dirs:
                return Item(path, True)
            raise ActionError(f"There's no folder {path}")

    # ── Finding ──

    def _walk(self, root: str, subfolders: bool, want_dirs: bool, accept) -> List[Item]:
        out, started = [], time.monotonic()
        stack = [(root, 0)]
        while stack:
            folder, depth = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for entry in entries:
                if time.monotonic() - started > FIND_SECONDS or len(out) >= MAX_RESULTS:
                    return out
                if entry.name.startswith(('.', '$')) or entry.name.lower() in ('desktop.ini', 'thumbs.db'):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir and subfolders and depth + 1 < MAX_DEPTH:
                    stack.append((entry.path, depth + 1))
                if is_dir == want_dirs:
                    item = Item(entry.path, is_dir, stat)
                    if accept(item):
                        out.append(item)
        return out

    def find_files(self, where, kind=None, name_contains=None, ext=None, newer_than_days=None,
                   older_than_days=None, subfolders=False) -> List[Item]:
        root = self._dir(where)
        kinds = KINDS.get(str(kind).lower()) if kind else None
        if kind and kinds is None:
            raise ActionError(f"Unknown kind “{kind}”: image, video, audio, document or archive")
        exts = {('.' + str(e).lower().lstrip('.')) for e in _items(ext)} if ext else None
        needle = str(name_contains).lower() if name_contains else None

        def accept(item: Item) -> bool:
            return ((kinds is None or item.ext in kinds) and (exts is None or item.ext in exts)
                    and (needle is None or needle in item.name.lower())
                    and (newer_than_days is None or item.age_days <= float(newer_than_days))
                    and (older_than_days is None or item.age_days >= float(older_than_days)))
        return self._walk(root, bool(subfolders), False, accept)

    def find_folders(self, where, name_contains=None, subfolders=False) -> List[Item]:
        root = self._dir(where)
        needle = str(name_contains).lower() if name_contains else None
        needle = self.aliases.get(needle, needle) if needle else None
        found = self._walk(root, bool(subfolders), True, lambda i: needle is None or needle in i.name.lower())
        if needle and not found:
            self._note_missing(root, str(name_contains))
        return found

    # ── Names that weren't found ──
    # "Move the pictures to API" when the folder is "avi" (Whisper wrote
    # "API"): the closest real folder is noted, and the runner asks "Did you
    # mean avi?". A yes comes back as an alias, and the rehearsal runs again.

    def _note_missing(self, parent: str, name: str) -> None:
        if any(m['name'].lower() == name.lower() for m in self.missing):
            return
        try:
            names = [e.name for e in os.scandir(parent) if e.is_dir() and not e.name.startswith(('.', '$'))]
        except OSError:
            return
        match = difflib.get_close_matches(name.lower(), [n.lower() for n in names], n=1, cutoff=MISSING_LIKE)
        if match:
            closest = next(n for n in names if n.lower() == match[0])
            self.missing.append({'name': name, 'where': parent, 'closest': closest})

    @staticmethod
    def _pick(items, count, key, reverse) -> object:
        ranked = sorted(_items(items), key=key, reverse=reverse)
        count = max(1, int(count))
        return ranked[0] if count == 1 and ranked else ranked[:count] if count > 1 else None

    def newest(self, items, count=1):
        return self._pick(items, count, lambda i: -i.age_days, True)

    def oldest(self, items, count=1):
        return self._pick(items, count, lambda i: -i.age_days, False)

    def largest(self, items, count=1):
        return self._pick(items, count, lambda i: i.size, True)

    # ── Opening ──

    def open(self, target) -> None:
        targets = _items(target)
        if not targets:
            return
        if len(targets) > MAX_OPEN:
            raise ActionError(f"That would open {len(targets)} things at once; Koli opens up to {MAX_OPEN}")
        for t in targets:
            if isinstance(t, str) and t.lower().startswith(('https://', 'http://')):
                self.ops.append({'op': 'open', 'url': t})
                continue
            path = t.path if isinstance(t, Item) else os.path.abspath(os.path.expanduser(str(t)))
            if not os.path.exists(path):
                raise ActionError(f"There's nothing at {path}")
            if not can_open(path):
                raise ActionError(OPEN_REFUSED.format(name=Path(path).name)
                                  + ". To start an app, say “open” and its name.")
            self.ops.append({'op': 'open', 'target': path})

    def open_app(self, name) -> None:
        if self._apps is None:
            self._apps = self.backend.apps() or {}
        wanted = str(name or '').strip().lower()
        shortcut = self._apps.get(wanted)
        if shortcut is None:
            # "chrome" is "Google Chrome": the name's own words, then its start,
            # then a near spelling ("calculater").
            words = [n for n in self._apps if wanted in n.split()] if wanted else []
            starts = [n for n in self._apps if n.startswith(wanted)] if len(wanted) >= 4 else []
            close = difflib.get_close_matches(wanted, list(self._apps), n=1, cutoff=0.8)
            match = (sorted(words, key=len) or sorted(starts, key=len) or close or [None])[0]
            if match is None:
                # Not a Start-menu shortcut (Notepad is a Store app), but open
                # already: nothing to start.
                running = self._running_as(name)
                if running:
                    self.notes.append(f"{running} is already open")
                    return
                # A few built-in apps that have no shortcut (Notepad, Paint)
                # start by name; nothing else (desktop.launchable, the same
                # check as the loop's "open_app" step).
                from .desktop import launchable
                if launchable(str(name or '')) and not self.backend.desktop_missing():
                    self.ops.append({'op': 'open_app', 'name': str(name).strip(), 'launch': str(name).strip()})
                    return
                raise ActionError(f"No app called “{name}” in the Start menu")
            wanted, shortcut = match, self._apps[match]
        self.ops.append({'op': 'open_app', 'name': Path(shortcut).stem, 'shortcut': shortcut})

    def run_command(self, phrase) -> None:
        phrase = str(phrase or '').strip()
        if not self.command_exists(phrase):
            raise ActionError(f"You have no voice command “{phrase}”")
        self.ops.append({'op': 'run_command', 'phrase': phrase})

    # What the last action made, moved or renamed, still where it put them:
    # "make a folder", then "call it Invoices" is rename(last()[0], ...).
    def last(self) -> List[Item]:
        out = []
        for path in self.previous[:MAX_RESULTS]:
            try:
                out.append(Item(path, os.path.isdir(path), os.stat(path)))
            except OSError:
                continue
        return out

    # A system command the AI wrote from what it knows (PowerShell on
    # Windows, the shell or AppleScript on a Mac), with the one that reverses
    # it when there is one. Written down here like everything else; it runs
    # only after the danger list, the reviewer and the policy (and your
    # password when they ask for it). Its output is shown in the bubble.
    # `before` reads the value the command changes (the brightness now); what
    # it prints replaces {before} in `undo`, so Undo can put it back.
    def system(self, command, undo='', before='') -> None:
        from .system import MAX_COMMAND_CHARS
        command, undo, before = (str(v or '').strip() for v in (command, undo, before))
        if not command:
            raise ActionError('An empty system command')
        if max(len(command), len(undo), len(before)) > MAX_COMMAND_CHARS:
            raise ActionError('That system command is too long')
        if '{before}' in undo and not before:
            undo = ''            # nothing would fill it in
        if sum(1 for op in self.ops if op['op'] == 'system') >= MAX_SYSTEM:
            raise ActionError(f'At most {MAX_SYSTEM} system commands in one request')
        self.ops.append({'op': 'system', 'command': command, 'undo': undo, 'before': before})

    def say(self, text) -> None:
        text = str(text or '').strip()
        if text:
            self.said.append(text[:MAX_SAID])

    # ── Text ──
    # Reading the selection or the clipboard and asking the AI run in
    # rehearsal (they only read; the selection is copied with Ctrl+C and your
    # clipboard given back). Pasting and putting text on the clipboard are
    # written down and done in replay, like file changes.

    # The window you are in, refused when it is Koli's own (the chat, the
    # app window): there is nothing of yours to copy from or paste into.
    def _your_window(self, doing: str) -> dict:
        info = self.backend.foreground()
        if info.get('pid') == os.getpid():
            raise ActionError(f"Koli's own window has the focus: click into the app first, then ask again to {doing}")
        return info

    def selection(self) -> str:
        info = self._your_window('use the selected text')
        if is_console(info.get('exe')):
            raise ActionError("Koli doesn't press Ctrl+C in a terminal (it stops what runs there): "
                              "copy the text yourself and ask about the clipboard")
        text = self.backend.read_selection()
        if not text.strip():
            raise ActionError("Nothing is selected in the app you're in")
        self._text_window = info.get('hwnd') or info.get('pid')
        return text[:MAX_TEXT]

    def clipboard(self) -> str:
        text = self.backend.clipboard_text()
        if not text.strip():
            raise ActionError("There's no text on the clipboard")
        return text[:MAX_TEXT]

    # The AI does `instruction` with `text` ("Translate to English") and
    # returns the new text. Its waiting isn't the script's time.
    def ai(self, instruction, text) -> str:
        instruction, text = str(instruction or '').strip(), str(text or '')
        if not instruction:
            raise ActionError('ai() needs an instruction')
        if not text.strip():
            raise ActionError('ai() got no text to work on')
        self._ai_calls += 1
        if self._ai_calls > MAX_AI_CALLS:
            raise ActionError(f"At most {MAX_AI_CALLS} AI calls in one request")
        started = time.monotonic()
        try:
            ok, answer = self.backend.ai_text(instruction[:500], text[:MAX_TEXT])
        finally:
            self.waited += time.monotonic() - started
        if not ok:
            raise ActionError(f"The AI model didn't answer: {answer}")
        return answer

    # Writes `text` at the cursor in the app you're in, over what is selected.
    def paste(self, text) -> None:
        text = str(text or '')
        if not text.strip():
            raise ActionError('Nothing to paste')
        info = self._your_window('paste there')
        window = self._text_window or info.get('hwnd') or info.get('pid')
        self.ops.append({'op': 'paste', 'text': text[:MAX_TEXT], 'app': info.get('exe') or '', 'window': window})

    def copy_text(self, text) -> None:
        text = str(text or '')
        if not text.strip():
            raise ActionError('Nothing to copy')
        self.ops.append({'op': 'copy_text', 'text': text[:MAX_TEXT]})

    # ── A window by name, a desktop, your words, Enter ──
    # "Go to Soul and tell it continue with the plan": window() finds the
    # window in the live picture (never a guess between two alike), write()
    # pastes there, send() presses Enter there. In replay each checks again
    # that the window is in front before any key goes out.

    def window(self, name) -> None:
        name = str(name or '').strip()
        found, reason = self.backend.world.pick(name)
        if found is None:
            raise ActionError(reason[:1].upper() + reason[1:])
        self._target = {'name': name, 'hwnd': found['hwnd'], 'title': found['title'], 'exe': found['exe'],
                        'score': found['score'], 'window_class': found.get('class') or ''}
        self.ops.append({'op': 'window', **self._target})

    # `which`: a desktop's number (1 is the first), 'next' or 'previous';
    # never past the first or the last one.
    def desktop(self, which) -> None:
        picture = self.backend.world.snapshot()
        current = self._desktop or picture['desktop']
        count = picture['desktops']
        if isinstance(which, bool):
            raise ActionError('desktop() takes a number, "next" or "previous"')
        if isinstance(which, int) or str(which).strip().isdecimal():
            number = int(str(which).strip())
        elif str(which).strip().lower() in ('next', 'previous'):
            number = current + (1 if str(which).strip().lower() == 'next' else -1)
        else:
            raise ActionError('desktop() takes a number, "next" or "previous"')
        if not 1 <= number <= count:
            raise ActionError(f"There's no desktop {number}: you have {count}")
        self._desktop = number
        self.ops.append({'op': 'desktop', 'number': number})

    # The window write() and send() work in: window()'s, else the one you
    # are in, as (handle, exe).
    def _write_target(self, doing: str) -> tuple:
        if self._target:
            return self._target['hwnd'], self._target['exe']
        info = self._your_window(doing)
        return info.get('hwnd') or info.get('pid'), info.get('exe') or ''

    # Writes `text` in the target window as paste() does, noting whether it
    # is words you said yourself. Only into a window you named: the owner
    # approved your own words into a NAMED window running freely.
    def write(self, text) -> None:
        text = str(text or '')
        if not text.strip():
            raise ActionError('Nothing to write')
        from .policy import own_words
        window, exe = self._write_target('write there')
        own = bool(self._target) and own_words(text, self.sentence, self._target['name'])
        op = {'op': 'paste', 'text': text[:MAX_TEXT], 'app': exe, 'window': window, 'own_words': own,
              'named_window': bool(self._target)}
        self.ops.append(self._with_class(op))

    # The target window's class (a console's is known even under another exe).
    def _with_class(self, op: dict) -> dict:
        if self._target and self._target.get('window_class'):
            op['window_class'] = self._target['window_class']
        return op

    # Presses Enter in the target window. Free only when what it sends is
    # your words alone: the one text written there since the last Enter, by
    # write(), into a window found by its name (not by part of its title).
    def send(self) -> None:
        from .policy import WEAK_WINDOW
        from .world import SCORE_MAIN_OR_APP
        window, exe = self._write_target('press Enter there')
        since = []
        for op in reversed(self.ops):
            if op['op'] == 'send':
                break
            # Anything that may have put text in a box: a paste, any step in
            # an app, one of your voice commands.
            if op['op'] in ('paste', 'ui', 'run_command'):
                since.append(op)
        last = self.ops[-1] if self.ops else {}
        # One free Enter per request: a second one asks.
        own = (len(since) == 1 and since[0] is last and last.get('window') == window
               and bool(last.get('own_words'))
               and not any(op['op'] == 'send' and op.get('own_words') for op in self.ops))
        op = {'op': 'send', 'window': window, 'app': exe, 'own_words': own}
        if last.get('op') == 'paste' and last.get('window') == window:
            op['text'] = last['text']     # what this Enter sends, shown on the bubble whole
        if own and self._target and self._target['score'] < SCORE_MAIN_OR_APP:
            op.update(own_words=False, ask_reason=WEAK_WINDOW)
        self.ops.append(self._with_class(op))

    # ── Other apps (agent/desktop.py) ──
    # Looking runs for real and only reads: which apps are open, which
    # controls they have. Clicking, writing, switching, choosing and closing
    # are written down like file changes and done only in replay, where each
    # control is found again. An app or control that an earlier step makes
    # appear ("open Notepad, then write in it"; a menu item after "File") is
    # accepted unseen, and looked for when the steps really run.

    def _desktop_call(self, args: List[str]) -> dict:
        missing = self.backend.desktop_missing()
        if missing:
            raise ActionError(DESKTOP_MISSING.get(missing, missing))
        self._ui_reads += 1
        if self._ui_reads > MAX_UI_READS:
            raise ActionError(f"Koli looks into other apps at most {MAX_UI_READS} times in one request")
        started = time.monotonic()
        try:
            return self.backend.desktop(args)
        finally:
            self.waited += time.monotonic() - started

    def _apps_running(self) -> List[str]:
        if self._running is None:
            from .desktop import DesktopError, running_apps
            try:
                self._running = running_apps(self._desktop_call)
            except DesktopError as e:
                raise ActionError(str(e))
        return self._running

    # (the app's name as agent-desktop knows it, whether it opens only later):
    # "whatsapp" is "WhatsApp.Root". An app that isn't open is accepted only
    # after an open_app() in the same plan.
    def _app(self, name) -> tuple:
        from .desktop import match_app
        spoken = str(name or '').strip()
        if not spoken:
            raise ActionError('Which app?')
        app = match_app(spoken, self._apps_running())
        if app:
            return app, False
        if any(op['op'] == 'open_app' for op in self.ops):
            return spoken, True
        raise ActionError(f"{spoken} isn't open")

    # The running app a name means, or None (also when other apps can't be used).
    def _running_as(self, name: str) -> Optional[str]:
        from .desktop import match_app
        if self.backend.desktop_missing():
            return None
        try:
            return match_app(name, self._apps_running())
        except ActionError:
            return None

    # After the script: open_app() for an app that is already open and that
    # later steps use is dropped. Starting Notepad again would open a second
    # window, and the steps would have two to choose from.
    def finish(self) -> None:
        if self._running is None:
            return
        used = {op['app'] for op in self.ops if op['op'] == 'ui'}
        self.ops = [op for op in self.ops
                    if not (op['op'] == 'open_app' and self._running_as(op['name']) in used)]

    # Whether an earlier step may make a control appear that isn't there now:
    # an app started, a step in this app, a window brought up, something
    # opened, another desktop. Such a control is accepted unseen and judged by
    # its real name when the steps run (desktop.perform).
    def _changed_app_before(self, app: str) -> bool:
        return any(op['op'] in ('open_app', 'window', 'open', 'desktop') or (op['op'] == 'ui' and op['app'] == app)
                   for op in self.ops)

    def apps_open(self) -> List[str]:
        return list(self._apps_running())

    # Whether an app is open, by name as you say it ("notepad" is "Notepad").
    def app_is_open(self, name) -> bool:
        from .desktop import match_app
        return match_app(str(name or ''), self._apps_running()) is not None

    # One control by its name (and role): "Play" in Spotify, "File" in
    # Notepad. The exact name first, then a name containing it. Two with the
    # same name but different roles (Notepad's "File" menu item and the
    # button inside it): the first. Two of the same role: the script must say
    # which, since pressing the wrong "Delete" isn't something to guess.
    def ui(self, app, name, role=None) -> Element:
        from .desktop import DesktopError, find_control
        app, pending = self._app(app)
        name = str(name or '').strip()
        role = str(role or '').strip().lower() or None
        if not name:
            raise ActionError('Which button or field?')
        if pending:
            return Element(app, name, role, found=False)
        try:
            found = find_control(self._desktop_call, app, name, role)
        except DesktopError as e:
            raise ActionError(str(e))
        if len(found) > 1 and len({m.get('role') for m in found}) == len(found):
            found = found[:1]
        if len(found) == 1:
            match = found[0]
            return Element(app, match.get('name') or name, match.get('role') or role, match.get('value'),
                           match['ref_id'], window=match.get('window'), states=match.get('states'))
        if found:
            raise ActionError(f"{len(found)} controls in {app} are called “{name}”")
        if self._changed_app_before(app):
            # In the window the step before it worked in (the menu's).
            window = next((op.get('window') for op in reversed(self.ops)
                           if op['op'] == 'ui' and op['app'] == app and op.get('window')), None)
            return Element(app, name, role, found=False, window=window)
        raise ActionError(f"There's no “{name}” in {app}")

    # Controls whose name or value contains `text` (all of them without it),
    # to read (.value: what a field shows) or to pick from. At most 50.
    def ui_find(self, app, text=None, role=None) -> List[Element]:
        from .desktop import DesktopError, find
        app, pending = self._app(app)
        if pending:
            return []
        try:
            found = find(self._desktop_call, app, text=str(text) if text else None,
                         role=str(role).lower() if role else None)
        except DesktopError as e:
            raise ActionError(str(e))
        return [Element(app, m.get('name') or '', m.get('role') or '', m.get('value'), m['ref_id'],
                        window=m.get('window'), states=m.get('states')) for m in found]

    def _step(self, action: str, element, **extra) -> None:
        if not isinstance(element, Element):
            raise ActionError(f"ui_{action}() takes a control from ui() or ui_find()")
        if sum(1 for op in self.ops if op['op'] == 'ui') >= MAX_UI_STEPS:
            raise ActionError(f"At most {MAX_UI_STEPS} steps in other apps in one request")
        op = {'op': 'ui', 'action': action, 'app': element.app, 'name': element.name, 'role': element.role,
              'ref': element.ref, 'seen': element.found}
        if element.window:
            op['window'] = element.window
        if element.app not in (self._running or []):
            op['pending_app'] = True
        op.update(extra)
        self.ops.append(op)

    def ui_click(self, element) -> None:
        self._step('click', element)

    # Replaces what the field holds. Its old text is kept for Undo when it
    # isn't long. An empty field reports no value at all (Notepad), so none
    # counts as empty: Undo then only takes away what Koli wrote.
    def ui_set_text(self, element, text) -> None:
        text = str(text if text is not None else '')
        if len(text) > 5000:
            raise ActionError('That text is too long to write in one go')
        extra = {'text': text}
        if isinstance(element, Element) and element.found:
            old = element.value or ''
            extra['old_value'] = old if len(old) <= MAX_UNDO_TEXT else None
            extra['old_length'] = len(old)
        self._step('set_text', element, **extra)

    def ui_toggle(self, element) -> None:
        self._step('toggle', element)

    # Turns a checkbox or switch on (or off with on=False), whatever it is
    # now: "turn on word wrap" must not turn it off when it already was. One
    # already so is noted, not pressed. Undo puts back the state it had, when
    # the control said what that was.
    def ui_check(self, element, on=True) -> None:
        on = bool(on)
        if isinstance(element, Element) and element.found and element.checked is on:
            self.notes.append(f"“{element.name}” is already {'on' if on else 'off'} in {element.app}")
            return
        was = element.checked if isinstance(element, Element) and element.found else None
        self._step('check' if on else 'uncheck', element, **({'was_checked': was} if was is not None else {}))

    def ui_select(self, element, option) -> None:
        option = str(option or '').strip()
        if not option:
            raise ActionError('Which option?')
        self._step('select', element, option=option)

    # Asks the app to close, as its own close button would (it may ask about
    # unsaved work). Always waits for your password.
    def close_app(self, app) -> None:
        app, pending = self._app(app)
        self.ops.append({'op': 'ui', 'action': 'close_app', 'app': app, 'name': app, 'role': '', 'ref': '',
                         'seen': not pending, **({'pending_app': True} if pending else {})})

    # Additional headless & physical UI control steps.
    def ui_right_click(self, element) -> None:
        self._step('right_click', element)

    def ui_clear(self, element) -> None:
        self._step('clear', element)

    def ui_focus(self, element) -> None:
        self._step('focus', element)

    def ui_expand(self, element) -> None:
        self._step('expand', element)

    def ui_collapse(self, element) -> None:
        self._step('collapse', element)

    def ui_scroll(self, element, direction='down', amount=3) -> None:
        self._step('scroll', element, direction=str(direction or 'down').lower(), amount=int(amount or 3))

    def ui_scroll_to(self, element) -> None:
        self._step('scroll_to', element)

    def ui_double_click(self, element) -> None:
        self._step('double_click', element)

    def ui_hover(self, element) -> None:
        self._step('hover', element)

    # Selects a whole line or paragraph, as three clicks do.
    def ui_triple_click(self, element) -> None:
        self._step('triple_click', element)

    # Adds text where the cursor is in a field, keeping what is there
    # (ui_set_text replaces it all).
    def ui_type(self, element, text) -> None:
        text = str(text if text is not None else '')
        if not text:
            raise ActionError('What should be typed?')
        if len(text) > 5000:
            raise ActionError('That text is too long to type in one go')
        self._step('type', element, text=text)

    # Drags one control onto another (a card to a column, a file to a folder).
    def ui_drag(self, element, onto) -> None:
        if not isinstance(onto, Element):
            raise ActionError('ui_drag() drops onto a control from ui() or ui_find()')
        self._step('drag', element, target_ref=onto.ref, to_name=onto.name)

    # Waits up to `seconds` (10 at most), or until `text` shows in the app
    # (a page that loads, "Saved").
    def ui_wait(self, app, text='', seconds=3) -> None:
        app, pending = self._app(app)
        seconds = min(10.0, max(0.1, float(seconds or 3)))
        self.ops.append({'op': 'ui', 'action': 'wait', 'app': app, 'name': app, 'role': '', 'ref': '',
                         'text': str(text or '').strip(), 'seconds': seconds, 'seen': not pending,
                         **({'pending_app': True} if pending else {})})

    # Sends a key combo (e.g. "return", "ctrl+l") to `app` (or current focus) using --headed fallback.
    def ui_press(self, keys, app='') -> None:
        keys = str(keys or '').strip()
        if not keys:
            raise ActionError('Which key or shortcut?')
        if app:
            app, pending = self._app(app)
        else:
            pending = False
        self.ops.append({'op': 'ui', 'action': 'press', 'app': app, 'name': keys, 'role': '', 'ref': '',
                         'keys': keys, 'seen': not pending, **({'pending_app': True} if pending else {})})

    # Window management steps (focus, minimize, maximize, restore, move, resize).
    def _window_op(self, action: str, app, **extra) -> None:
        app, pending = self._app(app)
        self.ops.append({'op': 'ui', 'action': action, 'app': app, 'name': app, 'role': '', 'ref': '',
                         'seen': not pending, **({'pending_app': True} if pending else {}), **extra})

    def window_focus(self, app) -> None:
        self._window_op('window_focus', app)

    def window_minimize(self, app) -> None:
        self._window_op('window_minimize', app)

    def window_maximize(self, app) -> None:
        self._window_op('window_maximize', app)

    def window_restore(self, app) -> None:
        self._window_op('window_restore', app)

    def window_move(self, app, x, y) -> None:
        self._window_op('window_move', app, x=int(x), y=int(y))

    def window_resize(self, app, width, height) -> None:
        self._window_op('window_resize', app, width=int(width), height=int(height))

    # Windows Notification Center & system surfaces (Start menu, taskbar, action center).
    def notifications(self, app='') -> str:
        from .desktop import DesktopError, list_notifications
        try:
            items = list_notifications(self._desktop_call, app=str(app or '').strip())
        except DesktopError as e:
            raise ActionError(str(e))
        if not items:
            return 'No notifications.'
        lines = []
        for i, n in enumerate(items[:20]):
            sender = n.get('app') or n.get('title') or 'Notification'
            body = ' '.join(str(n.get('body') or n.get('text') or '').split())[:160]
            lines.append(f"[{i}] {sender}: {body}" if body else f"[{i}] {sender}")
        return '\n'.join(lines)

    def dismiss_notification(self, index=None, app='') -> None:
        missing = self.backend.desktop_missing()
        if missing:
            raise ActionError(DESKTOP_MISSING[missing])
        op = {'op': 'ui', 'action': 'dismiss_notification', 'app': str(app or '').strip(),
              'name': f"notification {index}" if index is not None else 'all notifications',
              'role': '', 'ref': '', 'seen': True}
        if index is not None:
            op['index'] = int(index)
        self.ops.append(op)

    def notification_action(self, index, action) -> None:
        missing = self.backend.desktop_missing()
        if missing:
            raise ActionError(DESKTOP_MISSING[missing])
        action = str(action or '').strip()
        if not action:
            raise ActionError('Which notification action?')
        self.ops.append({'op': 'ui', 'action': 'notification_action', 'app': '',
                         'name': f"notification {int(index)}", 'option': action,
                         'index': int(index), 'role': '', 'ref': '', 'seen': True})

    def open_surface(self, name) -> None:
        missing = self.backend.desktop_missing()
        if missing:
            raise ActionError(DESKTOP_MISSING[missing])
        name = str(name or '').strip() or 'start-menu'
        self.ops.append({'op': 'ui', 'action': 'open_surface', 'app': 'Windows', 'name': name,
                         'role': '', 'ref': '', 'seen': True})

    # ── Koli internal tools: meetings, Drive, history, stats, web ──

    def _call_tool(self, fn, *args, **kwargs):
        started = time.monotonic()
        try:
            return fn(*args, **kwargs)
        except ActionError:
            raise
        except Exception as e:
            raise ActionError(str(e) or e.__class__.__name__)
        finally:
            self.waited += time.monotonic() - started

    def ask_meetings(self, question) -> str:
        return self._call_tool(self.backend.ask_meetings, str(question or ''))

    def search_meetings(self, query, limit=5) -> str:
        return self._call_tool(self.backend.search_meetings, str(query or ''), int(limit or 5))

    def drive_search(self, query='', folder='', limit=20) -> List[DriveItem]:
        rows = self._call_tool(self.backend.drive_search, str(query or ''), str(folder or ''), int(limit or 20))
        return [DriveItem(r) for r in rows]

    def drive_upload(self, item, folder='') -> None:
        source = self._source(item)
        if source.is_dir:
            raise ActionError(f"“{source.name}” is a folder; upload a file instead")
        self.ops.append({'op': 'drive', 'action': 'upload', 'source': source.path,
                         'name': source.name, 'folder': str(folder or '').strip()})

    def drive_download(self, file_id, to='downloads') -> None:
        fid = file_id.id if isinstance(file_id, DriveItem) else str(file_id or '').strip()
        name = file_id.name if isinstance(file_id, DriveItem) else fid
        if not fid:
            raise ActionError('Which Drive file should I download?')
        target_dir = self._dir(to)
        self.ops.append({'op': 'drive', 'action': 'download', 'file_id': fid,
                         'name': name, 'target_dir': target_dir})

    def drive_share(self, file_id) -> None:
        fid = file_id.id if isinstance(file_id, DriveItem) else str(file_id or '').strip()
        name = file_id.name if isinstance(file_id, DriveItem) else fid
        if not fid:
            raise ActionError('Which Drive file should I share?')
        self.ops.append({'op': 'drive', 'action': 'share', 'file_id': fid, 'name': name})

    def dictation_history(self, text='', period='all', limit=10) -> str:
        return self._call_tool(self.backend.dictation_history, str(text or ''), str(period or 'all'), int(limit or 10))

    def dictation_stats(self, days=14) -> str:
        return self._call_tool(self.backend.dictation_stats, int(days or 14))

    def read_web(self, url) -> str:
        return self._call_tool(self.backend.read_web, str(url or ''))

    def web_search(self, query) -> str:
        return self._call_tool(self.backend.web_search, str(query or ''))

    # ── Changes (written down, not done) ──

    def _free_name(self, folder: str, name: str) -> str:
        taken = self._taken.setdefault(os.path.normcase(folder), set())
        stem, suffix = os.path.splitext(name)
        candidate, n = name, 2
        while os.path.exists(os.path.join(folder, candidate)) or candidate.lower() in taken:
            candidate = f"{stem} ({n}){suffix}"
            n += 1
        taken.add(candidate.lower())
        return candidate

    @staticmethod
    def _weight(item: Item) -> int:
        if not item.is_dir:
            return 1
        count = 0
        for _root, _dirs, files in os.walk(item.path):
            count += len(files)
            if count >= MAX_WEIGHT_COUNT:
                break
        return max(1, count)

    def _source(self, item) -> Item:
        if isinstance(item, Item):
            return item
        path = os.path.abspath(os.path.expanduser(str(item)))
        try:
            return Item(path, os.path.isdir(path), os.stat(path))
        except OSError:
            raise ActionError(f"There's nothing at {path}")

    def _transfer(self, kind: str, items, to) -> None:
        target_dir = self._dir(to)
        for item in [self._source(i) for i in _items(items)]:
            if kind == 'move':
                self._guard(item)
            if os.path.normcase(item.folder) == os.path.normcase(target_dir) and kind == 'move':
                continue      # already there
            if item.is_dir and os.path.normcase(target_dir).startswith(os.path.normcase(item.path) + os.sep):
                raise ActionError(f"Can't {kind} {item.name} into itself")
            name = self._free_name(target_dir, item.name)
            self.ops.append({'op': kind, 'source': item.path, 'target_dir': target_dir, 'name': name,
                             'is_dir': item.is_dir, 'weight': self._weight(item)})

    def copy(self, items, to) -> None:
        self._transfer('copy', items, to)

    def move(self, items, to) -> None:
        self._transfer('move', items, to)

    def rename(self, item, new_name) -> None:
        source = self._guard(self._source(item))
        new_name = str(new_name or '').strip()
        if not new_name or any(c in new_name for c in '\\/:*?"<>|') or new_name in ('.', '..'):
            raise ActionError(f"“{new_name}” isn't a valid name")
        if not source.is_dir and not Path(new_name).suffix and source.ext:
            new_name += source.ext     # keep the extension unless a new one was given
        if os.path.exists(os.path.join(source.folder, new_name)):
            raise ActionError(f"There's already a {new_name} in {source.folder}")
        self.ops.append({'op': 'rename', 'source': source.path, 'path': os.path.join(source.folder, new_name),
                         'name': new_name, 'is_dir': source.is_dir, 'weight': self._weight(source)})

    # A folder that's already there is used as it is, and noted, so the bubble
    # says so instead of "Created". `new=True` ("make a new folder") always
    # makes one, at a free name like Explorer's "New folder (2)".
    def make_folder(self, where, name, new=False) -> Item:
        parent = self._dir(where)
        name = str(name or '').strip()
        if not name or any(c in name for c in '\\/:*?"<>|'):
            raise ActionError(f"“{name}” isn't a valid folder name")
        if new:
            name = self._free_name(parent, name)
        path = os.path.join(parent, name)
        if os.path.isdir(path) or os.path.normcase(path) in self._planned_dirs:
            if os.path.isdir(path):
                self.notes.append(f"“{os.path.basename(path)}” is already in {_short(parent)}")
        else:
            self._planned_dirs.add(os.path.normcase(path))
            self.ops.append({'op': 'make_folder', 'path': path, 'weight': 1})
        return Item(path, True, os.stat(path) if os.path.isdir(path) else None)

    # Only where a Recycle Bin exists: on a USB stick or a network share
    # Windows would delete for good.
    def delete(self, items) -> None:
        for item in [self._guard(self._source(i)) for i in _items(items)]:
            if not self.backend.can_recycle(item.path):
                raise ActionError(f"{item.name} is on a drive without a Recycle Bin, so Koli doesn't delete it")
            self.ops.append({'op': 'delete', 'source': item.path, 'is_dir': item.is_dir, 'weight': self._weight(item)})


# ── Describing a list ────────────────────────────────────────────────────────

# "Move 37 files from Downloads to Pictures" style lines, one per kind of
# change and place, for the bubble, the reviewer and the history. `past`
# words them as done ("Moved 37 files…") for the bubble after the run.
def describe(ops: List[dict], limit: int = 4, past: bool = False) -> List[str]:
    groups = {}
    for op in ops:
        kind = op['op']
        if kind in ('copy', 'move'):
            key = (kind, os.path.dirname(op['source']), op['target_dir'])
        elif kind in ('rename', 'delete'):
            key = (kind, os.path.dirname(op['source']), '')
        elif kind == 'make_folder':
            key = (kind, op['path'], '')
        elif kind == 'open':
            key = (kind, op.get('target') or op.get('url'), '')
        elif kind == 'system':
            key = (kind, op['command'], '')
        elif kind in ('ui', 'paste', 'copy_text', 'drive', 'window', 'desktop', 'send'):
            key = (kind, str(len(groups)), '')      # every step its own line, in order
        else:
            key = (kind, op.get('name') or op.get('phrase') or '', '')
        groups.setdefault(key, []).append(op)
    lines = []
    kept = set()        # lines never folded into "and N more": the text you approve and its Enter
    for (kind, a, b), group in groups.items():
        if kind == 'send' or (kind == 'paste' and 'own_words' in group[0]):
            kept.add(len(lines))
        n = sum(op.get('weight', 1) for op in group)
        things = f"{n} item{'s' if n != 1 else ''}" if kind in ('copy', 'move', 'delete') else ''
        if kind in ('copy', 'move'):
            lines.append(f"{kind.capitalize()} {things} from {_short(a)} to {_short(b)}")
        elif kind == 'delete':
            lines.append(f"Delete {things} from {_short(a)} (to the Recycle Bin)")
        elif kind == 'rename':
            lines.append(f"Rename {len(group)} in {_short(a)}: " + ', '.join(f"{os.path.basename(o['source'])} → {o['name']}" for o in group[:3]))
        elif kind == 'make_folder':
            lines.append(f"New folder {_short(a)}")
        elif kind == 'system':
            # The reviewer's plain words for each command: "Turn Wi-Fi off"
            # before it runs, "Turned Wi-Fi off" after.
            lines.extend((op.get('done') if past else None) or op.get('explain') or f"Run: {op['command'][:80]}"
                         for op in group)
        elif kind == 'ui':
            lines.extend((op.get('done') if past else None) or op.get('explain') or ui_line(op) for op in group)
        elif kind == 'open':
            lines.append(f"Open {a if str(a).startswith('http') else os.path.basename(str(a)) or a}")
        elif kind == 'open_app':
            lines.append(f"Open {a}")
        elif kind == 'run_command':
            lines.append(f"Run your command “{a}”")
        elif kind == 'paste' and 'own_words' in group[0]:
            op = group[0]       # by write(): the words are shown, as you'd say them
            lines.append(f"Write “{_whole(op['text'])}” in {_app_name(op.get('app'))}")
        elif kind == 'paste':
            op = group[0]
            lines.append(f"Paste {_chars(op['text'])} in {op.get('app') or 'the app you are in'}")
        elif kind == 'window':
            lines.append(f"Bring up “{group[0]['title']}”")
        elif kind == 'desktop':
            lines.append(f"Go to desktop {group[0]['number']}")
        elif kind == 'send':
            op = group[0]
            sends = f" to send “{_whole(op['text'])}”" if op.get('text') else ''
            lines.append(f"Press Enter in {_app_name(op.get('app'))}{sends}")
        elif kind == 'copy_text':
            lines.append(f"Copy {_chars(group[0]['text'])} to the clipboard")
        elif kind == 'drive':
            op = group[0]
            act = op.get('action')
            if act == 'upload':
                dest = f" to Drive/{op['folder']}" if op.get('folder') else ' to Google Drive'
                lines.append(f"Upload {op.get('name') or 'file'}{dest}")
            elif act == 'download':
                lines.append(f"Download {op.get('name') or 'file'} from Drive to {_short(op['target_dir'])}")
            elif act == 'share':
                lines.append(f"Create share link for {op.get('name') or 'Drive file'}")
    if past:
        lines = [_past(line) for line in lines]
    if len(lines) > limit:
        # The first `limit` lines, and every write and Enter after them.
        shown = [line for i, line in enumerate(lines) if i < limit or i in kept]
        folded = len(lines) - len(shown)
        lines = shown + ([f"and {folded} more"] if folded else [])
    return lines


PAST = {'Move ': 'Moved ', 'Copy ': 'Copied ', 'Rename ': 'Renamed ', 'Delete ': 'Deleted ',
        'New folder ': 'Created folder ', 'Open ': 'Opened ', 'Run ': 'Ran ', 'Click ': 'Clicked ',
        'Write ': 'Wrote ', 'Switch ': 'Switched ', 'Choose ': 'Chose ', 'Close ': 'Closed ', 'Turn ': 'Turned ',
        'Clear ': 'Cleared ', 'Paste ': 'Pasted ', 'Upload ': 'Uploaded ', 'Download ': 'Downloaded ',
        'Create ': 'Created ', 'Focus ': 'Focused ', 'Minimize ': 'Minimized ', 'Maximize ': 'Maximized ',
        'Restore ': 'Restored ', 'Resize ': 'Resized ', 'Press ': 'Pressed ', 'Scroll ': 'Scrolled ',
        'Expand ': 'Expanded ', 'Collapse ': 'Collapsed ', 'Dismiss ': 'Dismissed ', 'Hover ': 'Hovered ',
        'Right-click ': 'Right-clicked ', 'Double-click ': 'Double-clicked ', 'Triple-click ': 'Triple-clicked ',
        'Type ': 'Typed ', 'Drag ': 'Dragged ', 'Draw ': 'Drew ', 'Wait ': 'Waited ', 'Read ': 'Read ',
        'Bring up ': 'Brought up ', 'Go to ': 'Went to '}


# Text you approve is shown whole up to SHOWN_TEXT characters, and what is
# left out is counted: never a silent cut.
SHOWN_TEXT = 500


def _whole(text: str) -> str:
    text = text or ''
    if len(text) <= SHOWN_TEXT:
        return text
    return f"{text[:SHOWN_TEXT]}… (+{len(text) - SHOWN_TEXT} more characters)"


# "soul.exe" as the bubble names it: "soul" ("the app you are in" when unknown).
def _app_name(exe: Optional[str]) -> str:
    return Path(exe).stem if exe else 'the app you are in'


# Where a step at a point lands: "“Send” (at 812, 440)", or "a spot (at …)".
def _where(name: str, point=None) -> str:
    named = f"“{name}”" if name and name != 'a spot' else 'a spot'
    try:
        return f"{named} (at {int(point[0])}, {int(point[1])})"
    except (TypeError, ValueError, IndexError):
        return named


# "the text (120 characters)": the bubble names the amount, not the words.
def _chars(text: str) -> str:
    n = len(text or '')
    return f"the text ({n} character{'s' if n != 1 else ''})"


# One step in another app in plain words: "Click “Play” in Spotify".
def ui_line(op: dict) -> str:
    action, app, name = op.get('action'), op.get('app', ''), op.get('name', '')
    if action == 'close_app':
        return f"Close {app}"
    if action == 'window_focus':
        return f"Focus {app}"
    if action == 'window_minimize':
        return f"Minimize {app}"
    if action == 'window_maximize':
        return f"Maximize {app}"
    if action == 'window_restore':
        return f"Restore {app}"
    if action == 'window_move':
        return f"Move {app} to ({op.get('x', 0)}, {op.get('y', 0)})"
    if action == 'window_resize':
        return f"Resize {app} to {op.get('width', 0)}×{op.get('height', 0)}"
    if action == 'open_surface':
        return f"Open {name}"
    if action == 'dismiss_notification':
        return f"Dismiss {name}" + (f" from {app}" if app else '')
    if action == 'notification_action':
        return f"Click “{op.get('option', '')}” on {name}"
    if action == 'press':
        keys = op.get('keys') or name
        return f"Press {keys} in {app}" if app else f"Press {keys}"
    if action == 'right_click':
        return f"Right-click “{name}” in {app}"
    if action == 'double_click':
        return f"Double-click “{name}” in {app}"
    if action == 'triple_click':
        return f"Triple-click “{name}” in {app}"
    if action == 'type':
        text = op.get('text', '')
        return f"Type “{text if len(text) <= 40 else text[:39] + '…'}” in “{name}” in {app}"
    if action == 'drag':
        return f"Drag “{name}” onto “{op.get('to_name', '')}” in {app}"
    if action == 'drag_points':
        return f"Drag from {_where(name, op.get('from'))} to {_where(op.get('to_name', 'a spot'), op.get('to'))} in {app}"
    if action == 'draw':
        strokes = op.get('strokes') or []
        return f"Draw {len(strokes)} stroke{'s' if len(strokes) != 1 else ''} on {_where(name)} in {app}"
    if action == 'mouse_click':
        how = {2: 'Double-click', 3: 'Triple-click'}.get(int(op.get('count') or 1), 'Click')
        if op.get('button') == 'right':
            how = 'Right-click'
        held = '+'.join(op.get('modifiers') or [])
        return f"{how} {_where(name, (op.get('x'), op.get('y')))}{f' with {held} held' if held else ''} in {app}"
    if action == 'mouse_move':
        return f"Move the mouse to {_where(name, (op.get('x'), op.get('y')))} in {app}"
    if action == 'mouse_wheel':
        return f"Scroll {op.get('direction', 'down')} at {_where(name, (op.get('x'), op.get('y')))} in {app}"
    if action == 'wait':
        text = op.get('text')
        return f"Wait for “{text}” in {app}" if text else f"Wait {op.get('seconds', 2):g} s"
    if action == 'clipboard_get':
        return 'Read the clipboard'
    if action == 'notifications':
        return 'Read the notifications'
    if action == 'clipboard_set':
        return f"Copy {_chars(op.get('text', ''))}"
    if action == 'launch':
        return f"Open {name}"
    if action == 'open_url':
        return f"Open the address {op.get('url') or name}"      # the whole address is shown; the danger list reads the host (`name`) only
    if action == 'hover':
        return f"Hover over “{name}” in {app}"
    if action == 'clear':
        return f"Clear “{name}” in {app}"
    if action == 'focus':
        return f"Focus “{name}” in {app}"
    if action == 'expand':
        return f"Expand “{name}” in {app}"
    if action == 'collapse':
        return f"Collapse “{name}” in {app}"
    if action == 'scroll':
        return f"Scroll {op.get('direction', 'down')} in “{name}” in {app}"
    if action == 'scroll_to':
        return f"Scroll to “{name}” in {app}"
    if action == 'set_text':
        text = op.get('text', '')
        shown = text if len(text) <= 40 else text[:39] + '…'
        return f"Write “{shown}” in “{name}” in {app}" if text else f"Clear “{name}” in {app}"
    if action == 'toggle':
        return f"Switch “{name}” in {app}"
    if action in ('check', 'uncheck'):
        return f"Turn {'on' if action == 'check' else 'off'} “{name}” in {app}"
    if action == 'select':
        return f"Choose “{op.get('option', '')}” in “{name}” in {app}"
    return f"Click “{name}” in {app}"


def _past(line: str) -> str:
    for now, done in PAST.items():
        if line.startswith(now):
            return done + line[len(now):]
    return line


# Everything a run made, moved or renamed that is still where it put it.
def places_of(results: List[dict]) -> List[str]:
    return [entry['place'] for entry in results or []
            if entry.get('status') == 'done' and entry.get('place') and os.path.exists(entry['place'])]


# Where the bubble's Show takes you: the last of those, or None.
def place_of(results: List[dict]) -> Optional[str]:
    places = places_of(results)
    return places[-1] if places else None


def _short(path: str) -> str:
    home = str(Path.home())
    path = str(path)
    return '~' + path[len(home):] if path.lower().startswith(home.lower()) else path


# ── The real run ─────────────────────────────────────────────────────────────

# Runs the operations in order. Each one checks its source again: a file that
# vanished since the rehearsal is skipped, never replaced by another. Returns
# [{'op', 'status': done|skipped|failed|cancelled, 'detail', 'undo': {...} or
# None, 'place': where the result is, for the bubble's Show}]. `cancel`: once
# it is set no further step starts (they are skipped, "stopped by you"); a
# step in an app running then is cut short ('cancelled'). `pause()` blocks
# before each step while a new message is decided on.
def replay(ops: List[dict], backend: Backend, run_command: Callable[[str], bool] = lambda p: False,
           cancel: Optional[threading.Event] = None, pause: Callable[[], None] = lambda: None) -> List[dict]:
    results = []
    # Steps in other apps build on each other (the menu, then its item): once
    # one didn't happen, the rest aren't pressed in a screen that isn't the
    # one they were planned for.
    ui_stopped = False
    # A window, a desktop, a write or an Enter that didn't happen stops every
    # step after it: they were planned for a screen that isn't there.
    stopped = False
    for op in ops:
        kind = op['op']
        entry = {'op': kind, 'status': 'done', 'detail': '', 'undo': None}
        if stopped:
            entry.update(status='skipped', detail="the step before it didn't happen")
            results.append(entry)
            continue
        pause()
        if cancel is not None and cancel.is_set():
            entry.update(status='skipped', detail='stopped by you')
            results.append(entry)
            continue
        try:
            if kind == 'window':
                if not backend.bring_front(op['hwnd']):
                    raise ActionError(f"Windows didn't let Koli bring “{op['title']}” to the front")
            elif kind == 'desktop':
                if not backend.switch_desktop(op['number']):
                    raise ActionError(f"Windows didn't move to desktop {op['number']}")
            elif kind == 'send':
                # Enter only after every step before it happened, into the
                # window planned, never in a password field.
                why = _not_here(op, backend)
                if not op.get('window'):
                    why = "Koli couldn't tell which window to press Enter in"
                if any(r['status'] != 'done' for r in results):
                    why = "the step before it didn't happen"
                if why:
                    entry.update(status='skipped', detail=why)
                elif not backend.press_enter():
                    raise ActionError("Enter didn't go through")
            elif kind == 'ui':
                if ui_stopped:
                    entry.update(status='skipped', detail="an earlier step in an app didn't happen")
                else:
                    from . import desktop
                    headed = bool(getattr(backend, 'headed_enabled', lambda: False)())
                    status, detail = desktop.perform(op, backend.desktop, headed=headed, bring_front=backend.bring_front)
                    entry.update(status=status, detail=detail)
                    if status == 'done':
                        entry['undo'] = _ui_undo(op)
                    else:
                        ui_stopped = True
            elif kind == 'drive':
                act = op.get('action')
                if act == 'upload':
                    if not os.path.exists(op['source']):
                        entry.update(status='skipped', detail=f"{os.path.basename(op['source'])} is gone")
                        results.append(entry)
                        continue
                    uploaded = backend.drive_upload(op['source'], folder=op.get('folder', ''))
                    entry['output'] = str(uploaded.get('webViewLink') or uploaded.get('name') or '')
                elif act == 'download':
                    saved = backend.drive_download(op['file_id'], op['target_dir'])
                    entry['detail'] = entry['place'] = saved
                    entry['undo'] = {'op': 'recycle', 'path': saved}
                elif act == 'share':
                    link = backend.drive_share(op['file_id'])
                    entry['output'] = link
                    if link:
                        backend.set_clipboard(link)
            elif kind == 'open':
                target = op.get('url') or op.get('target')
                if op.get('target') and (not os.path.exists(target) or not can_open(target)):
                    raise ActionError('it is gone or not something Koli opens')
                backend.open_path(target)
            elif kind == 'open_app':
                if op.get('launch'):
                    from . import desktop
                    status, detail = desktop.perform({'op': 'ui', 'action': 'launch', 'app': op['launch'],
                                                      'name': op['launch']}, backend.desktop,
                                                     bring_front=backend.bring_front)
                    if status != 'done':
                        raise ActionError(detail or f"{op['launch']} didn't start")
                else:
                    backend.start_app(op['shortcut'])
            elif kind == 'run_command':
                if not run_command(op['phrase']):
                    raise ActionError('the command did not run')
            elif kind == 'paste':
                # Only into the window the text came from (or you were in, or
                # window() brought up), never into a password field.
                why = _not_here(op, backend)
                if why:
                    entry.update(status='skipped', detail=why)
                elif not backend.paste(op['text']):
                    raise ActionError("the paste didn't go through")
            elif kind == 'copy_text':
                # No Undo: it would keep your old clipboard (a password,
                # maybe) in the history file.
                backend.set_clipboard(op['text'])
            elif kind in ('copy', 'move'):
                if not os.path.exists(op['source']):
                    entry.update(status='skipped', detail=f"{os.path.basename(op['source'])} is gone")
                    results.append(entry)
                    continue
                os.makedirs(op['target_dir'], exist_ok=True)
                target = _free_path(op['target_dir'], op['name'])
                if kind == 'move':
                    shutil.move(op['source'], target)
                    entry['undo'] = {'op': 'move_back', 'from': target, 'to': op['source']}
                elif op.get('is_dir'):
                    shutil.copytree(op['source'], target)
                    entry['undo'] = {'op': 'recycle', 'path': target}
                else:
                    shutil.copy2(op['source'], target)
                    entry['undo'] = {'op': 'recycle', 'path': target}
                entry['detail'] = entry['place'] = target
            elif kind == 'rename':
                if not os.path.exists(op['source']):
                    entry.update(status='skipped', detail=f"{os.path.basename(op['source'])} is gone")
                    results.append(entry)
                    continue
                if os.path.exists(op['path']):
                    raise ActionError(f"{op['name']} is already there")
                os.rename(op['source'], op['path'])
                entry['undo'] = {'op': 'move_back', 'from': op['path'], 'to': op['source']}
                entry['place'] = op['path']
            elif kind == 'make_folder':
                if not os.path.isdir(op['path']):
                    os.makedirs(op['path'])
                    entry['undo'] = {'op': 'remove_folder', 'path': op['path']}
                entry['place'] = op['path']
            elif kind == 'system':
                from .system import dangers
                undo = op.get('undo') or ''
                if op.get('before'):
                    # Only a plain value goes into the command (a number, a
                    # name): never quotes, ";", "|", "$", brackets or backticks.
                    read, value = backend.run_system(op['before'])
                    value = value.strip()
                    undo = undo.replace('{before}', value) if read and PLAIN_VALUE.fullmatch(value) else ''
                # It may have run without a password because it can be put
                # back: without a safe undo now, it doesn't run at all.
                if op.get('undo') and (not undo or dangers(undo)):
                    entry.update(status='skipped', detail="couldn't read the current value, so it couldn't be undone")
                    results.append(entry)
                    continue
                ok, output = backend.run_system(op['command'])
                if not ok:
                    raise ActionError(output)
                entry['output'] = output
                if undo:
                    entry['undo'] = {'op': 'system', 'command': undo}
            elif kind == 'delete':
                if not os.path.exists(op['source']):
                    entry.update(status='skipped', detail=f"{os.path.basename(op['source'])} is gone")
                    results.append(entry)
                    continue
                if not backend.to_recycle_bin([op['source']]):
                    raise ActionError("the Recycle Bin didn't take it")
                entry['undo'] = {'op': 'restore', 'path': op['source']}
        except Exception as e:
            entry.update(status='failed', detail=str(e) or e.__class__.__name__)
        if kind in STOPS_THE_REST and entry['status'] != 'done':
            stopped = True
        results.append(entry)
    return results


# The steps whose failure stops everything after them (see replay).
STOPS_THE_REST = ('window', 'desktop', 'paste', 'send')


# Why text or a key must not go out now ('' when it may): the window planned
# isn't in front (its handle, or the app's process when no handle was known),
# or the cursor is in a password field.
def _not_here(op: dict, backend: Backend) -> str:
    now = backend.foreground()
    if op.get('window') and (now.get('hwnd') or now.get('pid')) != op['window']:
        return 'you moved to another window'
    # A handle Windows gave to another window since: the program tells.
    if op.get('app') and now.get('exe') and str(now['exe']).lower() != str(op['app']).lower():
        return 'you moved to another window'
    if backend.focused_is_password():
        return 'the cursor is in a password field'
    return ''


# What puts a step in another app back: a switch is switched again, a field
# gets its old text. A click or a choice can't be known to reverse.
def _ui_undo(op: dict) -> Optional[dict]:
    where = {'op': 'ui', 'app': op['app'], 'name': op['name'], 'role': op.get('role') or '', 'ref': ''}
    if op.get('window'):
        where['window'] = op['window']
    if op['action'] == 'toggle':
        return {**where, 'action': 'toggle'}
    if op['action'] in ('check', 'uncheck') and isinstance(op.get('was_checked'), bool):
        return {**where, 'action': 'check' if op['was_checked'] else 'uncheck'}
    if op['action'] == 'set_text' and isinstance(op.get('old_value'), str):
        return {**where, 'action': 'set_text', 'text': op['old_value']}
    return None


def _free_path(folder: str, name: str) -> str:
    stem, suffix = os.path.splitext(name)
    candidate, n = os.path.join(folder, name), 2
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{stem} ({n}){suffix}")
        n += 1
    return candidate


# Reverses a run's results, last first. Returns (undone, needs_you): how many
# were undone, and the names that must come back from the Recycle Bin by hand
# (the Recycle Bin is opened for them).
def undo(results: List[dict], backend: Backend) -> tuple:
    undone, by_hand = 0, []
    for entry in reversed(results):
        step = entry.get('undo')
        if not step or entry.get('status') != 'done':
            continue
        try:
            if step['op'] == 'move_back':
                if os.path.exists(step['from']):
                    os.makedirs(os.path.dirname(step['to']), exist_ok=True)
                    shutil.move(step['from'], _free_path(os.path.dirname(step['to']), os.path.basename(step['to'])))
                    undone += 1
            elif step['op'] == 'recycle':
                if os.path.exists(step['path']) and backend.to_recycle_bin([step['path']]):
                    undone += 1
            elif step['op'] == 'remove_folder':
                if os.path.isdir(step['path']) and not os.listdir(step['path']):
                    os.rmdir(step['path'])
                    undone += 1
            elif step['op'] == 'restore':
                by_hand.append(os.path.basename(step['path']))
            elif step['op'] == 'system':
                # The reverse command was reviewed with the one it reverses,
                # and is checked against the danger list once more as stored.
                from .system import dangers
                if not dangers(step['command']) and backend.run_system(step['command'])[0]:
                    undone += 1
            elif step['op'] == 'ui':
                from . import desktop
                headed = bool(getattr(backend, 'headed_enabled', lambda: False)())
                if desktop.perform(step, backend.desktop, headed=headed, bring_front=backend.bring_front)[0] == 'done':
                    undone += 1
        except Exception:
            continue
    if by_hand:
        try:
            backend.open_recycle_bin()
        except Exception:
            pass
    return undone, by_hand
