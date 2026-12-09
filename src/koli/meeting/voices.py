# meeting/voices.py
# Every voice Koli has heard on a call, kept across meetings in voices.json
# beside the meetings folder. Each voice has a permanent id ("v-3f9a2c1b7e04")
# that meeting files point to, so one person can be followed through every
# meeting (search, analysis, an LLM's notes) whether or not they have a name.
# A meeting that ends refines the voices it heard and adds the new ones; a
# name, when you give one, is just a label on the id. Your own voice on the
# meeting microphone is one of them, marked as yours ("self"): "You" chunks
# are checked against it so the call leaking into a headset isn't you.
# Local only.

import datetime
import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Iterable, Optional

import numpy as np

from ..utils import get_user_app_data_path

logger = logging.getLogger(__name__)

FILE = 'voices.json'
# Cosine for a speaker to be a known voice. A firm voiceprint (built from a
# few chunks) is trusted from MATCH; a speaker's first chunk is a noisy
# sample, so it needs FIRST_MATCH. On a real Meet the three people's
# voiceprints were 0.12-0.30 apart and one person split in two was 0.86.
MATCH = 0.5
FIRST_MATCH = 0.65
# A call app names people its own way (WhatsApp's contact "ערן ג'מבו מייל"
# for the saved "Eran Ronen"): names in different alphabets can't be
# compared, so such a voice may still be one of them, but only from this much
# further up. Measured on a WhatsApp group call (2026-12-09): a speaker's
# voiceprint scored 0.87 against their own saved voice and 0.41-0.52
# against the other person's.
OTHER_NAME_GAP = 0.1
_ALPHABETS = (('hebrew', 0x0590, 0x05FF), ('arabic', 0x0600, 0x06FF), ('cyrillic', 0x0400, 0x04FF))
_DEFAULT_NAME = re.compile(r'^Speaker \d+$')


def voices_path() -> Path:
    return Path(get_user_app_data_path()) / FILE


# "Speaker 3" is a name Koli gave; anything else is one you chose.
def is_default_name(name: str) -> bool:
    return bool(_DEFAULT_NAME.match(str(name or '')))


# Whether a saved voice named `saved` can be one of `names` (the people a
# call says are in it, or a speaker's own name): the same name, or one is
# the start of the other ("Eran" and "Eran Ronen"; not "Eran Cohen"). An
# unnamed voice can be anyone, and so can every voice when `names` is None.
# Without this a close voice put an absent person's name on a speaker
# ("Ilona" in a call of Eran, Elad and Avi; 2026-11-02).
def name_fits(saved: Optional[str], names: Optional[Iterable[str]]) -> bool:
    if names is None or not saved or is_default_name(saved):
        return True
    words = str(saved).casefold().split()
    for name in names:
        other = str(name or '').casefold().split()
        if not other:
            continue
        shorter, longer = sorted((words, other), key=len)
        if longer[:len(shorter)] == shorter:
            return True
    return False


# The alphabet a name is written in ('hebrew', 'latin', ...), '' for none.
def _alphabet(name: str) -> str:
    for ch in str(name or ''):
        for alphabet, low, high in _ALPHABETS:
            if low <= ord(ch) <= high:
                return alphabet
        if ch.isascii() and ch.isalpha():
            return 'latin'
    return ''


# Whether a saved voice named `saved` can't be checked against `names` at all:
# every name in the call is in another alphabet ("Eran Ronen" against
# WhatsApp's "ערן ג'מבו מייל"). Then only the voice can tell.
def name_unknowable(saved: Optional[str], names: Optional[Iterable[str]]) -> bool:
    if names is None:
        return False
    mine = _alphabet(saved)
    theirs = {_alphabet(n) for n in names if n}
    return bool(mine) and bool(theirs) and mine not in theirs


def new_voice_id() -> str:
    return 'v-' + uuid.uuid4().hex[:12]


def _unit(vec) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


# Voiceprints from another speaker model (meeting.speaker_model changed) have
# another size and can't be compared: such a voice is skipped when matching,
# and refining it starts it over with the new model.
def _same_model(a, b) -> bool:
    return np.shape(a) == np.shape(b)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


