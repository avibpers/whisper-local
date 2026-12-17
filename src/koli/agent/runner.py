# agent/runner.py
# One AI action, start to finish: the writer's script, the code check and
# rehearsal, the reviewer, the danger level, your approval when needed, the
# real run, the log, and the offer to keep a repeated plan as a command. A
# request that worked before runs its stored script with no AI call
# (agent/known.py), while its operations stay the same; a short one may be
# settled by the small local model alone (agent/reflex.py). The
# writer goes first, with the open windows' titles; the step-by-step loop
# (agent/app_steps.py) runs only when the writer hands an app over, a step in
# an app didn't happen, or the plan's end check fails. Every
# step tells the bubble what is happening (the 'agent' event). Runs on the
# agent inbox's thread (agent/inbox.py). A Cancel ends it at once: a model
# call is abandoned (cancellable()) and agent-desktop is killed mid-step.

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import actions, app_memory, app_steps, desktop, planner, policy, reflex, sandbox
from . import skills as skill_files
from .app_memory import AppMemory
from .known import RATING_KEYS, Known
from .approval import Approval
from .desktop import UNCONFIRMED
from .journal import REPEATS_TO_OFFER, Journal, signature
from .stopwatch import Stopwatch

logger = logging.getLogger(__name__)

APPROVE_TRIES = 2
CLICK_WAIT_S = 30.0
# How long the end check waits for a window title to come up (a page loading).
WINDOW_CHECK_SECONDS = 3.0
# A request this soon after an action may follow on from it ("call it
# Invoices" after "make a new folder"): the writer is told about it, and
# last() returns what it made.
FOLLOW_ON_S = 300.0

# Questions Koli may ask you in one request (the writer's, and "did you mean
# this folder?"): enough to settle it, never a conversation that won't end.
MAX_QUESTIONS = 2
YES = {'yes', 'yeah', 'yep', 'yup', 'sure', 'right', 'correct', 'exactly', 'ok', 'okay', 'that one', 'yes please',
       'כן', 'נכון', 'בדיוק', 'בטח', 'אוקיי', 'כן כן', 'כן בדיוק'}

# What handle() reports back.
RAN, NOT_UNDERSTOOD, FAILED, CANCELLED, NOTHING = 'ran', 'not_understood', 'failed', 'cancelled', 'nothing'
# A run's outcome in the history when Koli answered and changed nothing.
ANSWERED = 'answered'

# The conversation the writer sees: requests this recent, each answer cut to
# this many characters (a long translation needn't travel whole every time).
CONVERSATION_S = 1800.0
CONVERSATION_ANSWER_CHARS = 1500

# Words that point back at the conversation ("do that again", "send the
# same"): a script written for such a sentence held what was meant then, so
# it isn't kept when the writer saw earlier turns. "it" is left out on
# purpose: "tell it continue" names the window, not an earlier turn. A Hebrew
# word may carry ו, ש or ה in front ("ושוב", "שזה").
BACK_REFERENCES = frozenset({'that', 'this', 'again', 'same', 'those', 'these', 'last', 'previous', 'him', 'her',
                             'them', 'זה', 'זאת', 'שוב', 'אותו', 'אותה', 'אותם', 'האחרון', 'הקודם'})
HEBREW_PREFIXES = 'ושה'


# Whether the sentence points back at something said or done before.
def refers_back(sentence: str) -> bool:
    from ..utils import normalize_spoken
    for word in normalize_spoken(sentence or '').split():
        for cut in range(3):
            if word[cut:] in BACK_REFERENCES:
                return True
            if cut < len(word) and word[cut] not in HEBREW_PREFIXES:
                break
    return False


# Added to the plan's bubble when its end check failed and nothing more is tried.
UNCONFIRMED_PLAN = "I couldn't confirm it worked"

# A model call's error when you cancelled while it ran (cancellable() below),
# and how often the wait for its answer looks at the Cancel, in seconds.
STOPPED_BY_YOU = 'Stopped by you'
MODEL_STOP_POLL_S = 0.1
# While a new message is decided on (agent/inbox.py) she is paused: the
# decision may take this long at most, and a pause never outlasts PAUSE_LIMIT_S
# (if the decision never comes, she goes on).
DECIDE_LIMIT_S = 2.0
PAUSE_LIMIT_S = 10.0


# A model call you can stop: it runs on a thread of its own while the caller
# waits for its answer or your Cancel, whichever comes first. A model call
# can take 30-40 s, and a stop must not wait for it: on a Cancel the call is
# left to finish in the background (its answer is thrown away) and an error
# Result comes back at once. An answer that is already there wins over a
# Cancel set just after; an exception of the call is raised here.
# `pause()` blocks while she is paused: no call starts then, and an answer
# that comes meanwhile waits for the decision before it is used.
def cancellable(call: Callable[[], object], cancel: threading.Event, poll_s: float = MODEL_STOP_POLL_S,
                pause: Optional[Callable[[], None]] = None):
    from ..llm.types import Result
    if pause is not None:
        pause()
    if cancel.is_set():
        return Result(error=STOPPED_BY_YOU)
    box: dict = {}
    finished = threading.Event()

    def work():
        try:
            box['result'] = call()
        except BaseException as e:      # handed to the caller below
            box['error'] = e
        finally:
            finished.set()

    threading.Thread(target=work, daemon=True, name='agent-model-call').start()
    while not finished.wait(poll_s):
        if cancel.is_set():
            logger.info("AI action: you cancelled during a model call; it ends in the background, its answer unused")
            return Result(error=STOPPED_BY_YOU)
    if pause is not None:
        pause()
    if 'error' in box:
        raise box['error']
    return box['result']


# The answer of `call`, or None when it takes longer than `seconds` (it is
# left to end in the background) or raises.
def within(call: Callable[[], object], seconds: float):
    box: dict = {}
    finished = threading.Event()

    def work():
        try:
            box['result'] = call()
        except Exception as e:
            box['error'] = e
        finally:
            finished.set()

    threading.Thread(target=work, daemon=True, name='agent-decision').start()
    if not finished.wait(seconds) or 'error' in box:
        if 'error' in box:
            logger.info(f"AI action: the decision model failed ({box['error']})")
        return None
    return box['result']

# The phases that end a request: each carries the speed it ran at ('reflex',
# 'plan' or 'explore') for the chat to show.
FINAL_PHASES = ('done', 'failed', 'not_understood', 'nothing', 'undone', 'cancelled', 'needs_password', 'offer_save')


# Whether a spoken answer is a yes ("Yes.", "yeah, that one", "כן").
def is_yes(answer: str) -> bool:
    from ..utils import normalize_spoken
    words = normalize_spoken(answer or '')
    return words in YES or (words.split()[:1] or [''])[0] in YES and not words.startswith(('yes but', 'כן אבל'))


