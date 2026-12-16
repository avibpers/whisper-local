# agent/world.py
# The live picture of the PC: every open window of every virtual desktop and
# whether a text field has focus, and the one place that turns a spoken name
# into a window. `pick` never guesses: text may be written into what it returns.

import logging
import re
import threading
import time
from typing import Callable, List, Optional

from ..utils import normalize_spoken

logger = logging.getLogger(__name__)

# A picture older than this is read again before anyone uses it. Listing the
# windows takes milliseconds, so there is no background thread: it is read
# on demand, and at the wake word.
STALE_S = 2.0

# A picture taken at the wake word (`prepare`) is used by the first read even
# when it is older than STALE_S, if it is younger than this: the request
# follows the wake word within seconds, and the writer should not wait for a
# listing that was just made. Then it is read again in the background.
PREPARED_S = 15.0


# Runs `work` on a daemon thread, so a read in the background never holds the
# program up.
def _spawn_daemon(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name='world-refresh').start()


# A name or title as words: no punctuation, one space between words ("Foo & Bar"
# reads "foo bar", as spoken).
def _spoken_words(text: str) -> str:
    return ' '.join(normalize_spoken(text).split())

# How well a window answers to a spoken name (higher is better, 0 is no).
SCORE_PROGRAM = 4        # the name is the program's: "soul" for soul.exe
SCORE_MAIN_OR_APP = 3    # the name is the main name or the app in the title
SCORE_WORDS = 2          # every word of the name starts a word of the title

# The most titles a "which one?" reason lists.
MAX_TITLES_IN_REASON = 3


class World:
    # `list_windows()` -> the dicts of platform windows(); `list_desktops()` ->
    # (current, count); `probe()` -> the focused control's facts ({} unknown);
    # `names_of(exe, title)` -> [program, app, main name] (the platform's rules).
    def __init__(self, list_windows: Callable[[], List[dict]],
                 list_desktops: Callable[[], tuple] = lambda: (1, 1),
                 probe: Callable[[], dict] = lambda: {},
                 clock: Callable[[], float] = time.monotonic,
                 names_of: Optional[Callable[[str, str], list]] = None,
                 spawn: Callable[[Callable[[], None]], None] = _spawn_daemon):
        self._list_windows = list_windows
        self._list_desktops = list_desktops
        self._probe = probe
        self._clock = clock
        self._names_of = names_of
        self._spawn = spawn
        self._picture: Optional[dict] = None
        self._prepared: Optional[dict] = None    # the picture `prepare` took, until its first read
        self._prepared_lock = threading.Lock()

    # ── The picture ──

    # Reads the windows, the desktops and the focus now. A read that fails
    # leaves no windows: an empty picture sends a request to the next speed,
    # an old one could send text to the wrong window.
    def refresh(self) -> None:
        try:
            windows = [dict(window) for window in self._list_windows()]
        except Exception:
            logger.exception('Listing the windows failed')
            windows = []
        try:
            current, count = self._list_desktops()
        except Exception:
            logger.exception('Reading the desktops failed')
            current, count = 1, 1
        try:
            focus = self._probe() or {}
            text_field = bool(focus.get('editable')) and not focus.get('password')   # nothing is written into a password box
        except Exception:
            text_field = False
        self._picture = {'windows': windows, 'desktop': current, 'desktops': count,
                         'text_field': text_field, 'at': self._clock()}

    # Reads the picture ahead of a request (the wake word was heard) and keeps
    # it for the first read, which then takes it without waiting.
    def prepare(self) -> None:
        self.refresh()
        with self._prepared_lock:
            self._prepared = self._picture

    # True once for the picture `prepare` took, while it is under PREPARED_S old.
    def _take_prepared(self) -> bool:
        with self._prepared_lock:
            prepared, self._prepared = self._prepared, None
        return prepared is not None and prepared is self._picture and self._clock() - prepared['at'] <= PREPARED_S

    # The picture, read again first when it is older than STALE_S. The first
    # read after `prepare` uses the prepared picture as it is and reads the
    # windows again in the background.
    def snapshot(self) -> dict:
        if self._take_prepared():
            if self._clock() - self._picture['at'] > STALE_S:
                self._spawn(self.refresh)
        elif self._picture is None or self._clock() - self._picture['at'] > STALE_S:
            self.refresh()
        picture = self._picture
        return {**picture, 'windows': [dict(window) for window in picture['windows']]}

    # One line per window for the AI's prompt, most recently used first.
    def lines(self, limit: int = 40) -> List[str]:
        picture = self.snapshot()
        several_desktops = picture['desktops'] > 1
        lines = []
        for window in picture['windows'][:limit]:
            exe = window['exe']
            parts = [exe[:-4] if exe.lower().endswith('.exe') else exe, f"“{window['title']}”"]
            if several_desktops and window.get('desktop'):
                parts.append(f"desktop {window['desktop']}")
            if window.get('minimized'):
                parts.append('minimized')
            if window.get('front'):
                parts.append('in front')
            lines.append(' · '.join(parts))
        return lines

    # ── Finding a window by the name spoken ──

    def _names(self, exe: str, title: str) -> list:
        if self._names_of is None:
            from ..platform import window_focus
            self._names_of = window_focus._names_of
        return self._names_of(exe, title)

    # How well one window answers to the (already normalized) name.
    def _score(self, wanted: str, window: dict) -> int:
        program, app, main = self._names(window['exe'], window['title'])
        if wanted == _spoken_words(program):
            return SCORE_PROGRAM
        if wanted in (_spoken_words(main), _spoken_words(app)):
            return SCORE_MAIN_OR_APP
        title_words = _spoken_words(window['title']).split()
        if all(any(word.startswith(spoken) for word in title_words) for spoken in wanted.split()):
            return SCORE_WORDS
        return 0

    # The windows that answer to `name`, each a copy with its `score`, best
    # first; among equal scores the most recently used first (the list's order).
    def find(self, name: str) -> List[dict]:
        wanted = _spoken_words(name)
        if not wanted:
            return []
        found = []
        for window in self.snapshot()['windows']:
            score = self._score(wanted, window)
            if score:
                found.append({**window, 'score': score})
        return sorted(found, key=lambda window: -window['score'])

    # (window, '') when one window alone answers best to `name`; else
    # (None, why): none, or several equally well (never a choice among equals).
    def pick(self, name: str) -> tuple:
        found = self.find(name)
        if not found:
            return None, f'no window is called “{name}”'
        best = [window for window in found if window['score'] == found[0]['score']]
        if len(best) == 1:
            return best[0], ''
        titles = ', '.join(f"“{window['title']}”" for window in best[:MAX_TITLES_IN_REASON])
        return None, f'{len(best)} windows are called “{name}”: {titles}'
