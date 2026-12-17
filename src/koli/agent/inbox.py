# agent/inbox.py
# What you say to the agent, one request at a time on a worker thread of its
# own, so the wake listener keeps hearing you while she works. A new message
# while a request runs stops it; when the stopped run had changed nothing yet,
# the new message joins it ("open sketch in chrome. no, in edge"), otherwise it
# is a request of its own. Design: docs/design/agent-chat.md.

import logging
import threading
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


def _short(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[:limit] + '…'


class Job:
    # One of your saved AI commands (or "undo last action") said while she
    # works: it runs on the inbox's thread too, after the stopped request,
    # alone and never joined with anything. `run()` does it.
    def __init__(self, label: str, run: Callable[[], object]):
        self.label = label
        self.run = run

    def __str__(self):
        return self.label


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
        self._pending: list = []               # said and not yet started, in order (text or a Job)
        self._current: Optional[str] = None    # the request running now
        self._run_id = 0                       # counts the requests started, for the stop watch
        self._interrupted = False              # a new message asked the current request to stop
        self._worker: Optional[threading.Thread] = None
        self._idle = threading.Event()
        self._idle.set()

    # ── From the state manager ──────────────────────────────────────────────

    # True from the moment a request is handed over until the last one ends.
    def busy(self) -> bool:
        with self._lock:
            return self._worker is not None

    # A request for the agent (text, or a Job). Runs now when nothing does;
    # otherwise the running request is asked to stop and this one waits for it.
    def submit(self, text) -> None:
        if not isinstance(text, Job):
            text = (text or '').strip()
            if not text:
                return
        stopping = None
        with self._lock:
            self._pending.append(text)
            if self._worker is None:
                self._idle.clear()
                self._worker = threading.Thread(target=self._work, daemon=True, name='agent-request')
                self._worker.start()
                return
            if self._current is not None and not self._interrupted:
                self._interrupted = True
                stopping = (self._current, self._run_id)
                # Under the lock: the worker clears Cancel under it too, so this
                # one can't be wiped by a request that is just starting.
                self._runner().cancel()
        if stopping is not None:
            logger.info("AI action: a new message came while she worked; stopping the current request")
            self._tell_working('Stopping, to take what you just said…')
            self._watch_stop(stopping[1])

    # "Stop", the chat's Close or the bubble's Cancel: the running request
    # stops and nothing waiting starts. True when there was anything to stop.
    def stop(self) -> bool:
        with self._lock:
            dropped, self._pending = len(self._pending), []
            running = self._current is not None
            self._interrupted = False
            if running:
                self._runner().cancel()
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

    # The next request out of the waiting list (under the lock).
    def _take(self):
        if isinstance(self._pending[0], Job):
            return self._pending.pop(0)
        cut = next((i for i, item in enumerate(self._pending) if isinstance(item, Job)), len(self._pending))
        messages, self._pending = self._pending[:cut], self._pending[cut:]
        return join_messages(messages)

    def _run(self, runner, request) -> str:
        try:
            if isinstance(request, Job):
                request.run()
                return RAN
            return runner.handle(request, fresh=False)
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
            self._current = None
            if not interrupted or not self._pending:
                return
            # A saved command next is never joined: it runs as you saved it.
            joined = outcome == CANCELLED and not changed and not isinstance(self._pending[0], Job)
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
        chat = self._chat()
        if chat is None:
            return
        if joined:
            chat.koli(f"Stopped: {request} · now: {upcoming}", 'cancelled')
        else:
            chat.koli(f"Stopped: {request} (some of it was already done) · now: {upcoming}", 'cancelled')

    # What runs next, as `_take` will take it, without taking it (under the lock).
    def _take_preview(self):
        if isinstance(self._pending[0], Job):
            return self._pending[0]
        cut = next((i for i, item in enumerate(self._pending) if isinstance(item, Job)), len(self._pending))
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

    def _tell_working(self, text: str) -> None:
        chat = self._chat()
        if chat is not None:
            try:
                chat.working(text)
            except Exception as e:
                logger.debug(f"Agent chat status not shown: {e}")