class AgentRunner:
    # `complete(feature, messages, json=True)` → llm.Result; `publish(payload)`
    # sends an 'agent' event; `commands()` → your fixed command phrases;
    # `run_fixed(phrase)` runs one of them; `has_fixed(phrase)` says whether a
    # phrase names one ("Desk2" names "Desk{n}"; by default only the exact
    # phrase); `enabled()` reads the setting;
    # `hear(stop)` listens for your answer to a question → text or None;
    # `reflex_model()` → the small local model for reflexes ('' = off), which
    # `complete('reflex', messages, json=True, fallbacks=False, options=…)` reaches.
    # `warm_model(spec, options)` loads a local model ahead of its first use (llm.warm).
    def __init__(self, complete: Callable, publish: Callable[[dict], None], approval: Approval,
                 backend: actions.Backend = None, journal: Journal = None, folders: policy.Folders = None,
                 commands: Callable[[], List[str]] = lambda: [], run_fixed: Callable[[str], bool] = lambda p: False,
                 has_fixed: Optional[Callable[[str], bool]] = None,
                 enabled: Callable[[], bool] = lambda: True, hear: Callable = None,
                 memory: AppMemory = None, web_search: Callable[[], bool] = lambda: False, known: Known = None,
                 skills: Optional[list] = None, reflex_model: Callable[[], str] = lambda: '',
                 warm_model: Optional[Callable[[str, dict], None]] = None):
        self.hear = hear
        self.reflex_model = reflex_model
        self.warm_model = warm_model
        self._preparation: Optional[threading.Thread] = None   # the wake word's get-ready work, while it runs
        self.has_fixed = has_fixed or (lambda phrase: phrase in self.commands())
        self._questions = 0
        self.complete = complete
        self.publish = publish
        self.approval = approval
        self.backend = backend or actions.Backend()
        self.journal = journal or Journal()
        self.memory = memory or AppMemory()
        # Requests rated once, beside the history (<data>/agent/known.json).
        self.known = known or Known(self.journal.folder)
        # How each app works (agent/skills.py): the shipped ones and yours in <data>/agent/skills/.
        self.skills = skills if skills is not None else skill_files.load(own=Path(self.journal.folder) / 'skills')
        self.folders = folders or policy.Folders.from_platform()
        self.commands = commands
        self.run_fixed = run_fixed
        self.enabled = enabled
        self.web_search = web_search
        self._cancel = threading.Event()
        # agent-desktop calls see the Cancel too: a drawing stops mid-line.
        self.backend.stop_event = self._cancel
        # Set while she may go on; cleared while a new message is decided on
        # (pause()). agent-desktop calls wait on it too (a drawing between batches).
        self._go = threading.Event()
        self._go.set()
        self.backend.pause_gate = self._wait_if_paused
        self._sentence = ''                 # the request running now
        self._request_started = 0.0         # when it started (time.time()), for undo_request()
        self._click = threading.Event()
        self.busy = False
        self.watch = Stopwatch()
        self.speed = 'plan'
        self._replayed = None     # (ops, results) of the last plan's real run
        self._held = None         # its closing bubble, until the router says it
        self._rated = None        # {'fingerprint', 'ratings', 'ok'} of the last plan's run, for the store
        self._settled = False     # the last plan's run ended it: its check held, nothing went on to Explore
        # What this request ran, to tell whether it changed anything: (ops,
        # results) of each replayed plan and each step-by-step loop, read
        # whenever asked (a loop's lists grow as it goes, cancelled or not).
        self._did: list = []
        # True while she waits for your answer, your password or your click:
        # the wake listener keeps what you say then out of the conversation,
        # so it is never taken for a new message that would stop her.
        self.waiting_for_you = False

    # A new stopwatch and the default speed for the request that starts now.
    # `speed` is set by whichever path finishes it: 'plan' (the writer's script
    # or answer), 'explore' (step by step in an app), 'reflex' (a known
    # request again, or the small local model's calls).
    def _start_watch(self):
        self.watch = Stopwatch()
        self.speed = 'plan'

    # Calls `self.complete`, passing `web=True` when requested and supported by
    # the callback (test fakes often accept only `(feature, messages, json=)`).
    def _complete(self, feature: str, messages: list, json: bool = True, web: bool = False):
        with self.watch.stage('ai'):
            if web:
                try:
                    return self._ask_model(feature, messages, json=json, web=True)
                except TypeError:
                    pass
            return self._ask_model(feature, messages, json=json)

    # Every model call of a request (the writer, the reviewer, the reflex, each
    # round in an app) goes through here, so a Cancel never waits for one.
    # `self.complete` is read at each call (tests swap it).
    def _ask_model(self, *args, **kwargs):
        return cancellable(lambda: self.complete(*args, **kwargs), self._cancel, pause=self._wait_if_paused)

    # ── From the bubble ──

    def cancel(self):
        self._cancel.set()

    # Forgets an old Cancel before a request starts. The agent inbox clears it
    # under its own lock when it takes a request, so a message that arrives
    # just then still stops that request (agent/inbox.py).
    def clear_cancel(self):
        self._cancel.clear()
        self._go.set()

    # ── A new message while she works (agent/inbox.py decides) ──

    # She holds still: no step, model call or agent-desktop call starts until
    # resume() or a Cancel. What already runs finishes.
    def pause(self):
        self._go.clear()

    def resume(self):
        self._go.set()

    # Every step, model call and agent-desktop call passes here first.
    def _wait_if_paused(self):
        if self._go.is_set():
            return
        deadline = time.monotonic() + PAUSE_LIMIT_S
        while not self._go.wait(0.05):
            if self._cancel.is_set():
                return
            if time.monotonic() >= deadline:
                logger.info(f"AI action: no decision on your new message after {PAUSE_LIMIT_S:.0f} s; she goes on")
                self._go.set()
                return

    # Whether a new message can be decided on by the small model (it is set).
    def can_decide(self) -> bool:
        return bool(str(self.reflex_model() or '').strip())

    # What the small model makes of `message`, said while this request runs:
    # {'decision', 'task', 'reply'} (agent/reflex.py), or None when the model
    # is off, slower than DECIDE_LIMIT_S, or its answer can't be read.
    def decide(self, message: str) -> Optional[dict]:
        if not self.can_decide():
            return None
        prompt = reflex.decide_messages(self._sentence, self.done_so_far(), message)
        result = within(lambda: self.complete('reflex', prompt, json=True, fallbacks=False,
                                              options=reflex.OLLAMA_OPTIONS), DECIDE_LIMIT_S)
        if result is None or not getattr(result, 'ok', False):
            return None
        return reflex.parse_decision(result.text, message)

    # What the running request has done so far, as short past-tense lines.
    def done_so_far(self) -> List[str]:
        lines: List[str] = []
        for item in list(self._did):
            ops, results = (item.ops, item.results) if hasattr(item, 'ops') else item
            lines += actions.describe([op for op, r in zip(list(ops), list(results)) if r['status'] == 'done'],
                                      limit=20, past=True)
        return lines

    # Whether anything the running request did so far can be undone.
    def can_undo_request(self) -> bool:
        for item in list(self._did):
            results = item.results if hasattr(item, 'ops') else item[1]
            if any(r.get('undo') and r['status'] == 'done' for r in list(results)):
                return True
        return False

    # Undoes what the last request did (its runs in the history since it
    # started). False, with nothing said, when none of it can be undone.
    def undo_request(self) -> bool:
        runs = [r for r in self.journal.runs() if r.get('at', 0) >= self._request_started and not r.get('undone')
                and any(x.get('undo') and x.get('status') == 'done' for x in r.get('results') or [])]
        if not runs:
            return False
        for run in reversed(runs):
            self.undo(run['id'])
        return True

    # Whether the request running now (or just ended) wrote, sent or changed
    # something a second run could do again; bringing up a window or opening
    # an address doesn't count (_changed_something). The inbox reads it to
    # decide whether a new message joins the stopped request.
    def changed_anything(self) -> bool:
        for item in list(self._did):
            ops, results = (item.ops, item.results) if hasattr(item, 'ops') else item
            if self._changed_something(list(ops), list(results)):
                return True
        return False

    def approve_click(self):
        self._click.set()

    # ── Ready at the wake word ──

    # "Hey Koli" was heard and a request follows in seconds: read the windows
    # now and make sure the reflex model is loaded (a cold one costs ~10 s and
    # makes the first reflex time out). Returns at once; never raises; does
    # nothing while a request runs or the last preparation is still going.
    def prepare(self) -> None:
        try:
            if self.busy or (self._preparation is not None and self._preparation.is_alive()):
                return
            self._preparation = threading.Thread(target=self._prepare, daemon=True, name='agent-prepare')
            self._preparation.start()
        except Exception as e:
            logger.info(f"AI action: couldn't get ready ({e})")

    # The work of `prepare`, each part on its own so one failing leaves the other.
    def _prepare(self) -> None:
        try:
            self.backend.world.prepare()
        except Exception as e:
            logger.info(f"AI action: couldn't read the windows ahead ({e})")
        try:
            model = str(self.reflex_model() or '').strip()
            if model and self.warm_model is not None:
                self.warm_model(model, reflex.OLLAMA_OPTIONS)
        except Exception as e:
            logger.info(f"AI action: couldn't load the reflex model ahead ({e})")

    # ── A spoken request ──

    # `fresh=False`: the caller (agent/inbox.py) already cleared Cancel, and a
    # Cancel set since then must stop this request.
    def handle(self, sentence: str, fresh: bool = True) -> str:
        if fresh:
            self._cancel.clear()
        self._did = []
        self._sentence, self._request_started = sentence, time.time()
        self._start_watch()
        self.busy = True
        try:
            return self._handle(sentence)
        except Exception as e:
            logger.error(f"AI action failed: {e}", exc_info=True)
            self._say('failed', f"That didn't work: {e}")
            return FAILED
        finally:
            self.busy = False
            logger.info(self.watch.line(self.speed))

    # The writer may ask you something first ("Only today's pictures, or
    # all of them?"); your answer goes back to it with the request. The
    # rehearsal may ask too, about a folder name it didn't find. At most
    # MAX_QUESTIONS in one request. The writer's one plan runs first, seeing
    # the open windows; Explore (the step-by-step loop) takes over only when
    # the plan hands an app over, a step in an app didn't happen, or the
    # plan's end check fails. A request that worked before (agent/known.py)
    # runs its stored script first, with no writer; then the small local
    # model may settle a short request alone (agent/reflex.py).
    def _handle(self, sentence: str) -> str:
        self._questions = 0
        self._say('thinking', 'Thinking…', heard=sentence)
        previous = self._previous()
        conversation: List[tuple] = []
        other_apps = self.backend.desktop_missing() or 'available'
        stored = self.known.get(sentence)
        if stored:
            outcome = self._run_known(sentence, stored, other_apps)
            if outcome is not None:
                return outcome
        windows = self._window_lines()
        if str(self.reflex_model() or '').strip():
            outcome = self._run_reflex(sentence, windows, other_apps)
            if outcome is not None:
                return outcome
            if self._cancel.is_set():
                return self._cancelled()
        open_apps = self._open_apps() if other_apps == 'available' else []
        recent = self._recent()
        searched = False        # the writer's model really searched the web, in any round
        while True:
            started = time.monotonic()
            can_web = bool(self.web_search())
            result = self._complete('commands', planner.writer_messages(
                sentence, self._folder_names(), self.commands(), recent,
                previous=self._brief(*previous) if previous else None, conversation=conversation,
                other_apps=other_apps, open_apps=open_apps, web_search=can_web, windows=windows,
                skills=skill_files.for_request(self.skills, sentence, skill_files.front_program(self.backend.world), [])),
                json=True, web=can_web)
            if self._cancel.is_set():
                return self._cancelled()
            if not result.ok:
                self._say('failed', result.error or 'The AI model gave no answer')
                return FAILED
            # A model that can't tell whether it searched counts as having searched.
            did_search = getattr(result, 'searched', None)
            searched = searched or (can_web if did_search is None else bool(did_search))
            plan = planner.parse_plan(result.text)
            logger.info(f"AI action: plan written in {time.monotonic() - started:.1f}s")
            if plan and plan['question'] and not plan['understood']:
                if self._questions >= MAX_QUESTIONS:
                    plan['reply'] = plan['reply'] or f"I still don't know: {plan['question']}"
                else:
                    answer = self._ask(plan['question'])
                    if answer is None:
                        return CANCELLED
                    conversation.append((plan['question'], answer))
                    continue
            handed = plan['app'] if plan and other_apps == 'available' else ''
            if plan and plan['understood'] and plan['answer'] and not plan['script'].strip() and not handed:
                # A question or conversation: the model's own answer.
                self._say('done', plan['answer'], heard=sentence, reply=True)
                self.journal.add({'sentence': sentence, 'summary': plan['answer'], 'answer': plan['answer'],
                                  'lines': [], 'results': [], 'outcome': ANSWERED})
                return RAN
            if not plan or not plan['understood'] or not (plan['script'].strip() or handed):
                # The model's own words when it gave any ("I can turn the volume
                # up, but not by exactly 20%"): Koli talking to you. "Sorry, I
                # didn't understand" only when it said nothing.
                # Kept in the history too ("couldn't do" in Activity), so what the
                # AI can't do yet is there to fix.
                reply = (plan or {}).get('reply') or ''
                self._say('not_understood', reply or "Sorry, I didn't understand", heard=sentence, reply=bool(reply))
                self.journal.add({'sentence': sentence, 'summary': reply, 'lines': [], 'results': [],
                                  'outcome': NOT_UNDERSTOOD})
                return NOT_UNDERSTOOD
            if not plan['script'].strip():
                # Handed straight to an open app: the rest step by step.
                return self._explore_handed(sentence, handed)
            outcome = self._run_script(plan['script'], sentence, plan.get('summary') or '',
                                       plan.get('command_name') or '', review=True, previous=previous,
                                       conversation=conversation, hold_final=True)
            if isinstance(outcome, tuple):
                # A folder question answered with something other than yes
                # ("no, the Pictures one"): the writer hears it and tries again.
                conversation.append(outcome)
                continue
            outcome = self._after_plan(sentence, plan, handed, outcome, other_apps)
            # Kept only when the script stands on the sentence alone: not
            # written from a web search, from earlier turns the sentence points
            # back at, on the action before it or from your answers; those
            # held what was true then.
            if not (handed or (recent and refers_back(sentence)) or previous or conversation or searched):
                self._keep(sentence, plan['script'], plan.get('check') or {})
            return outcome

    # The stored script of a request that worked before, with its ratings:
    # no AI call while its operations are the same. None when it no longer
    # fits (its window is gone, nothing to do): forgotten, nothing was done,
    # and the writer takes the request. A run that fails, skips a step or
    # fails its check is forgotten; the writer never runs after it.
    def _run_known(self, sentence: str, stored: dict, other_apps: str) -> Optional[str]:
        self.speed = 'reflex'
        # The windows as they are now: a picture a moment old could bring up
        # a window that has closed, or miss the one that replaced it.
        try:
            self.backend.world.refresh()
        except Exception as e:
            logger.info(f"AI action: the windows couldn't be read again ({e})")
        outcome = self._run_script(stored.get('script') or '', sentence, '', '', review=True, hold_final=True,
                                   known=stored, quiet=True)
        if outcome is None:
            logger.info("AI action: the request known before no longer fits; the writer takes it")
            self.known.forget(sentence)
            self.speed = 'plan'
            return None
        if self._replayed is None:
            return outcome          # refused or cancelled: nothing ran, the entry stays
        if outcome == CANCELLED:
            return outcome          # you stopped it: no sign it doesn't work any more
        check = stored.get('check') if isinstance(stored.get('check'), dict) else {}
        outcome = self._after_plan(sentence, {'check': check}, '', outcome, other_apps)
        if not self._keep(sentence, stored.get('script') or '', check):
            logger.info("AI action: the request known before didn't work this time; forgotten")
            self.known.forget(sentence)
        return outcome

    # The small local model's calls for a short request, run with no writer
    # and no reviewer. None hands the request to the writer, with nothing
    # said and nothing run: a request the model couldn't settle (long, or
    # naming no open window, desktop, address or recipe: not even asked),
    # the model unsure, unreachable or slow, an answer that doesn't parse,
    # calls that only bring things up but leave words of the request undone,
    # no such window or two alike, or anything the reviewer would look at or
    # the password would guard.
    def _run_reflex(self, sentence: str, windows: List[str], other_apps: str) -> Optional[str]:
        started = time.monotonic()
        # Recipes with a blank only where apps can be worked in at all; a
        # few short lines, as the small model's context is small.
        recipes = []
        for recipe in self.memory.slotted() if other_apps == 'available' else []:
            recipe['line'] = f"{recipe['id']}: {recipe['app']} · {recipe['pattern']}"
            if len(recipe['line']) <= reflex.MAX_RECIPE_CHARS:
                recipes.append(recipe)
        recipes = recipes[:reflex.MAX_RECIPES]
        lines = [recipe['line'] for recipe in recipes]
        fits_recipe = lambda said: any(app_memory.values_from_pattern(recipe['pattern'], said) for recipe in recipes)
        if not reflex.worth_asking(sentence, windows, fits_recipe):
            logger.info("AI action: no reflex for this request (long, or no window, desktop, address or recipe in it)")
            return None
        try:
            with self.watch.stage('route'):
                result = self._ask_model('reflex', reflex.messages(sentence, windows, lines), json=True,
                                         fallbacks=False, options=reflex.OLLAMA_OPTIONS)
        except Exception as e:
            logger.info(f"AI action: the reflex model failed ({e}); the writer takes it")
            return None
        calls = reflex.parse(result.text) if result.ok and not self._cancel.is_set() else None
        logger.info(f"AI action: reflex answered in {time.monotonic() - started:.1f}s: "
                    f"{len(calls) if calls else 'no'} call(s)")
        if not calls:
            return None
        if any(call['do'] == 'recipe' for call in calls):
            return self._run_recipe(sentence, calls, recipes)
        if not any(call['do'] in ('write', 'send') for call in calls) and not policy.routing_only(calls, sentence):
            # Only window, desktop or address calls, on the model's word: the
            # request must say nothing more than they do.
            logger.info("AI action: the reflex only brings things up, but the request says more; the writer takes it")
            return None
        self.speed = 'reflex'
        outcome = self._run_script(reflex.to_script(calls), sentence, '', '', review=False, hold_final=True,
                                   hand_over=True)
        if outcome is None:
            logger.info("AI action: the reflex doesn't fit or would ask; the writer takes it")
            self.speed = 'plan'
            return None
        return self._after_plan(sentence, {'check': {}}, '', outcome, other_apps)

    # A recipe with a blank (agent/app_memory.py) the small model chose, run
    # with the person's own words in the blank: the steps that worked in the
    # app, no writer. The model only picks the recipe; the values are read off
    # the sentence, which must have the recipe's exact shape. None (the writer
    # takes it, nothing was done) when the model chose it with other calls,
    # one it wasn't shown, the sentence doesn't have its shape, a step wants a
    # blank the pattern lacks, or the app isn't open.
    def _run_recipe(self, sentence: str, calls: List[dict], recipes: List[dict]) -> Optional[str]:
        call = calls[0]
        listed = next((recipe for recipe in recipes if recipe['id'] == call['id']), None) if len(calls) == 1 else None
        entry = self.memory.slot_entry(listed['id'], listed['pattern'], listed['app']) if listed else None
        values = app_memory.values_from_pattern(entry['slots']['pattern'], sentence) if entry else None
        if values is None or len(values) != app_memory.slot_count(entry):
            logger.info("AI action: the recipe doesn't fit the request; the writer takes it")
            return None
        try:
            steps = app_memory.fill(entry, values)
        except ValueError as e:
            logger.info(f"AI action: the recipe's steps don't fit its pattern ({e}); the writer takes it")
            return None
        app = desktop.wait_for_app(self.backend.desktop, entry['app'], seconds=0.0)
        if app is None:
            return None
        return self._in_app_recipe(sentence, app, steps)

    # The filled steps of a recipe replayed in `app` (agent/app_steps.py), each
    # through the loop's own gate: front-window check, danger list, password.
    # A replay that doesn't complete goes to the writer (None) only when it
    # changed nothing; after a change it ends here, never redone (Ruling 16).
    def _in_app_recipe(self, sentence: str, app: str, steps: List[dict]) -> Optional[str]:
        loop = app_steps.AppSteps(self._ask_model, self.backend, self.memory, self._say, self._approved, self._cancel,
                                  pictures=self.backend.pictures_enabled, watch=self.watch, skills=self.skills,
                                  pause=self._wait_if_paused)
        self._did.append(loop)
        self.speed = 'reflex'
        ended = loop.run_recipe(sentence, app, steps)
        if ended is None:
            if not self._changed_something(loop.ops, loop.results):
                logger.info("AI action: the recipe didn't happen and changed nothing; the writer takes it")
                self.speed = 'plan'
                return None
            logger.info("AI action: the recipe stopped after a change; not tried again")
            ended = loop.end_unfinished("I couldn't finish it, so I stopped there")
        return self._finish_in_app(sentence, app, ended)

    # Stores the plan just run (agent/known.py) when it worked: every step
    # done and confirmed, its check held, the reviewer agreed or wasn't
    # needed, no question asked, at least one operation. True when stored.
    def _keep(self, sentence: str, script: str, check: dict) -> bool:
        rated = self._rated or {}
        if self._replayed is None or not self._settled or not rated.get('ok') or self._questions:
            return False
        ops, results = self._replayed
        if not ops or any(r['status'] != 'done' or r.get('detail') == UNCONFIRMED for r in results):
            return False
        self.known.add(sentence, script, check, rated['fingerprint'], rated['ratings'])
        return True

    # After the plan ran: Explore when the plan handed an app over (its script
    # opened it), a step in an app ended skipped or failed, or the end check
    # fails; else the plan's own bubble ends the request.
    def _after_plan(self, sentence: str, plan: dict, handed: str, outcome: str, other_apps: str) -> str:
        if self._replayed is None or outcome == CANCELLED:
            return outcome          # nothing ran (refused, cancelled, only an answer), or you stopped it: already said
        ops, results = self._replayed
        if handed:
            if outcome != RAN:
                self._say_held()
                return outcome
            if self._changed_something(ops, results, only=('paste', 'send')):
                # Text was written or sent: the loop could do it again.
                logger.info("AI action: the plan wrote or sent text; no Explore after it")
                self._say_held(unconfirmed=True)
                return outcome
            return self._explore_handed(sentence, handed, opened=True, done=self._done_lines(ops, results))
        if other_apps != 'available':
            # No look into apps (agent-desktop off or missing): no check, no Explore.
            self._settled = outcome == RAN and not plan.get('check')
            self._say_held()
            return outcome
        missed = next((op for op, r in zip(ops, results)
                       if op['op'] == 'ui' and r['status'] in ('skipped', 'failed')), None)
        if missed is None:
            if outcome != RAN:
                self._say_held()
                return outcome
            checked = self._check(plan.get('check') or {})
            if checked is None:
                # The check couldn't be made (the front window unknown, the
                # app unreadable): no Explore on a guess.
                logger.info("AI action: the plan's check couldn't be made")
                self._say_held(unconfirmed=True)
                return outcome
            if checked:
                self._settled = True
                self._say_held()
                return outcome
        if self._changed_something(ops, results):
            # Something was written, sent or changed: looking again could do
            # it twice. What the plan did stands, unconfirmed.
            logger.info("AI action: the plan changed something and couldn't be confirmed; no Explore")
            self._say_held(unconfirmed=True)
            return outcome
        # Where to go on looking: the app of the step that didn't happen, the
        # check's app, else the program of the window the plan brought up.
        window_op = next((op for op in reversed(ops) if op['op'] == 'window'), None)
        app = ((missed or {}).get('app') or (plan.get('check') or {}).get('app')
               or (window_op or {}).get('exe') or '')
        from . import desktop
        if not app or desktop.wait_for_app(self.backend.desktop, app, seconds=0.0) is None:
            # Nothing to look in: what the plan did is the answer.
            logger.info(f"AI action: the plan's check failed and {app or 'no app'} can't be looked in")
            self._say_held(unconfirmed=True)
            return outcome
        explored = self._in_app(sentence, app, done=self._done_lines(ops, results), whole_request=False)
        if explored == app_steps.NOT_HERE:
            self._say_held(unconfirmed=True)
            return outcome
        return explored

    # The writer handed the request to `app`: the loop does it.
    def _explore_handed(self, sentence: str, app: str, opened: bool = False, done: List[str] = ()) -> str:
        outcome = self._in_app(sentence, app, opened=opened, done=done)
        if outcome == app_steps.NOT_HERE:
            self._say('not_understood', f"I couldn't tell what to do in {app}", heard=sentence)
            return NOT_UNDERSTOOD
        return outcome

    # Steps that change nothing a second run could double: bringing up a
    # window, opening, going to a desktop, the clipboard; a step in an app
    # only when the reviewer rated it read (a switch pressed twice is undone).
    QUIET_OPS = ('window', 'open', 'open_app', 'desktop', 'copy_text')
    # Presses the code rated read with no reviewer (policy.harmless): "Play"
    # pressed twice is paused again, so they count as having changed something.
    PRESSES = ('click', 'expand', 'collapse')

    # Whether a step of the plan that writes, sends or changes something ran
    # or may have: a 'failed' step can have landed (a click that timed out),
    # only a 'skipped' one surely did nothing. `only`: just these kinds of op.
    @classmethod
    def _changed_something(cls, ops: list, results: list, only: tuple = ()) -> bool:
        for op, result in zip(ops, results):
            if result['status'] == 'skipped' or op['op'] in cls.QUIET_OPS:
                continue
            if only and op['op'] not in only:
                continue
            if op['op'] == 'ui' and op.get('risk') == 'read' \
                    and not (op.get('action') in cls.PRESSES and op.get('harmless')):
                continue
            return True
        return False

    # What the plan's run really did, as done lines for the loop's trail.
    @staticmethod
    def _done_lines(ops: list, results: list) -> List[str]:
        return actions.describe([op for op, r in zip(ops, results) if r['status'] == 'done'], limit=100, past=True)

    # Whether what the plan said should be true is: True, False, or None when
    # it can't be told. `window`: every word starts a word of the front
    # window's title ("Sketch" in "Sketchpad"), or the words are its program
    # ("spotify" for Spotify.exe); `text`: it shows in the app within 3 s.
    # No check is a pass.
    # Whether the front window is the one `wanted` names: its title words
    # start with the wanted words, or its program is named so. None when the
    # windows can't be read.
    def _front_window_is(self, wanted_name: str) -> Optional[bool]:
        from ..utils import normalize_spoken
        try:
            self.backend.world.refresh()
            front = next((w for w in self.backend.world.snapshot()['windows'] if w.get('front')), None)
        except Exception as e:
            logger.info(f"AI action: the windows couldn't be read for the check ({e})")
            return None
        if front is None:
            return None
        wanted = normalize_spoken(wanted_name).split()
        title = normalize_spoken(front.get('title') or '').split()
        exe = str(front.get('exe') or '')
        program = normalize_spoken(exe[:-4] if exe.lower().endswith('.exe') else exe).replace(' ', '')
        return (all(any(word.startswith(w) for word in title) for w in wanted)
                or (bool(wanted) and ''.join(wanted) == program))

    def _check(self, check: dict) -> Optional[bool]:
        if not check:
            return True
        from ..utils import normalize_spoken
        from .desktop import error_of
        with self.watch.stage('check'):
            if check.get('window'):
                # A page just opened takes a moment to put its title up: look
                # again for up to three seconds, as the text check waits.
                deadline = time.monotonic() + WINDOW_CHECK_SECONDS
                while True:
                    matched = self._front_window_is(check['window'])
                    if matched is not False or time.monotonic() >= deadline or self._cancel.is_set():
                        return matched
                    time.sleep(0.25)
            if check.get('text') and check.get('app'):
                try:
                    envelope = self.backend.desktop(['wait', '--text', check['text'], '--app', check['app'],
                                                     '--timeout', '3000'])
                except Exception as e:
                    logger.info(f"AI action: the check couldn't ask the app ({e})")
                    return None
                if envelope.get('ok'):
                    return True
                return False if error_of(envelope).get('code') == 'TIMEOUT' else None
        return True

    # A saved AI command: the same checks, no writer. Its ratings are kept by
    # its phrase (agent/known.py), so it is rated once too; the script you
    # saved is the one rehearsed every time.
    def run_saved(self, script: str, phrase: str) -> str:
        self._cancel.clear()
        self._did = []
        self._sentence, self._request_started = phrase, time.time()
        self._questions = 0
        self._start_watch()
        self.busy = True
        try:
            stored = self.known.get(phrase)
            outcome = self._run_script(script, phrase, '', phrase, review=False, saved=True, known=stored)
            if isinstance(outcome, tuple):      # no writer to hear a different answer
                return self._cancelled()
            if self._replayed is not None:
                self._settled = outcome == RAN  # no end check: the run itself
                if not self._keep(phrase, script, {}) and stored:
                    self.known.forget(phrase)
            return outcome
        except Exception as e:
            logger.error(f"Saved AI command failed: {e}", exc_info=True)
            self._say('failed', f"That didn't work: {e}")
            return FAILED
        finally:
            self.busy = False
            logger.info(self.watch.line(self.speed))

    # The script rehearsed. When it got nowhere because a folder name wasn't
    # found and a real one is close ("API" for "avi"), Koli asks; a yes
    # rehearses again with that name. Returns the recorder, an outcome when
    # it ends here, or (question, answer) for the writer when you answered
    # something else.
    # `sentence`: what you said, so your own words written and sent are told
    # from the AI's (policy.own_words). `quiet`: a stored script (agent/
    # known.py) that doesn't fit any more returns None, saying and asking nothing.
    def _rehearse(self, script: str, previous: Optional[tuple], sentence: str = '', quiet: bool = False):
        aliases = {}
        while True:
            recorder = actions.Recorder(self.backend, command_exists=self.has_fixed,
                                        previous=previous[1] if previous else (), aliases=aliases,
                                        sentence=sentence)
            error = None
            try:
                sandbox.rehearse(script, recorder)
            except sandbox.ScriptRejected as e:
                logger.warning(f"AI action: script rejected ({e})")
                if quiet:
                    return None
                self._say('failed', "I couldn't do that safely", detail=str(e))
                return FAILED
            except actions.ActionError as e:
                error = e
            if self._cancel.is_set():
                # Stopped while it looked into an app: nothing ran, and a stored
                # script isn't forgotten for it.
                return self._cancelled()
            stuck = error is not None or not recorder.ops
            if quiet:
                return None if stuck else recorder
            miss = next((m for m in recorder.missing if m['name'].lower() not in aliases), None) if stuck else None
            if miss and self._questions < MAX_QUESTIONS:
                question = (f"There's no folder “{miss['name']}” in {actions._short(miss['where'])}. "
                            f"Did you mean “{miss['closest']}”?")
                answer = self._ask(question)
                if answer is None:
                    return CANCELLED
                if is_yes(answer):
                    aliases[miss['name'].lower()] = miss['closest']
                    continue
                return question, answer
            if error is not None:
                self._say('failed', str(error))
                return FAILED
            return recorder

    # `previous`: (run, places) of the action this one may follow on from;
    # `conversation`: the questions asked and your answers, for the history.
    # `hold_final`: the closing bubble is kept (`_held`) for the router, which
    # says it only when Explore doesn't take over. `known`: the stored entry
    # (agent/known.py) whose ratings stand in for the reviewer when the
    # operations' fingerprint is the same; `quiet`: a stored script that no
    # longer fits returns None and says nothing. `hand_over` (a reflex): also
    # None, before anything is said or run, when it does nothing or when the
    # reviewer or the password would be needed, so the writer takes it.
    def _run_script(self, script: str, sentence: str, summary: str, name: str, review: bool, saved: bool = False,
                    previous: Optional[tuple] = None, conversation: Optional[list] = None, hold_final: bool = False,
                    known: Optional[dict] = None, quiet: bool = False, hand_over: bool = False):
        self._replayed, self._held, self._rated, self._settled = None, None, None, False
        recorder = self._rehearse(script, previous, sentence, quiet=quiet or hand_over)
        if not isinstance(recorder, actions.Recorder):
            return recorder
        ops, said, notes = recorder.ops, recorder.said, recorder.notes
        logger.info(f"AI action: rehearsal gave {len(ops)} operation(s), {len(notes)} note(s)")
        if hand_over and (not ops or said or notes):
            return None
        if not ops:
            # The script's say() is written before anything runs, so it may
            # claim what didn't happen ("Created New folder" for one that was
            # already there): what Koli found comes first.
            if notes:
                self._say('nothing', f"Nothing to do: {notes[0]}", lines=notes)
                return NOTHING
            if said:
                # An answer may come a line at a time ("which apps are open?").
                text = said[-1] if len(said) == 1 else ', '.join(said[:20]) + (' …' if len(said) > 20 else '')
                self._say('done', text, lines=[])
                # Kept, so a follow-up ("and in Hebrew?") knows what was said.
                self.journal.add({'sentence': sentence, 'script': script, 'summary': text, 'answer': text,
                                  'lines': [], 'results': [], 'outcome': ANSWERED})
                return RAN
            self._say('nothing', 'Nothing to do: nothing matched')
            return NOTHING
        lines = actions.describe(ops)
        # It used last(): one action with the previous one, for Undo.
        follows = previous[0]['id'] if previous and any(t[0] == 'last' for t in recorder.trace) else None
        mismatch = ''
        # A seen control with a harmless action and no danger word is rated
        # read by the code (policy.harmless): no reviewer for it.
        # Marked `harmless`, so the reviewer is shown it as checked.
        for op in ops:
            if op['op'] == 'ui' and policy.harmless(op, sentence):
                op.update(risk='read', harmless=True)
        # System commands and the other steps in apps: the reviewer rates each.
        # A write() of text that isn't your own words into a named window is
        # rated like typing in an app (policy.reviewed_write).
        commands = [op for op in ops if (op['op'] in ('system', 'ui') or policy.reviewed_write(op))
                    and not policy.harmless(op, sentence)]
        reviewed = [op for op in ops if not policy.harmless(op, sentence)]
        # An address whose site you didn't name, or whose query holds words
        # you didn't say, is reviewed like a change.
        unnamed_address = any(op['op'] == 'open' and op.get('url') for op in reviewed)
        if hand_over and (commands or unnamed_address or policy.changes_anything(reviewed)
                          or policy.level(ops, self.folders)[0] == policy.PASSWORD):
            # What a plan would have the reviewer check (the writer's road
            # reviews it) or the password guard: never settled by a reflex.
            return None
        fingerprint = policy.fingerprint(ops)
        self._rated = {'fingerprint': fingerprint, 'ratings': [], 'ok': True}
        stored = (known or {}).get('ratings')
        if known and known.get('fingerprint') == fingerprint and isinstance(stored, list) \
                and len(stored) == len(commands):
            # Rated once: the same operations as when it worked, so the
            # reviewer's ratings then stand. The policy still weighs them below.
            for op, rating in zip(commands, stored):
                op.update({k: v for k, v in (rating or {}).items() if k in RATING_KEYS and v})
            if commands:
                lines = actions.describe(ops)
            logger.info("AI action: rated before; no reviewer")
        # A saved command skips the writer, not the reviewer's rating of its
        # system commands and app steps: what they do is judged until rated once.
        elif (review and (policy.changes_anything(reviewed) or unnamed_address)) or commands:
            self._say('checking', 'Checking…', lines=lines)
            with self.watch.stage('ai'):
                answer = self._ask_model('commands', planner.reviewer_messages(
                    sentence, lines, ops, previous=previous[0].get('sentence') or '' if follows else ''), json=True)
            if answer.ok:
                matches, reason, ratings = planner.parse_review(answer.text)
                if matches is None:
                    # No verdict at all: the policy decides as before, but the
                    # run is never kept as rated once.
                    logger.info("AI action: the reviewer's answer had no verdict; the run won't be kept")
                    self._rated['ok'] = False
                elif not matches:
                    mismatch = reason or 'the plan may not be what you asked'
                    self._rated['ok'] = False
                # Each system command gets the reviewer's plain words and risk,
                # only when there is exactly one rating per rated step: one
                # rating too many or too few shifts every later one onto the
                # wrong step. Then none is applied (unrated steps ask for the
                # password) and the run is never kept.
                if len(ratings) == len(commands):
                    for op, rating in zip(commands, ratings):
                        op.update({k: v for k, v in rating.items() if k != 'why' and v}, risk_reason=rating['why'])
                else:
                    logger.info(f"AI action: {len(ratings)} rating(s) for {len(commands)} step(s); none applied")
                    self._rated['ok'] = False
                if commands:
                    lines = actions.describe(ops)
                    logger.info("AI action: system command(s) rated " + ', '.join(op.get('risk') or 'unrated' for op in commands))
            else:
                logger.info(f"AI action: reviewer unavailable ({answer.error}); the policy decides")
                self._rated['ok'] = False
        # What is kept when the run works: each rated op's rating, in order.
        self._rated['ratings'] = [{k: op.get(k) or '' for k in RATING_KEYS} for op in commands]
        if self._cancel.is_set():
            return self._cancelled()
        # Every time, a stored rating too: a "danger" asks for the password again.
        level, reasons = policy.level(ops, self.folders, mismatch)
        if level == policy.PASSWORD:
            logger.info(f"AI action needs approval: {'; '.join(reasons)}")
            # The exact commands are on the bubble (on hover) for you to read.
            # Every text written in a window and every Enter is shown whole
            # too: the password approves exactly what goes out.
            shown = [op for op in ops if any(op is c for c in commands) or op['op'] == 'send'
                     or (op['op'] == 'paste' and 'own_words' in op)]
            detail = '\n'.join(op['command'] if op['op'] == 'system' else actions.ui_line(op) if op['op'] == 'ui'
                               else actions.describe([op])[0] for op in shown)
            if not self._approved(lines, reasons, detail=detail):
                return CANCELLED
        self._say('working', 'Working…', lines=lines)
        with self.watch.stage('act'):
            results = actions.replay(ops, self.backend, run_command=self.run_fixed, cancel=self._cancel,
                                     pause=self._wait_if_paused)
        self._replayed = (ops, results)
        self._did.append((ops, results))
        if self._cancel.is_set():
            return self._stopped_during_run(sentence, script, ops, results)
        done = sum(1 for r in results if r['status'] == 'done')
        skipped = [r['detail'] for r in results if r['status'] == 'skipped']
        failed = [r['detail'] for r in results if r['status'] == 'failed']
        sig = signature(recorder.trace)
        run = self.journal.add({
            'sentence': sentence, 'script': script, 'summary': summary or '; '.join(lines), 'lines': lines,
            'command_name': name, 'signature': sig, 'ops': ops, 'results': results, 'saved_command': saved,
            'follows': follows, 'conversation': [list(qa) for qa in conversation or []],
            'answer': said[-1] if said else '',
            'outcome': 'done' if done and not failed else 'failed' if not done else 'partial'})
        undoable = any(r.get('undo') and r['status'] == 'done' and r['undo']['op'] != 'restore' for r in results)
        # What was really done, from the results, not the script's say():
        # "Moved 3 items from ~\Downloads to ~\Pictures".
        done_lines = actions.describe([op for op, r in zip(ops, results) if r['status'] == 'done'],
                                      limit=100, past=True)
        text = (done_lines[0] if len(done_lines) == 1 else f"{done_lines[0]} + {len(done_lines) - 1} more"
                ) if done_lines else 'Nothing was done'
        # What a system command printed is the answer: alone for a question
        # ("Your IP address is 192.168.1.100"), after the line for a change.
        printed = [(op, r['output']) for op, r in zip(ops, results) if r.get('output')]
        if printed:
            op, output = printed[0]
            text = output if op.get('risk') == 'read' and len(ops) == 1 else f"{text}: {output}"
        # Text the script made (a translation it also copied): that is the
        # answer, with what was done after it.
        if said and any(op['op'] in ('paste', 'copy_text') for op in ops):
            text = f"{said[-1]}\n\n{text}"
        show = actions.place_of(results) is not None
        if failed:
            text = f"{text} · {len(failed)} failed: {failed[0]}"
        elif skipped:
            text = f"{text} · {len(skipped)} skipped ({skipped[0]})"
        elif any(r['status'] == 'done' and r['detail'] == UNCONFIRMED for r in results):
            text = f"{text} · {UNCONFIRMED}"
        # A follow-up means nothing without the action before it: never a command.
        offer = None if saved or follows else self.journal.offer_for(sig)
        if offer is not None:
            # The offer takes the place of the done bubble, so it carries Undo too.
            phrase = name or sentence[:40]
            final = ('offer_save', f"{text} · You've asked this {REPEATS_TO_OFFER} times. Save it as “{phrase}”?",
                     dict(run_id=run['id'], phrase=phrase, undo=undoable, show=show, lines=done_lines))
        else:
            final = ('done' if done else 'failed', text, dict(lines=done_lines or lines, run_id=run['id'],
                                                              undo=undoable, show=show, reply=said[-1] if said else ''))
        self._held = final
        if not hold_final:
            self._say_held()
        return RAN if done else FAILED

    # Says the plan's closing bubble kept by _run_script, once; `unconfirmed`
    # when its end check failed or couldn't be made.
    def _say_held(self, unconfirmed: bool = False):
        if self._held:
            phase, text, extra = self._held
            self._held = None
            self._say(phase, f"{text} · {UNCONFIRMED_PLAN}" if unconfirmed else text, **extra)

    # ── Approval ──

    def _approved(self, lines: List[str], reasons: List[str], detail: str = '') -> bool:
        self.waiting_for_you = True
        try:
            return self._ask_approval(lines, reasons, detail)
        finally:
            self.waiting_for_you = False

    # Your password, between and during its tries (or the Approve click).
    def _ask_approval(self, lines: List[str], reasons: List[str], detail: str) -> bool:
        why = '; '.join(reasons)
        if not self.approval.phrase():
            self._say('needs_password', 'Set an approval password first (Commands › AI actions). Nothing was done.',
                      lines=lines, reasons=reasons, detail=detail)
            return False
        if not self.approval.can_listen():
            self._click.clear()
            self._say('approve', 'Press Approve to go ahead', lines=lines, reasons=reasons, needs='click', detail=detail,
                      note="Your voice isn't recorded on this microphone, so the password can't be checked")
            if not self._wait(self._click, CLICK_WAIT_S):
                self._cancelled()
                return False
            return True
        last = ''
        for attempt in range(APPROVE_TRIES):
            self._say('approve', 'Say your password' if attempt == 0 else 'Try again: say your password',
                      lines=lines, reasons=reasons, needs='password', detail=detail)
            ok, wrong = self.approval.ask_once(self._cancel)
            if self._cancel.is_set():
                self._cancelled()
                return False
            if ok:
                logger.info(f"AI action approved ({why})")
                return True
            logger.info(f"AI action: password refused ({wrong})")
            last = wrong
        self._say('failed', f"Not approved: {last}. Nothing was done.", lines=lines)
        return False

    # ── Looking at an app ──

    # The names of the apps open now, for the writer's "apps_open" (names
    # only; the windows' titles go with the window lines, for window()).
    def _open_apps(self) -> list:
        from . import desktop
        try:
            return desktop.running_apps(self.backend.desktop)
        except desktop.DesktopError as e:
            logger.info(f"AI action: couldn't list the open apps ({e})")
            return []

    # The open windows for the writer, one line each, most recent first
    # (titles included: window() picks by them). [] when they can't be read.
    def _window_lines(self) -> List[str]:
        try:
            return self.backend.world.lines()
        except Exception as e:
            logger.info(f"AI action: couldn't list the open windows ({e})")
            return []

    # A request done step by step in an app (agent/app_steps.py), `spoken` as
    # said or as the writer named it; `opened`: a script just started it, so
    # Koli waits for its window; `done`: what the plan already did there. The
    # outcome, or app_steps.NOT_HERE when the AI says the request isn't about
    # this app.
    def _in_app(self, sentence: str, spoken: str, opened: bool = False, done: List[str] = (),
                whole_request: bool = True) -> str:
        from . import desktop
        app = desktop.wait_for_app(self.backend.desktop, spoken, seconds=10.0 if opened else 0.0)
        if app is None and self._cancel.is_set():
            return self._cancelled()            # stopped while it waited for the app
        if app is None:
            self._say('failed', f"{spoken} isn't open", heard=sentence)
            return FAILED
        loop = app_steps.AppSteps(self._ask_model, self.backend, self.memory, self._say, self._approved, self._cancel,
                                  pictures=self.backend.pictures_enabled, watch=self.watch, skills=self.skills,
                                  pause=self._wait_if_paused)
        self._did.append(loop)
        self.speed = 'explore'
        # Only a run that does the whole request from the start may become a
        # recipe with a blank: after a plan's steps, it would leave them out.
        ended = loop.run(sentence, app, recent=self._recent(), done=list(done),
                         whole_request=whole_request and not (opened or done))
        outcome = ended['outcome']
        if outcome == app_steps.NOT_HERE:
            self.speed = 'plan'         # the writer takes it
            return outcome
        return self._finish_in_app(sentence, app, ended)

    # What a step-by-step run (or a replayed recipe) did, said and kept in the
    # history: the outcome of the request.
    def _finish_in_app(self, sentence: str, app: str, ended: dict) -> str:
        outcome = ended['outcome']
        ops, results = ended['ops'], ended['results']
        done = [op for op, r in zip(ops, results) if r['status'] == 'done']
        if outcome == app_steps.CANCELLED:
            # A step cut short by the stop (a drawing half made) did part of its work.
            cut = [f"{actions.ui_line(op)}: {r['detail']}" for op, r in zip(ops, results)
                   if r['status'] == 'cancelled' and r.get('detail')]
            if done or cut:
                # Steps done before the stop stay in the history, so the next
                # request (perhaps the message that stopped this one) knows them.
                done_lines = actions.describe(done, limit=100, past=True) + cut
                self.journal.add({'sentence': sentence, 'summary': 'Stopped after: ' + '; '.join(done_lines),
                                  'lines': done_lines, 'app': app, 'ops': ops, 'results': results,
                                  'signature': '', 'outcome': 'partial'})
                if not ended['told']:
                    self._say('cancelled', f"Stopped after: {done_lines[-1]}", lines=done_lines)
                    return CANCELLED
            return CANCELLED if ended['told'] else self._cancelled()
        done_lines = actions.describe(done, limit=100, past=True)
        text = ended['text'] or (done_lines[0] if len(done_lines) == 1 else
                                 f"{done_lines[0]} + {len(done_lines) - 1} more" if done_lines else 'Nothing was done')
        if outcome == FAILED and done_lines and ended['text']:
            text = f"{done_lines[-1]} · then: {ended['text']}"
        run = self.journal.add({
            'sentence': sentence, 'summary': ended['text'] or '; '.join(done_lines), 'lines': done_lines,
            'app': app, 'ops': ops, 'results': results, 'signature': '',
            'outcome': 'done' if outcome == RAN else 'partial' if done else 'failed'})
        undoable = any(r.get('undo') and r['status'] == 'done' for r in results)
        self._say('done' if outcome == RAN else 'failed', text, lines=done_lines, run_id=run['id'], undo=undoable)
        return RAN if outcome == RAN else FAILED

    # ── Questions ──

    # Shows the question and listens for your answer right away (no wake
    # word). None, with the bubble saying so, when you cancel or say nothing.
    def _ask(self, question: str) -> Optional[str]:
        self.waiting_for_you = True
        try:
            return self._ask_and_hear(question)
        finally:
            self.waiting_for_you = False

    def _ask_and_hear(self, question: str) -> Optional[str]:
        self._questions += 1
        self._say('ask', question, needs='voice')
        logger.info("AI action: asked you a question")
        answer = (self.hear(self._cancel) or '').strip() if self.hear else ''
        if self._cancel.is_set():
            self._cancelled()
            return None
        if not answer:
            self._say('cancelled', 'No answer heard. Nothing was done.')
            return None
        self._say('thinking', 'Thinking…', heard=answer)
        return answer

    def _wait(self, event: threading.Event, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if event.wait(0.1):
                return True
            if self._cancel.is_set():
                return False
        return False

    # ── Undo and saving ──

    def undo(self, run_id: Optional[str] = None) -> str:
        if not self.busy:
            # The bubble's Undo after a stopped request: the old Cancel would
            # stop every step of the undo in other apps before it started.
            self._cancel.clear()
        run = self.journal.get(run_id) if run_id else self.journal.last_undoable()
        if run is None or run.get('undone'):
            self._say('failed', 'Nothing to undo')
            return FAILED
        # The run with its follow-ups and what they followed, newest first:
        # the rename goes back before the folder it renamed is removed.
        chain = [r for r in self.journal.chain(run['id']) if not r.get('undone')] or [run]
        by_hand = []
        for step in chain:
            by_hand += actions.undo(step.get('results') or [], self.backend)[1]
            self.journal.update(step['id'], undone=True)
            # Undone means it wasn't what you wanted: not run again unasked.
            self.known.forget(step.get('sentence') or '')
        text = f"Undone: {chain[-1].get('summary') or 'the last action'}"
        if len(chain) > 1:
            text += f" and the {len(chain) - 1} step{'s' if len(chain) > 2 else ''} after it"
        if by_hand:
            text += f" · restore {', '.join(by_hand[:3])} from the Recycle Bin"
        self._say('undone', text)
        return RAN

    # The bubble's Show: Explorer at what a run made or moved, that item
    # selected. Only places from the run's own results, never a page's path.
    def show(self, run_id: str) -> bool:
        run = self.journal.get(run_id)
        place = actions.place_of(run.get('results')) if run else None
        if place is None:
            return False
        self.backend.reveal(place)
        return True

    def decline(self, run_id: str):
        run = self.journal.get(run_id)
        if run:
            self.journal.mark(run['signature'], 'declined')

    def saved(self, run_id: str):
        run = self.journal.get(run_id)
        if run:
            self.journal.mark(run['signature'], 'saved')

    # ── Helpers ──

    def _cancelled(self) -> str:
        self._say('cancelled', 'Cancelled. Nothing was done.')
        return CANCELLED

    # A plan's real run you stopped partway: what had happened stays in the
    # history (the next request may build on it), and the bubble says it.
    def _stopped_during_run(self, sentence: str, script: str, ops: list, results: list) -> str:
        self._held = None
        done_lines = actions.describe([op for op, r in zip(ops, results) if r['status'] == 'done'],
                                      limit=100, past=True)
        done_lines += [f"{actions.ui_line(op)}: {r['detail']}" for op, r in zip(ops, results)
                       if op['op'] == 'ui' and r['status'] == 'cancelled' and r.get('detail')]
        if not done_lines:
            return self._cancelled()
        self.journal.add({'sentence': sentence, 'script': script, 'summary': 'Stopped after: ' + '; '.join(done_lines),
                          'lines': done_lines, 'ops': ops, 'results': results, 'signature': '',
                          'outcome': 'partial'})
        self._say('cancelled', f"Stopped after: {done_lines[-1]}", lines=done_lines)
        return CANCELLED

    def _say(self, phase: str, text: str, **extra):
        if phase in FINAL_PHASES:
            extra.setdefault('speed', self.speed)
        try:
            self.publish({'phase': phase, 'text': text, **extra})
        except Exception as e:
            logger.debug(f"AI action event not sent: {e}")
        if phase in ('done', 'failed', 'not_understood', 'nothing', 'undone', 'cancelled', 'needs_password'):
            logger.info(f"AI action {phase}: {text}")

    # The known folders you have, by name only: a full path would send your
    # Windows user name to the model.
    def _folder_names(self) -> list:
        names = []
        for name in actions.KNOWN_FOLDERS:
            try:
                if self.backend.known_folder(name):
                    names.append(name)
            except Exception:
                continue
        return names

    # (run, places) for the action just before, when a new request may follow
    # on from it: recent, not undone, and something it made is still there.
    def _previous(self) -> Optional[tuple]:
        runs = [r for r in self.journal.runs(10) if r.get('outcome') not in (NOT_UNDERSTOOD, ANSWERED)]
        if not runs:
            return None
        run = runs[-1]
        if run.get('undone') or time.time() - run.get('at', 0) > FOLLOW_ON_S:
            return None
        places = actions.places_of(run.get('results'))
        return (run, places) if places else None

    # What the writer hears about it: what you said and what it did, and how
    # many files and folders last() returns. No names.
    @staticmethod
    def _brief(run: dict, places: list) -> dict:
        folders = sum(1 for p in places if os.path.isdir(p))
        files = len(places) - folders
        parts = [f"{n} {kind}{'s' if n != 1 else ''}" for n, kind in ((folders, 'folder'), (files, 'file')) if n]
        return {'said': run.get('sentence') or '', 'did': run.get('summary') or '',
                'seconds_ago': int(time.time() - run.get('at', 0)), 'last_returns': ' and '.join(parts)}

    # The conversation so far, oldest first: what you said and what Koli
    # answered or did (or why it couldn't), from the last CONVERSATION_S.
    def _recent(self) -> list:
        since = time.time() - CONVERSATION_S
        turns = []
        for run in self.journal.runs(planner.MAX_CONVERSATION):
            if run.get('at', 0) < since:
                continue
            koli = run.get('answer') or run.get('summary') or ''
            if run.get('answer') and run.get('outcome') != ANSWERED and run.get('summary'):
                koli = f"{run['summary']} · {koli}"        # did something, and said something
            if len(koli) > CONVERSATION_ANSWER_CHARS:
                koli = koli[:CONVERSATION_ANSWER_CHARS] + '…'
            turns.append({'you': run.get('sentence') or '', 'koli': koli})
        return turns
