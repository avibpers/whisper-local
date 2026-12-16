# agent/app_memory.py
# What Koli learned doing things in other apps: for each request done step by
# step, the app, what you said and the steps that worked ("click link “Daily
# Mix 6”, then button “Play Daily Mix 6”"), or where it got stuck. The next
# request in that app starts with the closest of these in front of the AI, so
# it follows the path instead of finding it again; the very same request is
# replayed by name without asking the AI at all (agent/app_steps.py). Steps
# are kept by label, never by the program's refs, which die with the screen.

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

MAX_ENTRIES = 200            # oldest dropped first
SIMILAR = 3                  # past entries the AI is shown
MIN_LIKENESS = 0.25          # word overlap a past request needs to be shown
MIN_SLOT_TEXT = 3            # characters a step's text or option needs to become a blank
MAX_SLOTTED = 20             # recipes with blanks the small model is shown


def _words(text: str) -> set:
    return {w for w in re.sub(r'[^\w]+', ' ', (text or '').lower()).split() if len(w) >= 2}


# The request as a key: lower case, words only ("Play Daily Mix 6 on Spotify."
# and "play daily mix 6 on spotify" are the same request).
def normalize(text: str) -> str:
    return ' '.join(re.sub(r'[^\w]+', ' ', (text or '').lower()).split())


class AppMemory:
    def __init__(self, folder: Optional[Path] = None):
        if folder is None:
            from ..utils import get_user_app_data_path
            folder = Path(get_user_app_data_path()) / 'agent'
        self.path = Path(folder) / 'app_memory.json'
        self._lock = threading.Lock()

    # ── Reading ──

    def entries(self) -> List[dict]:
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    # The past requests in this app most like this one, best first: what the
    # AI is told worked (or got stuck) before.
    def similar(self, app: str, sentence: str, limit: int = SIMILAR) -> List[dict]:
        wanted = _words(sentence)
        scored = []
        for entry in self.entries():
            if entry.get('app', '').lower() != app.lower():
                continue
            seen = _words(entry.get('said', ''))
            likeness = len(wanted & seen) / max(len(wanted | seen), 1)
            if likeness >= MIN_LIKENESS:
                scored.append((likeness, entry.get('at', 0), entry))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        return [entry for _, _, entry in scored[:limit]]

    # The steps that last did exactly this request in this app, or None.
    def recipe(self, app: str, sentence: str) -> Optional[dict]:
        key = normalize(sentence)
        for entry in reversed(self.entries()):
            if entry.get('app', '').lower() == app.lower() and normalize(entry.get('said', '')) == key:
                return entry if entry.get('worked') and entry.get('steps') else None
        return None

    # The recipes with a blank for the changing text that worked, newest first,
    # one per app and pattern: {'id', 'app', 'pattern'} for the small model
    # (agent/reflex.py). The id is the entry's place in the file; `slot_entry`
    # checks it still holds the same pattern before anything runs.
    def slotted(self, limit: int = MAX_SLOTTED) -> List[dict]:
        listed, seen = [], set()
        entries = self.entries()
        for index in range(len(entries) - 1, -1, -1):
            entry = entries[index]
            if not _runnable_slots(entry):
                continue
            slots = entry['slots']
            key = (str(entry.get('app', '')).lower(), slots['pattern'].lower())
            if key in seen:
                continue
            seen.add(key)
            listed.append({'id': index, 'app': entry.get('app', ''), 'pattern': slots['pattern']})
            if len(listed) >= limit:
                break
        return listed

    # The entry `slotted` listed under this id (with this pattern and app), or
    # None when the file has changed since and the id now means something else.
    def slot_entry(self, entry_id: int, pattern: str, app: str = '') -> Optional[dict]:
        entries = self.entries()
        if isinstance(entry_id, bool) or not isinstance(entry_id, int) or not 0 <= entry_id < len(entries):
            return None
        entry = entries[entry_id]
        if not _runnable_slots(entry) or entry['slots']['pattern'] != pattern \
                or str(entry.get('app', '')).lower() != app.lower():
            return None
        return entry

    # ── Writing ──

    # One finished request: `steps` as {'action', 'name', 'role', 'text'?,
    # 'option'?, 'risk'?}; `worked` when it ended done; `stuck` says why not.
    # `whole_request`: these steps did all of it from the start (no plan's
    # steps before them, no app a script opened): only then may they become a
    # recipe with a blank, which replays them alone for a new sentence.
    def add(self, app: str, sentence: str, steps: List[dict], worked: bool, stuck: str = '', answer: str = '',
            whole_request: bool = False):
        entry = {'app': app, 'said': sentence, 'steps': steps, 'worked': worked, 'at': time.time()}
        if stuck:
            entry['stuck'] = stuck
        if answer:
            entry['answer'] = answer[:200]
        slots = with_slots(sentence, steps) if worked and whole_request else None
        if slots:
            entry['slots'] = {**slots, 'whole_request': True}
        with self._lock:
            entries = self.entries()
            key = normalize(sentence)
            # The newest outcome of the same request replaces the old one.
            entries = [e for e in entries if not (e.get('app', '').lower() == app.lower()
                                                  and normalize(e.get('said', '')) == key)]
            entries.append(entry)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix('.tmp')
                tmp.write_text(json.dumps(entries[-MAX_ENTRIES:], ensure_ascii=False, indent=1), encoding='utf-8')
                tmp.replace(self.path)
            except OSError as e:
                logger.warning(f"App memory not saved: {e}")


