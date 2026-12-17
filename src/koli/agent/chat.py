# agent/chat.py
# The conversation with the agent in its own floating window. It opens on what
# you say after "Anything else?", or when the AI takes a command, and closes
# after you're quiet for wake_word.chat_silence_seconds, or with its Close
# button. It holds what you said and what Koli did, and tells the window
# through the 'chat' event. The wake listener hears you while it is open
# (wake_word.CHAT). Design: docs/design/agent-chat.md.

import logging
import threading
import time
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

MAX_TURNS = 60
DEFAULT_SILENCE_S = 20.0

# Saying only one of these (with words like "the task", "please" around it)
# stops the AI at once and drops anything you said meanwhile, and ends the
# conversation. The whole message is matched, after the wake word and filler:
# "stop doing that" stops her, "stop the music" is a request. A one-word entry
# may also repeat or join others ("abort, abort, stop the task"). "Abort,
# abort, stop the task" went to the AI as a request (2026-11-08); "Viaset,
# stop doing that" waited behind a drawing for 113 s (2026-12-17).
STOP_PHRASES = (
    'stop', 'cancel', 'abort', 'enough', 'quit', 'exit', 'bye', 'goodbye', 'close', 'nevermind', 'wait',
    'stop it', 'stop that', 'stop this', 'stop doing that', 'stop doing it', 'stop doing this',
    'stop what youre doing', 'stop right there', 'stop right now', 'stop everything',
    'hold on', 'hang on', 'wait a second', 'wait a moment', 'wait a minute', 'never mind', 'forget it',
    'thats enough', 'thats all', 'thats it', 'that is all',
    'עצור', 'עצרי', 'תעצור', 'תעצרי', 'די', 'די כבר', 'מספיק', 'חכה', 'חכי', 'רגע', 'ביטול', 'בטל', 'בטלי',
    'תבטל', 'תבטלי', 'תפסיק', 'תפסיקי', 'הפסק', 'הפסיקי', 'סגור', 'תסגור', 'זהו', 'זה הכל', 'עזוב', 'עזבי',
)
# The one-word entries: these may repeat or come together in one message.
STOP_WORDS = frozenset(p for p in STOP_PHRASES if ' ' not in p)
FILLER = frozenset('the a task it that this please now all everything koli chat conversation window thanks thank you '
                   'ok okay hey just את זה המשימה הכל בבקשה עכשיו תודה'.split())


# Whether what you said only asks to stop: one of STOP_PHRASES with nothing
# but filler around it, or only one-word stops and filler. `ignore`: more
# words that may stand around it (your wake word, when it wasn't stripped).
def is_stop(text: str, ignore=()) -> bool:
    from ..utils import normalize_spoken
    words = normalize_spoken(text).split()
    if not words:
        return False
    around = FILLER | {w for word in ignore for w in normalize_spoken(word).split()}
    for phrase in STOP_PHRASES:
        wanted = phrase.split()
        for start in range(len(words) - len(wanted) + 1):
            if words[start:start + len(wanted)] == wanted and \
                    all(w in around for w in words[:start] + words[start + len(wanted):]):
                return True
    return any(w in STOP_WORDS for w in words) and all(w in STOP_WORDS or w in around for w in words)

# The agent's phases (agent/runner.py) as the conversation shows them.
WORKING = ('thinking', 'checking', 'working')                    # a status line, the clock waits
WAITING_ON_YOU = ('ask', 'approve')                             # Koli's turn, the clock waits for your answer
FINISHED = ('done', 'failed', 'not_understood', 'nothing', 'cancelled', 'undone', 'offer_save', 'needs_password')