class VoiceBook:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else voices_path()
        self._lock = threading.Lock()
        self._voices = None    # [{'id', 'name', 'centroid': ndarray, 'count', 'first_seen', 'last_seen', 'meetings'}]

    # ── File ─────────────────────────────────────────────────────────────────

    # Your voice is saved with `raw: true`: learned from the microphone as it
    # was. One without it (before 2026-10-12) came from noise-reduced, boosted
    # dictations that any processed voice matched (a TV scored as you), so it
    # is forgotten and learned again.
    def _loaded(self) -> list:
        if self._voices is None:
            self._voices = []
            try:
                for v in json.loads(self.path.read_text(encoding='utf-8')).get('voices', []):
                    if not v.get('centroid'):
                        continue
                    if v.get('self') and not v.get('raw'):
                        logger.info(f"Forgot your voiceprint on {v.get('mic') or 'the meeting microphone'}: "
                                    "it was learned from processed audio, so it is learned again")
                        continue
                    self._voices.append({
                        'id': v.get('id') or new_voice_id(), 'name': v.get('name', ''),
                        'centroid': _unit(v['centroid']), 'count': int(v.get('count', 1)),
                        'first_seen': v.get('first_seen', ''), 'last_seen': v.get('last_seen', ''),
                        'meetings': list(v.get('meetings', [])), 'self': bool(v.get('self')),
                        'mic': v.get('mic', '')})
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.warning(f"Saved voices unreadable, starting empty: {e}")
        return self._voices

    def _save(self):
        data = {'voices': [{**{k: v[k] for k in ('id', 'name', 'count', 'first_seen', 'last_seen', 'meetings', 'self', 'mic')},
                            **({'raw': True} if v['self'] else {}),
                            'centroid': [round(float(x), 5) for x in v['centroid']]} for v in self._voices]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(tmp, self.path)

    def _find(self, voice_id: str) -> Optional[dict]:
        return next((v for v in self._loaded() if v['id'] == voice_id), None)

    @staticmethod
    def _public(v: dict) -> dict:
        return {k: v[k] for k in ('id', 'name', 'count', 'first_seen', 'last_seen', 'meetings', 'self', 'mic')}

    # ── What the rest of meeting mode calls ──────────────────────────────────

    # Every saved voice, newest first, without voiceprints.
    def all(self) -> list:
        with self._lock:
            return [self._public(v) for v in sorted(self._loaded(), key=lambda v: v['last_seen'], reverse=True)]

    def get(self, voice_id: str) -> Optional[dict]:
        with self._lock:
            v = self._find(voice_id)
            return self._public(v) if v else None

    # The saved voice a voiceprint belongs to, as {'id', 'name'}, or None.
    # `taken` are voice ids already given to other speakers in this meeting;
    # `first` asks for the stricter bar of a single chunk; `names`, when
    # given, are the people it may be (name_fits): a voice named someone the
    # call doesn't list never matches ("Ilona" in a call of Eran, Elad and
    # Avi; 2026-11-02). A name that can't be compared (name_unknowable,
    # another alphabet) is matched by voice alone, only from a clearly
    # higher bar (OTHER_NAME_GAP) and only when no fitting voice matches.
    def match(self, vec, taken: Iterable[str] = (), first: bool = False,
              names: Optional[Iterable[str]] = None) -> Optional[dict]:
        if vec is None:
            return None
        vec = _unit(vec)
        taken = set(taken)
        names = list(names) if names is not None else None
        bar = FIRST_MATCH if first else MATCH
        with self._lock:
            best, best_sim = None, bar
            other, other_sim = None, bar + OTHER_NAME_GAP
            for v in self._loaded():
                if v['id'] in taken or v['self'] or not _same_model(v['centroid'], vec):
                    continue
                sim = float(np.dot(v['centroid'], vec))
                if name_fits(v.get('name'), names):
                    if sim >= best_sim:
                        best, best_sim = v, sim
                elif sim >= other_sim and name_unknowable(v.get('name'), names):
                    other, other_sim = v, sim
            found = best or other
            return {'id': found['id'], 'name': found['name']} if found else None

    # Keep a speaker's voiceprint (`centroid` from `count` chunks) heard in
    # `meeting_id`: refines `voice_id`, or the saved voice it matches, or
    # starts a new one. Weighted by how much audio each side has. Returns
    # the voice id.
    def keep(self, centroid, count: int, meeting_id: str, voice_id: Optional[str] = None,
             taken: Iterable[str] = (), names: Optional[Iterable[str]] = None) -> str:
        count = max(1, int(count or 1))
        if voice_id is None:
            found = self.match(centroid, taken=taken, names=names)
            voice_id = found['id'] if found else None
        now = _now()
        with self._lock:
            v = self._find(voice_id) if voice_id else None
            if v is None:
                v = {'id': voice_id or new_voice_id(), 'name': '', 'centroid': _unit(centroid), 'count': count,
                     'first_seen': now, 'last_seen': now, 'meetings': [], 'self': False, 'mic': ''}
                self._voices.append(v)
            elif meeting_id and meeting_id in v['meetings']:
                v['last_seen'] = now     # a resumed meeting ending again: its audio already counts
            elif not _same_model(v['centroid'], centroid):
                v['centroid'], v['count'], v['last_seen'] = _unit(centroid), count, now
            else:
                v['centroid'] = _unit(v['centroid'] * v['count'] + _unit(centroid) * count)
                v['count'] += count
                v['last_seen'] = now
            if meeting_id and meeting_id not in v['meetings']:
                v['meetings'].append(meeting_id)
            self._save()
            return v['id']

    # ── Your own voice, one per microphone ───────────────────────────────────
    # Every microphone hears you differently (a camera mic across the desk, a
    # headset boom), so your voiceprint is kept per microphone name. Learned
    # from hotkey dictations (you pressed the key: it is you) and, on the
    # meeting microphone, from what you said while the call was silent.
    # Auto-dictation and "You" in meetings are checked against it. Marked as
    # yours, never matched to a remote speaker.

    def _self_entry(self, mic: str) -> Optional[dict]:
        return next((v for v in self._loaded() if v['self'] and v['mic'] == (mic or '')), None)

    # (voice id, voiceprint, count) of your voice on `mic`, or None.
    def self_voice(self, mic: str = '') -> Optional[tuple]:
        with self._lock:
            v = self._self_entry(mic)
            return (v['id'], v['centroid'].copy(), v['count']) if v else None

    # Add your voice on `mic` (`centroid` from `count` samples). A meeting
    # counts once even if it is resumed and ends again; dictations (no
    # meeting id) always add.
    def keep_self(self, centroid, count: int, meeting_id: str = '', mic: str = '') -> str:
        count = max(1, int(count or 1))
        now = _now()
        with self._lock:
            v = self._self_entry(mic)
            if v is None:
                v = {'id': new_voice_id(), 'name': 'You', 'centroid': _unit(centroid), 'count': count,
                     'first_seen': now, 'last_seen': now, 'meetings': [], 'self': True, 'mic': mic or ''}
                self._voices.append(v)
            elif not _same_model(v['centroid'], centroid):
                v['centroid'], v['count'] = _unit(centroid), count
            elif not meeting_id or meeting_id not in v['meetings']:
                v['centroid'] = _unit(v['centroid'] * v['count'] + _unit(centroid) * count)
                v['count'] += count
            v['last_seen'] = now
            if meeting_id and meeting_id not in v['meetings']:
                v['meetings'].append(meeting_id)
            self._save()
            return v['id']

    def set_name(self, voice_id: str, name: str):
        name = str(name or '').strip()[:40]
        with self._lock:
            v = self._find(voice_id)
            if v is None:
                return
            v['name'] = '' if is_default_name(name) else name
            self._save()

    # Two saved voices that are one person: `from_id` joins `into_id`.
    def merge(self, from_id: str, into_id: str):
        with self._lock:
            source, target = self._find(from_id), self._find(into_id)
            if source is None or target is None or source is target:
                return
            target['centroid'] = _unit(target['centroid'] * target['count'] + source['centroid'] * source['count'])
            target['count'] += source['count']
            target['meetings'] += [m for m in source['meetings'] if m not in target['meetings']]
            target['first_seen'] = min(target['first_seen'], source['first_seen']) or target['first_seen']
            target['name'] = target['name'] or source['name']
            self._voices.remove(source)
            self._save()

    def forget(self, voice_id: str) -> bool:
        with self._lock:
            voices = self._loaded()
            kept = [v for v in voices if v['id'] != voice_id]
            if len(kept) == len(voices):
                return False
            self._voices = kept
            self._save()
        return True
