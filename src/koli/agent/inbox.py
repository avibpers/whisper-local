# agent/inbox.py
# What you say to the agent, one request at a time on a worker thread of its
# own, so the wake listener keeps hearing you while she works. A new message
# while a request runs pauses her while the small model decides what it means
# (do it after, instead, as a change, undo first, answer it, or stop), and she
# says in the chat what she decided. Without that model (off, slow, unclear)
# the fixed rule: the request stops; when it had changed nothing yet, the new
# message joins it ("open sketch in chrome. no, in edge"), otherwise it is a
# request of its own. Design: docs/design/agent-chat.md.

import logging
import threading
import time
from typing import Callable, List, Optional

from .runner import CANCELLED, FAILED, RAN

logger = logging.getLogger(__name__)

# After this long a stopped request that still runs is said to be stopping;
# the new message keeps waiting for it: two requests never run at once. Rare
# now: a model call and an agent-desktop call (a drawing too) end at a Cancel.
STOP_WAIT_S = 5.0


# Messages said one after another, as one request: "open sketch in chrome.
# no, in edge". A message that already ends a sentence keeps its own mark.
def join_messages(messages: List[str]) -> str:
    joined = ''
    for message in messages:
        message = (message or '').strip()
        if not message:
            continue
        if not joined:
            joined = message
        elif joined[-1] in '.?!':
            joined = f"{joined} {message}"
        else:
            joined = f"{joined}. {message}"
    return joined


# The new task the small model cut out of your message ("undo that and draw a
# cat" → "draw a cat"), only when it is a run of your own words: text the
# model wrote itself never becomes a request ('' then: she undoes and waits).
def _said_part(task: str, message: str) -> str:
    from ..utils import normalize_spoken
    words, said = normalize_spoken(task or '').split(), normalize_spoken(message or '').split()
    if not words:
        return ''
    for start in range(len(said) - len(words) + 1):
        if said[start:start + len(words)] == words:
            return task.strip()
    logger.info("AI action: the new task the model gave isn't in your words; only the undo runs")
    return ''


