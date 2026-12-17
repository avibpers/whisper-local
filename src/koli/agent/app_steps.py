# agent/app_steps.py
# Doing something inside another app the way a person would: look at it, do a
# step, look again. Each round Koli reads the app's controls (numbered) and
# takes a picture of its window, side by side (agent/desktop.py see()); the AI
# answers with one step or a few on the same screen ("click 12"), or that it
# is done, or stuck. Every step passes the policy (danger words, closing an
# app, the AI's own "danger" ask for your password) and is kept for Undo. What
# worked goes to the app memory (agent/app_memory.py): the next similar
# request starts with it in front of the AI, and the very same request is
# first replayed by name without asking the AI at all.

import logging
import re
import threading
import time
import urllib.parse
from typing import Callable, List, Optional

from . import actions, app_memory, desktop, planner, policy, skills as skill_files
from .stopwatch import Stopwatch
from .. import utils

logger = logging.getLogger(__name__)

MAX_ROUNDS = 8               # looks at the app in one request
TIME_LIMIT_S = 120.0         # one request, all rounds
# What run() reports, the runner's outcomes plus NOT_HERE: the AI says the
# request isn't about working in this app (the script writer takes it).
RAN, FAILED, CANCELLED, NOT_HERE = 'ran', 'failed', 'cancelled', 'not_here'

# Steps a recipe can't replay by label (see _end).
NOT_REMEMBERED = planner.POINT_STEPS | {'drag', 'window_move', 'window_resize', 'wait', 'clipboard_get',
                                        'open_surface', 'dismiss_notification', 'notification_action',
                                        'notifications', 'launch', 'open_url'}
KNOWN_SUBDOMAINS = {'www', 'm', 'app', 'docs', 'drive', 'mail', 'web', 'en', 'he'}   # the only labels before the site's name
# Words that are no site's name: a label like "in" of in.xyz would be "named" by
# any request ("open sketch in chrome"), so the address could carry data.
NOT_A_SITE_NAME = {'the', 'and', 'for', 'with', 'from', 'into', 'open', 'new', 'tab', 'tabs', 'go', 'page', 'site',
                   'web', 'website', 'browser', 'search', 'please', 'this', 'that', 'in', 'on', 'to', 'my', 'of',
                   'it', 'is', 'at', 'by', 'www', 'com', 'את', 'של', 'עם', 'על', 'פתח', 'לי', 'אל', 'זה', 'זו',
                   'גם', 'או', 'כל', 'אני', 'בבקשה', 'חדש', 'לשונית', 'אתר'}
MIN_SITE_NAME = 3             # characters
MAX_ADDRESS_PATH = 40         # characters of the path of an address the loop opens: a place, not a message
OPEN_ADDRESS_SETTLE_S = 1.5   # the browser's moment to show the page before the next look

# Hosts that hand out a name under their own domain (evil.github.io): there the
# label before the suffix belongs to whoever registered it, not to the service.
SHARED_HOST_SUFFIXES = ('github.io', 'gitlab.io', 'vercel.app', 'netlify.app', 'pages.dev', 'workers.dev',
                        'web.app', 'firebaseapp.com', 'herokuapp.com', 'blogspot.com', 'appspot.com',
                        'azurewebsites.net', 'onrender.com', 'glitch.me', 'repl.co')
# Second-level labels under a country code ("co" in bbc.co.uk).
_COUNTRY_SECOND_LEVEL = {'co', 'com', 'org', 'net', 'gov', 'ac', 'edu', 'or', 'ne', 'go'}