# ── Recipes with a blank ──

_SLOT = re.compile(r'\{(\d+)\}')


# Whether an entry holds a recipe with a blank that may run: it worked, has
# a pattern and steps, and was marked as a run of the whole request (an
# entry without the mark may have left a plan's earlier steps out).
def _runnable_slots(entry) -> bool:
    slots = entry.get('slots') if isinstance(entry, dict) else None
    return (isinstance(slots, dict) and bool(entry.get('worked')) and bool(slots.get('steps'))
            and isinstance(slots.get('pattern'), str) and slots.get('whole_request') is True
            and blanks_between_fixed_words(slots['pattern']))


# Whether every blank of a pattern has a fixed word right before and right
# after it: a blank at the start or end ("type {1}", "{1} in notepad") has
# nothing to stop it, and would swallow "in Word" or "don't write" into the
# value. Two blanks side by side count as unbounded too.
def blanks_between_fixed_words(pattern: str) -> bool:
    parts = _SLOT.split(pattern or '')           # fixed text, blank number, fixed text, ...
    if len(parts) < 3:
        return False
    fixed_parts = parts[0::2]
    return all(re.search(r'\w', part) for part in fixed_parts)


# The request and its steps with the changing text left blank: for "write
# hello world in notepad" done with a set_text of "hello world",
# {'pattern': 'write {1} in notepad', 'steps': [set_text "{1}"]}. A step's text
# or option of 3 characters or more that is a whole-word part of the sentence
# (ignoring case) becomes a blank, numbered in the order of the sentence. A
# step's name never does: a control's name is the path, not the input. None
# when no step's text is in the sentence, the sentence is only blanks, or a
# step that stays fixed holds a word of a blank (search "Dana", then click
# "Dana Cohen": that click depends on the value, and replayed for another
# name it would pick the same person), or a blank isn't between fixed words
# ("type {1}": nothing would end the value when it is read back).
def with_slots(sentence: str, steps: List[dict]) -> Optional[dict]:
    sentence = ' '.join((sentence or '').split())
    wanted = {}                                  # lower-cased text → the text
    for step in steps:
        for field in ('text', 'option'):
            value = step.get(field)
            if isinstance(value, str) and len(value.strip()) >= MIN_SLOT_TEXT:
                wanted.setdefault(' '.join(value.split()).lower(), value)
    # The longest first, so a short text inside a longer one doesn't split it.
    spans = {}                                   # lower-cased text → (start, end) in the sentence
    for text in sorted(wanted, key=len, reverse=True):
        for found in re.finditer(rf'(?<!\w){re.escape(text)}(?!\w)', sentence, re.IGNORECASE):
            if all(found.end() <= start or found.start() >= end for start, end in spans.values()):
                spans[text] = (found.start(), found.end())
                break
    if not spans:
        return None
    order = sorted(spans, key=lambda text: spans[text][0])
    number = {text: n for n, text in enumerate(order, 1)}
    pattern, at = '', 0
    for text in order:
        start, end = spans[text]
        pattern += sentence[at:start] + '{%d}' % number[text]
        at = end
    pattern = (pattern + sentence[at:]).strip(' .!?,;:')
    if not blanks_between_fixed_words(pattern):
        return None

    def blank(value):
        key = ' '.join(value.split()).lower() if isinstance(value, str) else ''
        return '{%d}' % number[key] if key in number else value
    blanked = [{**step, **{field: blank(step[field]) for field in ('text', 'option') if field in step}}
               for step in steps]
    if _fixed_text_holds_a_blank(blanked, order):
        return None
    return {'pattern': pattern, 'steps': blanked}


# Fields of a step that say what it is, never what it acts on.
_NOT_FIXED_TEXT = ('action', 'role', 'risk')


# Whether a step's fixed text (its control's name, a text or option that
# stayed as it was, a drop target...) shares a word with a blank's value.
def _fixed_text_holds_a_blank(blanked_steps: List[dict], values: List[str]) -> bool:
    value_words = set().union(*(_words(value) for value in values))
    for step in blanked_steps:
        for field, text in step.items():
            if field in _NOT_FIXED_TEXT or not isinstance(text, str) or _SLOT.fullmatch(text):
                continue
            if _words(text) & value_words:
                return True
    return False