def _short(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[:limit] + '…'


# What she says when the model gave no line of its own for its decision.
REPLIES = {
    'continue_then': "Okay, I'll do that after this.",
    'replace': "Okay, I'll stop this and do that instead.",
    'change': "Okay, changing it.",
    'undo_then': "Okay, I'll undo what I did, then do that.",
    'undo': "Okay, I'll undo what I did.",
    'answer': "Still working on it.",
    'stop': "Stopped.",
    'fallback': "One moment: I'm stopping this to take what you said.",
}
CANT_UNDO = "I can't undo what I did here"


class Job:
    # One of your saved AI commands (or "undo last action") said while she
    # works: it runs on the inbox's thread too, after the stopped request,
    # alone and never joined with anything. `run()` does it.
    def __init__(self, label: str, run: Callable[[], object]):
        self.label = label
        self.run = run

    def __str__(self):
        return self.label


class Alone:
    # A message that runs as a request of its own, after what runs now, never
    # joined with anything: "do that after this", or "instead".
    def __init__(self, text: str):
        self.text = text

    def __str__(self):
        return self.text


class _Deciding:
    # A message said during request number `run_id`, while the small model
    # decides what it means; `status`: the chat's status line before it, put
    # back when she goes on.
    def __init__(self, text: str, run_id: int, status: str = ''):
        self.text, self.run_id, self.status = text, run_id, status


class AgentInbox:
    # `runner()` and `chat()` return the AgentRunner and the ChatSession (read
    # each time, so a swapped runner is used). `timer` makes the "still
    # stopping" watch (threading.Timer; tests pass their own).
    def __init__(self, runner: Callable[[], object], chat: Callable[[], object],
                 stop_wait_s: float = STOP_WAIT_S, timer: Callable = threading.Timer):
        self._runner = runner
        self._chat = chat
        self._stop_wait_s = stop_wait_s
        self._timer_factory = timer
        self._lock = threading.Lock()
        self._pending: list = []               # said and not yet started, in order (text, Alone or a Job)
        self._deciding: List[_Deciding] = []   # said during the running request, being decided on
        self._decided = threading.Condition(self._lock)
        self._current: Optional[str] = None    # the request running now
        self._run_id = 0                       # counts the requests started, for the stop watch
        self._interrupted = False              # a new message asked the current request to stop
        self._replied = False                  # she already said what she'll do about it (a decision)
        self._worker: Optional[threading.Thread] = None
        self._idle = threading.Event()
        self._idle.set()

    # ── From the state manager ──────────────────────────────────────────────

    # True from the moment a request is handed over until the last one ends.
    def busy(self) -> bool:
        with self._lock:
            return self._worker is not None

    # A request for the agent (text, or a Job). Runs now when nothing does.
    # Said while a request runs: she pauses and the small model decides what
    # it means (_decide, on a thread of its own); without that model, or for a
    # Job, the running request is asked to stop and this one waits for it.
    def submit(self, text) -> None:
        if not isinstance(text, Job):
            text = (text or '').strip()
            if not text:
                return
        stopping = None
        deciding = None
        with self._lock:
            runner = self._runner() if self._worker is not None and self._current is not None else None
            if runner is not None and not isinstance(text, Job) and self._can_decide(runner):
                deciding = _Deciding(text, self._run_id, self._chat_status())
                self._deciding.append(deciding)
                runner.pause()
            else:
                self._pending.append(text)
                if self._worker is None:
                    self._idle.clear()
                    self._worker = threading.Thread(target=self._work, daemon=True, name='agent-request')
                    self._worker.start()
                    return
                if self._current is not None and not self._interrupted:
                    stopping = self._interrupt()
        if deciding is not None:
            logger.info("AI action: a new message came while she worked; she pauses while it is decided on")
            self._tell_working('One moment…')
            threading.Thread(target=self._decide, args=(deciding,), daemon=True, name='agent-decision').start()
            return
        if stopping is not None:
            logger.info("AI action: a new message came while she worked; stopping the current request")
            self._tell_working('Stopping, to take what you just said…')
            self._watch_stop(stopping)

    # Asks the running request to stop, so what waits joins it or follows it
    # (_after_run); returns its number, for the stop watch. Under the lock: the
    # worker clears Cancel under it too, so this one can't be wiped by a
    # request that is just starting.
    def _interrupt(self) -> int:
        self._interrupted = True
        runner = self._runner()
        runner.cancel()
        self._resume(runner)
        return self._run_id

    @staticmethod
    def _can_decide(runner) -> bool:
        try:
            return bool(getattr(runner, 'can_decide', lambda: False)())
        except Exception:
            return False

    # Lets her go on when no other message is being decided on.
    def _resume(self, runner) -> None:
        if not self._deciding:
            resume = getattr(runner, 'resume', None)
            if resume is not None:
                resume()

    # ── Deciding on a message said while she works ──────────────────────────

    # Asks the small model (runner.decide), then applies what it said, logs
    # one line and says her reply in the chat. She stays paused meanwhile;
    # whatever happens, she is resumed or stopped at the end.
    def _decide(self, message: _Deciding) -> None:
        started = time.monotonic()
        try:
            verdict = self._runner().decide(message.text)
        except Exception as e:
            logger.info(f"AI action: the new message couldn't be decided on ({e})")
            verdict = None
        took = time.monotonic() - started
        reply, label = self._apply(message, verdict)
        if label:
            how = f"reflex {took:.1f} s" if verdict is not None else \
                f"fallback: no clear answer from the small model in {took:.1f} s"
            logger.info(f"AI action: new message while she works → {label} ({how})")
        if reply:
            self._say(reply)
        if label in ('replace', 'change', 'fallback', 'undo_then', 'stop'):
            self._watch_stop(message.run_id)
        elif label in ('continue_then', 'answer'):
            self._tell_working(message.status or 'Working…')     # she goes on: not "One moment…" any more

    # What the decision does, under the lock. Returns (her reply, the label for
    # the log); ('', '') when the message was dropped meanwhile (a stop).
    def _apply(self, message: _Deciding, verdict: Optional[dict]) -> tuple:
        with self._lock:
            if message not in self._deciding:
                return '', ''
            self._deciding.remove(message)
            runner = self._runner()
            try:
                return self._settle(message, verdict, runner)
            finally:
                self._resume(runner)
                self._decided.notify_all()

    # The decision on `message`, applied (under the lock).
    def _settle(self, message: _Deciding, verdict: Optional[dict], runner) -> tuple:
        text = message.text
        decision = verdict['decision'] if verdict else 'fallback'
        reply = (verdict or {}).get('reply') or ''
        if message.run_id != self._run_id or self._current is None:
            # Her request ended while it was decided on: nothing to change in it.
            if decision == 'stop':
                return '', 'stop (her request had already ended)'
            if decision == 'answer' and reply:
                return reply, 'answer (her request had already ended)'
            self._pending.append(text)
            return '', f'{decision}, after her request ended: it runs next'
        if decision == 'continue_then':
            self._pending.append(Alone(text))
        elif decision == 'replace':
            self._pending.append(Alone(text))
            runner.cancel()
        elif decision in ('change', 'fallback'):
            self._pending.append(text)
            if not self._interrupted:
                self._interrupt()
            self._replied = True        # her reply now says it: nothing more when the run ends
        elif decision == 'undo_then':
            task = _said_part(verdict.get('task') or '', text)
            if not self._can_undo(runner):
                # Nothing it did has an undo: say so, and do the new part (or stop).
                if task:
                    self._pending.append(Alone(task))
                runner.cancel()
                reply = f"{CANT_UNDO}; {'doing what you asked instead' if task else 'I stopped it'}."
            else:
                undo = Job('undo what she did', lambda: self._undo(runner))
                self._pending[:0] = [undo] + ([Alone(task)] if task else [])
                runner.cancel()
                reply = reply or REPLIES['undo_then' if task else 'undo']
        elif decision == 'stop':
            self._pending = [item for item in self._pending if isinstance(item, Job)]
            runner.cancel()
        # 'answer': nothing changes; she goes on.
        return reply or REPLIES[decision], decision

    @staticmethod
    def _can_undo(runner) -> bool:
        try:
            return bool(runner.can_undo_request())
        except Exception:
            return False

    # Runs on the inbox's thread, after the stopped request.
    def _undo(self, runner) -> None:
        if not runner.undo_request():
            self._say(f"{CANT_UNDO}.")

    # "Stop", the chat's Close or the bubble's Cancel: the running request
    # stops and nothing waiting starts. True when there was anything to stop.
    def stop(self) -> bool:
        with self._lock:
            dropped = len(self._pending) + len(self._deciding)
            self._pending, self._deciding = [], []
            running = self._current is not None
            self._interrupted = False
            if running:
                self._runner().cancel()
                self._resume(self._runner())
            self._decided.notify_all()
        if dropped:
            logger.info(f"AI action: {dropped} waiting message(s) dropped (you said stop)")
        return running or bool(dropped)

    # Waits until nothing runs or waits (tests, shutting down). True when idle.
    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        return self._idle.wait(timeout)

    # ── The worker ──────────────────────────────────────────────────────────

    # Takes what waits (the messages up to the next Job, joined, or that Job
    # alone), runs it, and decides what the next one is, until nothing waits.
    def _work(self) -> None:
        while True:
            with self._lock:
                # A message still being decided on may become the next request.
                while not self._pending and self._deciding:
                    self._decided.wait(0.5)
                if not self._pending:
                    # Listening again before anyone can see the inbox idle: a
                    # message just after can't have its run armed with the
                    # conversation's close timer.
                    chat = self._chat()
                    if chat is not None:
                        try:
                            chat.listening()
                        except Exception as e:
                            logger.debug(f"Agent chat not set to listening: {e}")
                    self._worker = None
                    self._idle.set()
                    break
                request = self._take()
                self._current = str(request)
                self._interrupted = False
                self._run_id += 1
                runner = self._runner()
                runner.clear_cancel()
            outcome = self._run(runner, request)
            self._after_run(runner, request, outcome)

    # The next request out of the waiting list (under the lock): plain messages
    # up to the next Job or Alone, joined, or that one alone.
    def _take(self):
        if not isinstance(self._pending[0], str):
            return self._pending.pop(0)
        cut = next((i for i, item in enumerate(self._pending) if not isinstance(item, str)), len(self._pending))
        messages, self._pending = self._pending[:cut], self._pending[cut:]
        return join_messages(messages)

    def _run(self, runner, request) -> str:
        try:
            if isinstance(request, Job):
                request.run()
                return RAN
            return runner.handle(str(request), fresh=False)
        except Exception as e:
            logger.error(f"AI action failed: {e}", exc_info=True)
            return FAILED

    # The run ended. Stopped by a message before it changed anything: that
    # message joins it, so it can correct or extend it. Stopped after a change,
    # or ended on its own before the stop landed: the message is its own
    # request (the runner's conversation memory gives it the context).
    def _after_run(self, runner, request, outcome: str) -> None:
        try:
            changed = isinstance(request, Job) or bool(runner.changed_anything())
        except Exception:
            changed = True      # can't tell: never do it twice
        request = str(request)
        with self._lock:
            interrupted, self._interrupted = self._interrupted, False
            replied, self._replied = self._replied, False
            self._current = None
            if not interrupted or not self._pending:
                return
            # A saved command (or a message that runs alone) is never joined.
            joined = outcome == CANCELLED and not changed and isinstance(self._pending[0], str)
            if joined:
                self._pending.insert(0, request)
            upcoming = str(self._take_preview())
        if outcome != CANCELLED:
            logger.info(f"AI action interrupted too late: \"{_short(request)}\" ended on its own ({outcome}); "
                        f"next, on its own: \"{_short(upcoming)}\"")
            return
        logger.info(f"AI action interrupted: stopped \"{_short(request)}\", "
                    f"{'it had already changed something' if changed else 'it had done nothing yet'}; "
                    f"next{' (joined)' if joined else ''}: \"{_short(upcoming)}\"")
        # Her own words, never yours repeated back; once only, when her
        # decision's reply already said what happens, nothing more.
        if replied:
            return
        if joined:
            self._say("I'm doing it again with your change.", 'cancelled')
        else:
            self._say("Part of it was already done, so I'm doing your new request on its own.", 'cancelled')

    # What runs next, as `_take` will take it, without taking it (under the lock).
    def _take_preview(self):
        if not isinstance(self._pending[0], str):
            return self._pending[0]
        cut = next((i for i, item in enumerate(self._pending) if not isinstance(item, str)), len(self._pending))
        return join_messages(self._pending[:cut])

    # Says, once, that a stopped request is still running after STOP_WAIT_S.
    def _watch_stop(self, run_id: int) -> None:
        def check():
            with self._lock:
                still = self._current is not None and self._run_id == run_id
            if still:
                logger.info(f"AI action: still stopping after {self._stop_wait_s:.0f} s (a model call or a step "
                            "is in progress); your new message waits for it")
                self._tell_working('Still stopping the last request…')
        try:
            timer = self._timer_factory(self._stop_wait_s, check)
            timer.daemon = True
            timer.start()
        except Exception as e:
            logger.debug(f"AI action: stop watch not started ({e})")

    # The chat's status line now ('' without a chat).
    def _chat_status(self) -> str:
        chat = self._chat()
        return str(getattr(chat, 'status', '') or '') if chat is not None else ''

    # One line of hers in the chat.
    def _say(self, text: str, kind: str = 'reply') -> None:
        chat = self._chat()
        if chat is not None:
            try:
                chat.koli(text, kind)
            except Exception as e:
                logger.debug(f"Agent chat line not shown: {e}")

    def _tell_working(self, text: str) -> None:
        chat = self._chat()
        if chat is not None:
            try:
                chat.working(text)
            except Exception as e:
                logger.debug(f"Agent chat status not shown: {e}")