# Steps that read what may be private, allowed only when the request's own
# words clearly ask for it (English and Hebrew), as whole words: "message"
# (הודעה) and "copy" or "paste" alone say nothing about your clipboard or
# notifications ("reply to the last message", "copyright"). Hebrew may carry a
# one-letter prefix (ה, ב, מ, ש, ל, ו).
_NO_HEBREW_BEFORE, _NO_HEBREW_AFTER = r'(?<![֐-׿])[הבמשלו]?', r'(?![֐-׿])'
ASKED_FOR = {
    'clipboard_get': re.compile(
        r"\b(clipboard|what i(?:'ve| have)? copied|i (?:just )?copied)\b"
        rf"|{_NO_HEBREW_BEFORE}(לוח העריכה|לוח ההעתקה|קליפבורד|העתקתי){_NO_HEBREW_AFTER}", re.IGNORECASE),
    'notifications': re.compile(
        r'\bnotifications?\b'
        rf'|{_NO_HEBREW_BEFORE}(התראה|התראות|נוטיפיקציה|נוטיפיקציות){_NO_HEBREW_AFTER}', re.IGNORECASE),
}

# The site's own name in an address, and the labels in front of it: for
# docs.google.com (["docs"], "google"), for www.bbc.co.uk (["www"], "bbc"), for a
# shared host the page's name (evil.github.io -> ([], "evil")). ([], '') for an
# address with no name (an IP number) or one that isn't clean.
def site_parts(url: str) -> tuple:
    clean = planner.web_address(url)         # the same reading the browser will have
    host = (urllib.parse.urlsplit(clean).hostname or '').strip('.') if clean else ''
    labels = host.split('.')
    if len(labels) < 2 or all(label.isdigit() for label in labels):
        return [], ''
    position = len(labels) - 2
    for suffix in SHARED_HOST_SUFFIXES:
        tail = suffix.split('.')
        if labels[-len(tail):] == tail and len(labels) > len(tail):
            position = len(labels) - len(tail) - 1
            break
    else:
        if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _COUNTRY_SECOND_LEVEL:
            position = len(labels) - 3
    return labels[:position], labels[position]


# The site's own name in an address ("sketch" for sketch.io); '' when it has none.
def site_label(url: str) -> str:
    return site_parts(url)[1]


# Whether the loop may open this address for this request: a site the request
# names (`app`: the app the loop works in, never a site's name), with no query
# string or fragment, a short path, only usual subdomains and the usual port, so
# nothing a page put in the AI's mind (a secret, a token) can travel in the address.
def address_allowed(url: str, sentence: str, app: str = '') -> bool:
    clean = planner.web_address(url)
    if not clean or not site_named(clean, sentence, app):
        return False
    return not urllib.parse.urlsplit(clean).query and address_shape_allowed(clean)


# Whether a clean address (planner.web_address) carries nothing outside its
# query: the usual port, no fragment, a short path without "%", only usual
# subdomains. The writer's open() is held to this too (policy._named_address).
def address_shape_allowed(clean: str) -> bool:
    parts = urllib.parse.urlsplit(clean)
    if parts.port not in (None, 443 if parts.scheme == 'https' else 80):
        return False
    # No "%" in the path: a server decodes "/%64elete" to a word the danger list never saw.
    if parts.fragment or '%' in parts.path or len(parts.path) > MAX_ADDRESS_PATH:
        return False
    # Labels in front of the site's name carry data as well as a path does:
    # only the usual ones ("www", "docs") are allowed.
    return all(label in KNOWN_SUBDOMAINS for label in site_parts(clean)[0])


# Whether the request itself names the site of an address, as a whole word:
# the loop's AI reads pages, and a page could ask it to open an address that
# carries what it sees; only a site the person said is opened.
def site_named(url: str, sentence: str, app: str = '') -> bool:
    label = utils.normalize_spoken(site_label(url))
    if len(label) < MIN_SITE_NAME or label in NOT_A_SITE_NAME:
        return False
    if label in utils.normalize_spoken(app).split():      # "chrome" is where she works, not where she goes
        return False
    return re.search(rf'(?<!\w){re.escape(label)}(?!\w)', utils.normalize_spoken(sentence)) is not None