# How many blanks a recipe's pattern has.
def slot_count(entry: dict) -> int:
    return len(set(_SLOT.findall((entry.get('slots') or {}).get('pattern') or '')))


# The recipe's steps with `values` in the blanks (value 1 in {1}). ValueError
# when a step wants a blank the values don't have.
def fill(entry: dict, values: List[str]) -> List[dict]:
    def put(match):
        index = int(match.group(1)) - 1
        if not 0 <= index < len(values):
            raise ValueError(f"no value for blank {match.group(1)}")
        return values[index]
    return [{**step, **{field: _SLOT.sub(put, step[field]) for field in ('text', 'option')
                        if isinstance(step.get(field), str)}}
            for step in (entry.get('slots') or {}).get('steps') or []]


# Spaces and spoken punctuation around a blank's value, never part of it.
EDGE_PUNCTUATION = ' \t\n.,!?;:'


# The pattern as a regular expression over a spoken sentence: its fixed
# words literally, in order, with anything but letters and digits between
# them, and each blank one group. `lazy`: each blank takes as few words as
# it can (else as many).
def _pattern_regex(pattern: str, lazy: bool) -> tuple:
    parts = _SLOT.split(pattern)              # fixed text, blank number, fixed text, ...
    regex, numbers = r'^\W*', []
    for index, part in enumerate(parts):
        if index % 2:
            regex += r'(.+?)' if lazy else r'(.+)'
            numbers.append(int(part))
            continue
        words = re.findall(r'\w+', part)
        if not words:
            if 0 < index < len(parts) - 1:
                regex += r'\W+'              # two blanks side by side
            continue
        fixed = r'\W+'.join(re.escape(word) for word in words)
        regex += (r'\W+' if index > 0 else '') + fixed + (r'\W+' if index < len(parts) - 1 else '')
    return re.compile(regex + r'\W*$', re.IGNORECASE), numbers


# The values for a recipe's blanks, read off the sentence: the whole sentence
# must have the pattern's shape (its fixed words all there, in place, nothing
# before or after: "don't write X in notepad" and "write X in notepad and
# email it" don't fit "write {1} in notepad"). Each value comes back as said
# ("Shopping List"), in the order of the blank numbers. None when the
# sentence doesn't fit, a blank would be empty, the blanks could be split
# two ways ("send go to the shop to Dana" for "send {1} to {2}"): a guess, a
# blank isn't between fixed words, or a value holds one of the pattern's own
# words or a joining word ("good morning to Avi and" for "send {1} to Dana").
def values_from_pattern(pattern: str, sentence: str) -> Optional[List[str]]:
    if not isinstance(pattern, str) or not blanks_between_fixed_words(pattern) or not (sentence or '').strip():
        return None
    readings = []
    for lazy in (True, False):
        regex, numbers = _pattern_regex(pattern, lazy)
        found = regex.match(sentence)
        if not found:
            return None
        values = [value.strip(EDGE_PUNCTUATION) for value in found.groups()]
        if not all(re.search(r'\w', value) for value in values):
            return None
        by_number = {}
        for number, value in zip(numbers, values):
            if by_number.setdefault(number, value) != value:
                return None                    # the same blank twice, two texts
        readings.append([by_number[number] for number in sorted(by_number)])
    if readings[0] != readings[1] or any(_holds_a_part_of_its_own(pattern, value) for value in readings[0]):
        return None
    return readings[0]


# Whether a value read into a blank holds more than the blank's text: one of
# the pattern's fixed words ("to" in "good morning to Avi and" for "send {1}
# to Dana") or a word that joins or negates (policy.JOINING_WORDS).
def _holds_a_part_of_its_own(pattern: str, value: str) -> bool:
    from ..utils import normalize_spoken
    from .policy import JOINING_WORDS
    fixed_words = set(normalize_spoken(_SLOT.sub(' ', pattern)).split())
    return bool(set(normalize_spoken(value).split()) & (fixed_words | JOINING_WORDS))


# How a past entry reads to the AI: "play daily mix 6 on spotify → click link
# “Daily Mix 6”; click button “Play Daily Mix 6” (worked)".
def describe(entry: dict) -> str:
    steps = '; '.join(step_line(s) for s in entry.get('steps') or []) or 'no steps'
    outcome = 'worked' if entry.get('worked') else f"got stuck: {entry.get('stuck') or 'it did not work'}"
    return f"{entry.get('said', '')} → {steps} ({outcome})"


def step_line(step: dict) -> str:
    action, target = step.get('action'), f"{step.get('role') or 'control'} “{step.get('name', '')}”"
    if action == 'set_text':
        return f"write “{step.get('text', '')}” in {target}"
    if action == 'select':
        return f"choose “{step.get('option', '')}” in {target}"
    if action in ('check', 'uncheck'):
        return f"turn {'on' if action == 'check' else 'off'} {target}"
    if action == 'toggle':
        return f"switch {target}"
    if action == 'close_app':
        return 'close the app'
    return f"click {target}"