class ChatSession:
    # `publish(payload)` sends a 'chat' event; `silence_seconds()` reads the
    # setting each time, so a change applies to the open conversation.
    # `on_change(open)` runs when it opens and closes (the music goes down and back up).
    def __init__(self, publish: Callable[[dict], None], silence_seconds: Callable[[], float] = lambda: DEFAULT_SILENCE_S,
                 clock: Callable[[], float] = time.monotonic, timer: Callable = threading.Timer,
                 on_change: Optional[Callable[[bool], None]] = None):
        self._publish = publish
        self._on_change = on_change
        self._silence_seconds = silence_seconds
        self._clock = clock
        self._timer_factory = timer
        self._lock = threading.RLock()
        self._timer = None
        self._open = False
        self.state = 'closed'          # closed, listening, working
        self.turns: List[dict] = []
        self.status = ''
        self._id = 0

    # ── Opening and closing ─────────────────────────────────────────────────

    def is_open(self) -> bool:
        return self._open

    # Opens it, or keeps it open: a new conversation starts empty.
    def open(self, why: str = ''):
        with self._lock:
            if self._open:
                return
            self._open = True
            self._id += 1
            self.turns = []
            self.state, self.status = 'listening', ''
            logger.info(f"Agent chat opened{f' ({why})' if why else ''}")
            self._send({'event': 'open', **self.snapshot()})
            self._arm()
        self._changed(True)

    # `why`: quiet (the silence ran out), closed (its button), or another reason for the log.
    def close(self, why: str = 'closed'):
        with self._lock:
            if not self._open:
                return
            self._open = False
            self.state = 'closed'
            self._cancel_timer()
            logger.info(f"Agent chat closed ({why})")
            self._send({'event': 'close', 'why': why, 'id': self._id})
        self._changed(False)

    # ── What happened ───────────────────────────────────────────────────────

    def you(self, text: str):
        self._add('you', text)

    # Koli's turn: what it did or answered. `kind` colours it on the page.
    def koli(self, text: str, kind: str = 'reply', **extra):
        self._add('koli', text, kind, **extra)

    # Koli is working: a status line, and the silence doesn't count meanwhile.
    def working(self, text: str = 'Working…'):
        with self._lock:
            if not self._open:
                return
            self.state, self.status = 'working', text
            self._cancel_timer()
            self._send({'event': 'status', 'state': self.state, 'status': text, 'id': self._id})

    # Back to listening for you: the silence counts from now.
    def listening(self):
        with self._lock:
            if not self._open:
                return
            self.state, self.status = 'listening', ''
            self._send({'event': 'status', 'state': self.state, 'status': '', 'closes_after': self._silence(),
                        'id': self._id})
            self._arm()

    # An 'agent' event (agent/runner.py) as the conversation shows it. Only
    # while it is open: a quick command's AI action keeps to the bubble.
    def on_agent(self, payload: dict):
        if not self._open or not isinstance(payload, dict):
            return
        phase, text = payload.get('phase', ''), payload.get('text') or ''
        if phase in WORKING:
            self.working(text or 'Working…')
        elif phase in WAITING_ON_YOU:
            self._add('koli', text, phase, needs=payload.get('needs') or '', lines=payload.get('lines') or [])
            with self._lock:
                self.state = 'working'
                self._cancel_timer()
        elif phase in FINISHED:
            self._add('koli', text, phase, lines=payload.get('lines') or [], speed=payload.get('speed') or '')

    # ── For the page ────────────────────────────────────────────────────────

    def snapshot(self) -> dict:
        with self._lock:
            return {'id': self._id, 'open': self._open, 'state': self.state, 'status': self.status,
                    'turns': list(self.turns), 'closes_after': self._silence()}

    # ── Inside ──────────────────────────────────────────────────────────────

    def _add(self, who: str, text: str, kind: str = '', **extra):
        text = (text or '').strip()
        if not text:
            return
        with self._lock:
            if not self._open:
                return
            turn = {'who': who, 'text': text, 'kind': kind, 'at': time.strftime('%H:%M:%S'), **extra}
            self.turns = (self.turns + [turn])[-MAX_TURNS:]
            self._send({'event': 'turn', 'turn': turn, 'id': self._id})
            if self.state == 'listening':
                self._arm()

    def _silence(self) -> float:
        try:
            return max(5.0, float(self._silence_seconds() or DEFAULT_SILENCE_S))
        except (TypeError, ValueError):
            return DEFAULT_SILENCE_S

    def _arm(self):
        self._cancel_timer()
        session = self._id
        self._timer = self._timer_factory(self._silence(), lambda: self._quiet(session))
        self._timer.daemon = True
        self._timer.start()

    # The silence ran out, for the conversation it was set for.
    def _quiet(self, session: int):
        with self._lock:
            if session == self._id and self._open and self.state == 'listening':
                self.close('quiet')

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _changed(self, is_open: bool):
        if self._on_change is None:
            return
        try:
            self._on_change(is_open)
        except Exception as e:
            logger.debug(f"Agent chat: {'opening' if is_open else 'closing'} step failed: {e}")

    def _send(self, payload: dict):
        try:
            self._publish(payload)
        except Exception as e:
            logger.debug(f"Agent chat event not sent: {e}")
