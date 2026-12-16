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
            if not isinstance(entry, dict):
                continue
            slots = entry.get('slots')
            if not entry.get('worked') or not isinstance(slots, dict) or not slots.get('steps') \
                    or not isinstance(slots.get('pattern'), str):
                continue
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
        slots = entry.get('slots') if isinstance(entry, dict) else None
        if not isinstance(slots, dict) or not entry.get('worked') or slots.get('pattern') != pattern \
                or str(entry.get('app', '')).lower() != app.lower():
            return None
        return entry

    # ── Writing ──

    # One finished request: `steps` as {'action', 'name', 'role', 'text'?,
    # 'option'?, 'risk'?}; `worked` when it ended done; `stuck` says why not.
    def add(self, app: str, sentence: str, steps: List[dict], worked: bool, stuck: str = '', answer: str = ''):
        entry = {'app': app, 'said': sentence, 'steps': steps, 'worked': worked, 'at': time.time()}
        if stuck:
            entry['stuck'] = stuck
        if answer:
            entry['answer'] = answer[:200]
        slots = with_slots(sentence, steps) if worked else None
        if slots:
            entry['slots'] = slots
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


# The request and its steps with the changing text left blank: for "write
# hello world in notepad" done with a set_text of "hello world",
# {'pattern': 'write {1} in notepad', 'steps': [set_text "{1}"]}. A step's text
# or option of 3 characters or more that is a whole-word part of the sentence
# (ignoring case) becomes a blank, numbered in the order of the sentence. A
# step's name never does: a control's name is the path, not the input. None
# when no step's text is in the sentence, or the sentence is only blanks.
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
    if not re.search(r'\w', _SLOT.sub('', pattern)):
        return None

    def blank(value):
        key = ' '.join(value.split()).lower() if isinstance(value, str) else ''
        return '{%d}' % number[key] if key in number else value
    return {'pattern': pattern,
            'steps': [{**step, **{field: blank(step[field]) for field in ('text', 'option') if field in step}}
                      for step in steps]}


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


# The model's values as the person's own words: each value's words must
# appear in the request, one after another and in the order of the blanks, and
# each comes back as the request wrote it ("Shopping List!" stays as said).
# None when a value is empty or has a word that isn't in the request there:
# the model never invents the text.
def values_from_sentence(sentence: str, values) -> Optional[List[str]]:
    if not isinstance(values, list) or not values:
        return None
    tokens = [(m.group().lower(), m.start(), m.end()) for m in re.finditer(r'\w+', sentence or '')]
    taken, found = 0, []
    for value in values:
        words = re.findall(r'\w+', value.lower()) if isinstance(value, str) else []
        if not words:
            return None
        for start in range(taken, len(tokens) - len(words) + 1):
            if [token[0] for token in tokens[start:start + len(words)]] == words:
                found.append(sentence[tokens[start][1]:tokens[start + len(words) - 1][2]])
                taken = start + len(words)
                break
        else:
            return None
    return found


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