# Words of a request that don't help find a control out of view.
_COMMON = {'the', 'and', 'on', 'in', 'to', 'of', 'a', 'my', 'it', 'is', 'for', 'with', 'please', 'את', 'של', 'על', 'ב'}


class AppSteps:
    # `complete(feature, messages, json=True)` → llm.Result; `say(phase, text,
    # **extra)` → the bubble; `approve(lines, reasons, detail)` → True to go
    # ahead (it tells the bubble itself when not); `pictures()` → whether the
    # AI may see the app's window; `cancel`: set when you cancel; `pause()`
    # blocks while a new message is decided on (agent/inbox.py).
    def __init__(self, complete: Callable, backend: actions.Backend, memory: app_memory.AppMemory,
                 say: Callable, approve: Callable, cancel: threading.Event,
                 pictures: Callable[[], bool] = lambda: True, clock: Callable[[], float] = time.monotonic,
                 watch: Stopwatch = None, sleep: Callable[[float], None] = time.sleep, skills: list = (),
                 pause: Callable[[], None] = lambda: None):
        self.complete = complete
        self.backend = backend
        self.memory = memory
        self.say = say
        self.approve = approve
        self.cancel = cancel
        self.pause = pause
        self.pictures = pictures
        self.clock = clock
        self.watch = watch or Stopwatch()       # the request's stopwatch: looking, asking the AI, doing
        self.sleep = sleep
        self.skills = list(skills)              # how each app works (agent/skills.py)
        self.opened_address = False             # an address was opened: the pinned window is not the one to look in
        self.whole_request = False              # this run does the whole request from the start (agent/app_memory.py)
        self.cut_short = False                  # your Cancel cut a running step: the runner says how it ended

    # One request in `app` (its running name). `recent`: the conversation so far
    # ({'you', 'koli'} turns) so references like "dial this number" make sense.
    # Returns {'outcome', 'text', 'ops', 'results', 'told'}: the steps done with
    # their results (Undo, the history), the sentence for the bubble, and `told`
    # when the bubble has already said how it ended (a refused password).
    # `done`: what the writer's plan already did before handing over ("Brought
    # up “Soul”"), so the first round goes on from there. `whole_request`:
    # nothing ran before this loop (no plan's steps, no app a script opened),
    # so what worked may become a recipe with a blank.
    def run(self, sentence: str, app: str, recent: Optional[list] = None, done: List[str] = (),
            whole_request: bool = False) -> dict:
        self.sentence, self.app = sentence, app
        self.whole_request = whole_request and not done
        self.ops: List[dict] = []
        self.results: List[dict] = []
        # "Click “Daily Mix 6” in Spotify: done", for the next round
        self.trail: List[str] = [f"already done: {line}" for line in done]
        recipe = self.memory.recipe(app, sentence)
        if recipe:
            ended = self._replay(recipe)
            if ended is not None:
                return ended
            logger.info("AI action: the remembered steps didn't all happen; looking at the app")
        worked_before = [app_memory.describe(entry) for entry in self.memory.similar(app, sentence)]
        words = [w for w in re.sub(r'[^\w]+', ' ', sentence.lower()).split()
                 if w not in _COMMON and w not in app.lower()]
        # How this app works: its skill, and the one of the window in front when that is another app.
        how_it_works = skill_files.for_request(self.skills, sentence, skill_files.front_program(
            getattr(self.backend, 'world', None)), [app])
        deadline = self.clock() + TIME_LIMIT_S
        window, idle = None, 0
        headed = bool(getattr(self.backend, 'headed_enabled', lambda: False)())
        screens = desktop.displays(self.backend.desktop)
        for round_no in range(1, MAX_ROUNDS + 1):
            if self.cancel.is_set():
                return self._end(CANCELLED, '')
            if self.clock() > deadline:
                return self._end(FAILED, f"It took longer than {int(TIME_LIMIT_S)} seconds")
            self.say('thinking', f"Looking at {app}…" if round_no == 1 else f"Looking at {app} again…")
            try:
                with self.watch.stage('look'):
                    if round_no == 1:
                        # The window you see, in front, before anything is read.
                        window, refusal = self._window_in_view(app)
                        if refusal:
                            return self._end(FAILED, refusal)
                    # Open menus are read on every look (beside the controls, so it
                    # costs no time): the danger check must see what a step lands on.
                    view = desktop.see(self.backend.desktop, app, words, picture=self.pictures(), window=window,
                                       order=self.backend.window_order)
            except desktop.DesktopError as e:
                if self.cancel.is_set():
                    return self._end(CANCELLED, '')     # stopped while it looked: not a failure
                return self._end(FAILED, str(e))
            window = view.get('window') or window
            # Points of the picture only with a picture whose place on the
            # screen is known, and real mouse input allowed.
            view['pointing'] = bool(view.get('geometry')) and headed
            view['screens'] = screens
            started = self.clock()
            with self.watch.stage('ai'):
                answer = self.complete('commands', planner.step_messages(
                    sentence, view, self.trail, worked_before, round_no, MAX_ROUNDS, recent=recent,
                    skills=how_it_works), json=True)
            if self.cancel.is_set():
                return self._end(CANCELLED, '')
            if not answer.ok:
                return self._end(FAILED, answer.error or 'The AI model gave no answer')
            step = planner.parse_step(answer.text)
            logger.info(f"AI action: round {round_no} in {app} ({len(view['controls'])} controls"
                        f"{', a picture' if view.get('image') else ''}) answered in {self.clock() - started:.1f}s")
            if step is None:
                return self._end(FAILED, "The AI's answer couldn't be read")
            if step['not_here'] and not self.ops:
                return {'outcome': NOT_HERE}
            if not step['steps']:
                if step['done']:
                    return self._end(RAN, step['done'])
                return self._end(FAILED, step['stuck'] or 'The AI gave no step', learned=bool(step['stuck']))
            before = len(self.ops)
            ran_all = self._round(view, step)
            if self.opened_address:
                # The browser may have made a window or tab of its own: look again, pinned to none.
                window, self.opened_address = None, False
            if ran_all == CANCELLED:
                return self._end(CANCELLED, '', told=True)
            if ran_all and step['final']:
                return self._end(RAN, step['final'])
            # Two rounds in a row where nothing was even tried (a control
            # number that isn't in the list): it won't get better.
            idle = idle + 1 if len(self.ops) == before else 0
            if idle >= 2:
                return self._end(FAILED, f"The AI couldn't find what to press in {app}")
        return self._end(FAILED, f"Not finished after {MAX_ROUNDS} looks at {app}")

    # A recipe with its blanks filled (agent/app_memory.py `fill`) replayed in
    # `app` with no AI call, every step through the same gate as a loop step.
    # The end (RAN, or CANCELLED) when all happened; None when one didn't
    # (`ops` and `results` say what was done, for the runner to decide whether
    # anything may be tried again). A text or option in the steps came from
    # the person's words: it is read against the danger list too.
    def run_recipe(self, sentence: str, app: str, steps: List[dict]) -> Optional[dict]:
        self.sentence, self.app = sentence, app
        self.whole_request = True               # a recipe runs first, before anything else
        self.ops, self.results, self.trail = [], [], []
        return self._replay({'steps': steps}, filled=True)

    # The end of a recipe replay that stopped partway after a change: failed,
    # nothing learned, so the recipe that worked before isn't replaced.
    def end_unfinished(self, text: str) -> dict:
        return self._end(FAILED, text)

    # The app's window you'd see (the focused one, else the most recently used
    # one in view), brought to the front. (window id or None, why not): None
    # with no reason when the program can't name a window (the app is read by
    # name, as before); steps that send keys or points bring their window up
    # again themselves.
    def _window_in_view(self, app: str) -> tuple:
        window = desktop._main_window(self.backend.desktop, app, self.backend.window_order)
        handle = desktop._window_handle(window)
        if handle is None:
            return None, ''
        if not self.backend.bring_front(handle):
            return None, f"Windows didn't let Koli bring {app} to the front"
        return window, ''

    # ── A round's steps ──

    # Runs the steps in order. True when all ran and the screen was looked at
    # for each (nothing that needs the control list or a point came after a
    # step that changed the screen); CANCELLED when you said no. Steps that
    # need neither (a key press, a wait, an address) follow a click without a look.
    def _round(self, view: dict, step: dict):
        by_number = {control['n']: control for control in view['controls']}
        steps = step['steps']
        screen_changed = False
        for wanted in steps:
            if screen_changed and wanted['action'] not in planner.CHAINABLE:
                self.trail.append('the steps after that step were left for after a new look')
                return False
            if wanted['action'] in ASKED_FOR and not ASKED_FOR[wanted['action']].search(self.sentence or ''):
                # Your clipboard and notifications may hold a password or a
                # code: read only when your own words ask, never because a
                # page talked the AI into it (and then into typing it out).
                self.trail.append(f"{wanted['action'].replace('_', ' ')} only when the request asks for it: "
                                  "nothing was read")
                return False
            if wanted['action'] in planner.POINT_STEPS and not view.get('pointing'):
                self.trail.append('a step at a point needs the picture and the keyboard and mouse fallback: nothing was done')
                return False
            if wanted['action'] == 'open_url' and not address_allowed(wanted['text'], self.sentence or '', self.app):
                # Never an address a page put in the AI's mind: only a site named in the request,
                # with nothing in it but a short path.
                self.trail.append('open address only for a site the request names, with a short path and '
                                  'nothing after it: nothing was opened')
                return False
            if wanted['action'] in planner.NO_CONTROL_ACTIONS:
                op = self._op(view, None, wanted)
            elif wanted['control'] not in by_number:
                self.trail.append(f"control {wanted['control']} isn't in the list: nothing was done")
                return False
            elif wanted['action'] == 'drag' and wanted.get('to_control') not in by_number:
                self.trail.append(f"control {wanted.get('to_control')} isn't in the list: nothing was dragged")
                return False
            else:
                op = self._op(view, by_number[wanted['control']], wanted)
                if wanted['action'] == 'drag':
                    target = by_number[wanted['to_control']]
                    op.update(target_ref=target['ref'], to_name=target['name'])
            status = self._do(op, step['doing'])
            if status == CANCELLED:
                return CANCELLED
            if status != 'done':
                return False
            # A click, key press, drag or close may change the screen: what needs
            # the control list or a point waits for a new look. An opened
            # address changes the window itself: nothing goes on without one.
            if op['action'] == 'open_url':
                if wanted is not steps[-1]:
                    self.trail.append('the steps after that step were left for after a new look')
                    return False
            elif op['action'] in planner.LOOK_AGAIN:
                screen_changed = True
        return True

    # The step as Koli's own op (the same shape as a script's ui step, so the
    # bubble's lines, the policy and Undo treat both alike).
    def _op(self, view: dict, control: Optional[dict], wanted: dict) -> dict:
        op = {'op': 'ui', 'action': wanted['action'], 'app': self.app, 'seen': True, 'live': True,
              'risk': wanted['risk']}
        if control is None and wanted['action'] == 'open_url':
            # Named by its host alone; the path's words go to `under` for the danger list.
            host = urllib.parse.urlsplit(wanted['text']).hostname or ''
            op.update(name=host, role='', ref='', url=wanted['text'])
            # The danger words judge the path too ("/delete-account" asks for your password).
            op['under'] = re.sub(r'[/\-_.]+', ' ', urllib.parse.urlsplit(wanted['text']).path).strip()
            return op
        if control is None:
            op.update(name=wanted.get('keys') or self.app, role='', ref='')
            if view.get('window'):
                op['window'] = view['window']
            if wanted['action'] == 'press':
                op['keys'] = wanted.get('keys') or wanted.get('text') or ''
            elif wanted['action'] in planner.POINT_STEPS:
                self._point_op(op, view, wanted)
            elif wanted['action'] == 'wait':
                op.update(seconds=wanted.get('seconds') or 2, text=wanted.get('text') or '')
            elif wanted['action'] == 'clipboard_set':
                op['text'] = wanted.get('text') or ''
            elif wanted['action'] == 'window_move':
                op.update(x=wanted['x'], y=wanted['y'])
            elif wanted['action'] == 'window_resize':
                op.update(width=wanted['width'], height=wanted['height'])
            elif wanted['action'] == 'launch':
                op['name'] = wanted['text'].strip()
            elif wanted['action'] == 'open_surface':
                op['name'] = wanted['option']
            elif wanted['action'] in ('dismiss_notification', 'notification_action'):
                op.update(app='', option=wanted.get('option') or '',
                          name=f"notification {wanted['index']}" if wanted.get('index') is not None
                          else 'all notifications')
                if wanted.get('index') is not None:
                    op['index'] = wanted['index']
            elif wanted['action'] == 'notifications':
                op['name'] = 'the notifications'
            return op
        op.update(name=control['name'], role=control['role'], ref=control['ref'])
        if view.get('window'):
            op['window'] = view['window']
        if wanted['action'] == 'set_text':
            old = control.get('value')
            op.update(text=wanted['text'], old_value=old if isinstance(old, str) else '',
                      old_length=len(old) if isinstance(old, str) else 0)
        elif wanted['action'] == 'select':
            op['option'] = wanted['option']
        elif wanted['action'] == 'type':
            op['text'] = wanted['text']
        elif wanted['action'] == 'scroll':
            op['direction'] = wanted.get('direction') or 'down'
            op['amount'] = int(wanted.get('amount') or 3)
        elif wanted['action'] in ('check', 'uncheck'):
            states = control.get('states') or []
            op['was_checked'] = 'checked' in states if control['role'] in actions.TOGGLE_ROLES else None
        return op

    # A step at a point of the picture, made a step at a point of the screen.
    # It is named after the control it lands on ("Send", "Delete"), so the
    # password gate judges it like a click on that control; "a spot" when it
    # lands on nothing named (a canvas). The window's place is kept: the step
    # doesn't run if the window moved since.
    def _point_op(self, op: dict, view: dict, wanted: dict) -> None:
        geometry = view['geometry']
        at = lambda point: desktop.to_screen(geometry, point[0], point[1])
        op['window'] = geometry.get('window') or op.get('window')
        op['window_bounds'] = geometry['bounds']
        action = wanted['action']
        if action == 'draw':
            op['strokes'] = [[list(at(p)) for p in stroke] for stroke in wanted['strokes']]
            first = op['strokes'][0][0]
        elif action == 'drag_points':
            op['from'], op['to'] = list(at(wanted['from'])), list(at(wanted['to']))
            first = op['from']
            target = desktop.control_at(view.get('hits'), *op['to'])
            op['to_name'] = target['name'] if target else 'a spot'
        else:
            op['x'], op['y'] = at((wanted['x'], wanted['y']))
            first = (op['x'], op['y'])
            if action == 'mouse_click':
                op.update(button=wanted['button'], count=wanted['count'], modifiers=wanted['modifiers'])
            elif action == 'mouse_wheel':
                amount = max(1, min(20, int(wanted.get('amount') or 3)))
                direction = wanted.get('direction') or 'down'
                op['dy'] = amount if direction == 'up' else -amount if direction == 'down' else 0
                op['dx'] = amount if direction == 'right' else -amount if direction == 'left' else 0
                op['direction'] = direction
        under = desktop.control_at(view.get('hits'), *first)
        op['name'], op['role'] = (under['name'], under['role']) if under else ('a spot', '')
        # Every named control under the point, not only the smallest: a
        # "Delete" button whose label sits in an unnamed child still asks.
        # In a drawing every point is a press or a release, so every point counts.
        if action == 'draw':
            points = [p for stroke in op['strokes'] for p in stroke]
        elif action == 'drag_points':
            points = [op['from'], op['to']]
        else:
            points = [first]
        names: List[str] = []
        for point in points:
            for control in desktop.controls_at(view.get('hits'), *point):
                if control['name'] not in names:
                    names.append(control['name'])
        op['under'] = ' '.join(names)

    # One step for real, after the policy. Returns the status ('done',
    # 'skipped', 'failed') or CANCELLED (you said no to it, or your Cancel cut
    # it short while it ran). `quiet`: the bubble isn't told
    # before it runs (a recipe's first step, which may not be there at all).
    def _do(self, op: dict, doing: str = '', quiet: bool = False) -> str:
        line = actions.ui_line(op)
        reasons = policy.ui_reasons(op)
        if reasons and not self.approve([line], reasons, line):
            return CANCELLED
        self.pause()
        if self.cancel.is_set():
            return CANCELLED
        if not quiet:
            self.say('working', doing or line, lines=[line])
        headed = bool(getattr(self.backend, 'headed_enabled', lambda: False)())
        # Only the machine's work counts as 'act': waiting for your password or
        # click (above) is your time, not Koli's.
        with self.watch.stage('act'):
            if op['action'] == 'open_url':
                status, detail = self._open_address(op)
            else:
                status, detail = desktop.perform(op, self.backend.desktop, headed=headed,
                                                  bring_front=self.backend.bring_front)
        entry = {'op': 'ui', 'status': status, 'detail': detail, 'undo': None}
        if status == 'done':
            entry['undo'] = actions._ui_undo(op)
        if status == CANCELLED:
            self.cut_short = True
        # Text read off the clipboard is for the AI's next round only: off the
        # op before it is kept in the history.
        read = op.pop('read_text', None)
        self.ops.append(op)
        self.results.append(entry)
        self.trail.append(f"{line}: {status}{f' ({detail})' if detail else ''}"
                          + (f': “{read}”' if read else ''))
        logger.info(f"AI action: {line}: {status}{f' ({detail})' if detail else ''}")
        return status

    # An address opened with the system's own way of opening a link (the default
    # browser), never through agent-desktop. Then the page gets a moment, and the
    # loop forgets the window it had pinned: the browser may have made its own.
    def _open_address(self, op: dict) -> tuple:
        try:
            self.backend.open_path(op['url'])
        except Exception as e:
            return 'failed', str(e) or e.__class__.__name__
        self.opened_address = True
        self.sleep(OPEN_ADDRESS_SETTLE_S)
        return 'done', ''

    # ── From memory ──

    # The very same request done before: its steps again, by label, with no
    # AI call. The end when they all happen; None when one didn't (the loop
    # goes on from there, the trail saying what happened). A recipe with its
    # blanks `filled` tells the bubble only once its first step happened: one
    # that isn't there goes to the writer with nothing said.
    def _replay(self, recipe: dict, filled: bool = False) -> Optional[dict]:
        if not filled:
            self.say('working', 'Doing it the way that worked last time…')
        console = filled and self._console_app()
        for number, step in enumerate(recipe.get('steps') or []):
            risk = step.get('risk') or 'change'
            op = {'op': 'ui', 'action': step.get('action') or 'click', 'app': self.app,
                  'name': step.get('name') or '', 'role': step.get('role') or '', 'ref': '',
                  'seen': True, 'live': True, 'risk': risk, 'recipe_risk': risk}
            if op['action'] in ('set_text', 'type'):
                op['text'] = step.get('text') or ''
                if op['action'] == 'set_text':
                    op.update(self._old_text(op))
                # The words came from the request: on the danger list, or typed into a command
                # line (as write() is), the password gate asks (live: only 'danger' does), and
                # says why. The recipe keeps its own risk (`recipe_risk`) for the next value.
                dangers = policy.ui_dangers(op['text']) if filled else []
                if dangers or console:
                    op.update(risk='danger', danger_reason=', '.join(dangers) or policy.CONSOLE)
            elif op['action'] == 'select':
                op['option'] = step.get('option') or ''
            # A press the code rates harmless for this request ("Play" said)
            # is marked so, as in a plan: pressed twice it is undone, so the
            # runner counts it as a change and never redoes the request.
            if op['action'] in policy.PRESSES and policy.harmless(op, self.sentence):
                op['harmless'] = True
            status = self._do(op, quiet=filled and number == 0)
            if status == CANCELLED:
                return self._end(CANCELLED, '', told=True)
            if status != 'done':
                return None
            if filled and number == 0:
                self.say('working', 'Doing it the way that worked last time…')
        logger.info(f"AI action: done from memory in {self.app}")
        return self._end(RAN, recipe.get('answer') or '')

    # Whether the app is a command line (cmd, PowerShell, a terminal), by its
    # program or the class of its window: text typed there runs.
    def _console_app(self) -> bool:
        name = str(self.app or '').lower().removesuffix('.exe')
        if actions.is_console(name + '.exe'):
            return True
        try:
            windows = self.backend.world.snapshot()['windows']
        except Exception as e:
            logger.info(f"AI action: the windows couldn't be read to tell a command line ({e})")
            return False
        return any(str(w.get('exe') or '').lower().removesuffix('.exe') == name
                   and (actions.is_console(w.get('exe')) or w.get('class') in policy.CONSOLE_CLASSES)
                   for w in windows)

    # What a field holds now, for Undo, when a remembered step writes in it.
    def _old_text(self, op: dict) -> dict:
        try:
            found = desktop.find_control(self.backend.desktop, self.app, op['name'], op['role'] or None)
        except desktop.DesktopError:
            return {}
        if len(found) != 1:
            return {}
        old = found[0].get('value')
        old = old if isinstance(old, str) else ''
        return {'old_value': old, 'old_length': len(old)}

    # ── The end ──

    # What run() returns. What worked is remembered, and where the AI itself
    # said it got stuck (`learned`); a network error, a timeout or a closed
    # window is no lesson about the app, and would replace a recipe that worked.
    def _end(self, outcome: str, text: str, told: bool = False, learned: bool = False) -> dict:
        if outcome == CANCELLED and self.cut_short:
            told = False        # nothing was said yet: the runner tells what was done before the stop
        done = [op for op, r in zip(self.ops, self.results) if r['status'] == 'done']
        # A recipe keeps a step's action, label, text and option, which is all
        # a replay by label can use. Steps at points of a picture, and steps
        # that need more (where a window goes, what a drag drops on, how long
        # to wait), make a run no recipe: the next "draw a house" looks again.
        if any(op['action'] in NOT_REMEMBERED for op in done):
            done = []
        if (outcome == RAN and done) or (outcome == FAILED and learned):
            # A replayed step keeps the risk its recipe had: a danger word in
            # one value doesn't make the step dangerous for the next.
            steps = [{k: op[k] for k in ('action', 'name', 'role', 'text', 'option', 'risk') if op.get(k)}
                     | ({'risk': op['recipe_risk']} if op.get('recipe_risk') else {})
                     for op in done]
            self.memory.add(self.app, self.sentence, steps, worked=outcome == RAN,
                            stuck=text if outcome == FAILED else '', answer=text if outcome == RAN else '',
                            whole_request=self.whole_request)
        return {'outcome': outcome, 'text': text, 'ops': self.ops, 'results': self.results, 'told': told}
