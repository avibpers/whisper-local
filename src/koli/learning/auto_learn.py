# learning/auto_learn.py
# Phase 3 self-learning: mines recurring mishearings and domain words from
# trusted train clips (both night-pass agreements and Smart Correction diffs),
# gates every candidate on the 30% holdout set, applies winners automatically
# for a 7-day trial, and rolls them back if your fix rate rises.
# Nothing ever learns from holdout clips, and nothing can unlearn your own
# vocabulary. Design: docs/design/self-learning.md › Phase 3.

import collections
import datetime
import difflib
import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from ..practice import align, findings
from ..utils import normalize_spoken
from .clips import is_cloud_clip

logger = logging.getLogger(__name__)

STATE_FILE = 'auto_learn.json'

# ── Thresholds ───────────────────────────────────────────────────────────────

MIN_CLIPS = 3                 # independent train clips required before proposing an item
MIN_MISS_RATE = 0.20          # a favored word must be missed at least 20% of the times you say it
MAX_PER_TRIAL = 10            # cap per trial batch so attribution stays clear
TRIAL_DAYS = 7                # how long a new batch is watched before promotion
MIN_TRIAL_CLIPS = 20          # minimum typed dictations before judging a trial
ROLLBACK_MARGIN = 3.0         # fixes per 100 dictations above baseline triggers rollback
RUN_INTERVAL_HOURS = 12       # minimum time between automatic mining runs
MIC_DROP_WARN_PCT = 5.0       # false-drop % above which a mic is flagged
MIC_WARN_MIN_CLIPS = 20       # don't warn on mics with only a handful of clips

# Simple English inflection suffixes: grammar diffs like need→needs or
# setting→settings must never become static corrections or favored words.
_EN_SUFFIXES = ('s', 'es', 'ed', 'd', 'ing', 'er', 'est', 'ly')
_LATIN_WORD = re.compile(r'^[a-z]+$')


def _is_simple_inflection(src: str, dst: str) -> bool:
    a, b = src.lower().strip(), dst.lower().strip()
    if not (_LATIN_WORD.fullmatch(a) and _LATIN_WORD.fullmatch(b)):
        return False
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 3:
        return False
    for suf in _EN_SUFFIXES:
        if long == short + suf:
            return True
        if short.endswith('e') and long == short[:-1] + suf:
            return True
        if short.endswith('y') and long == short[:-1] + 'i' + suf:
            return True
    return False


# Normalised token set of every word the user already owns (hotwords, learned
# terms, correction targets). Used to prevent vocabulary-free night teachers
# from unlearning user names like "Perspective" → "prospective".
def _known_word_set(hotwords: list, corrections: dict, learned_items: list) -> set:
    words = set()
    for w in hotwords or []:
        for _, norm in align.tokens(str(w)):
            words.add(norm)
    for target in (corrections or {}).keys():
        for _, norm in align.tokens(str(target)):
            words.add(norm)
    for item in learned_items or []:
        for _, norm in align.tokens(str(item.get('term') or '')):
            words.add(norm)
    return words


# True when `norm` looks like a near-miss of a word the user already knows
# (e.g. teacher heard "prospective" where user already owns "Perspective").
def _conflicts_with_known(norm: str, known_words: set) -> bool:
    if not norm or norm in known_words:
        return False
    if len(norm) < 5:
        return False
    for k in known_words:
        if abs(len(k) - len(norm)) <= 2 and difflib.SequenceMatcher(a=norm, b=k).ratio() >= 0.82:
            return True
    return False


def _candidate_key(item: dict) -> tuple:
    heard = tuple(sorted(str(h).lower() for h in item.get('heard') or []))
    return (item.get('kind', ''), item.get('language') or '',
            str(item.get('term', '')).lower(),
            heard if item.get('kind') == 'correction' else ())


def _key_str(key: tuple) -> str:
    return json.dumps(list(key), ensure_ascii=False)


# ── Mining candidates from train clips ───────────────────────────────────────

# Extracts candidate favored words and corrections from `train` clips only.
# Combines two sources:
#   1. Local clips where Night Pass teachers agreed on different words.
#   2. Smart Correction diffs (`ai.changes`) for non-grammar domain/compound fixes
#      (works for both Cloud AI and local dictations).
def mine_candidates(records: list, hotwords: list = (), corrections: dict = None,
                    learned_items: list = (), rejected_keys: set = (),
                    min_clips: int = MIN_CLIPS) -> tuple:
    known_words = _known_word_set(hotwords, corrections or {}, learned_items)
    said_again = {(r.get('signals') or {}).get('repeats') for r in records} - {None}

    # Track independent clip IDs supporting each candidate so one long clip
    # repeating a word 3 times never satisfies `min_clips`.
    evidence = collections.defaultdict(set)    # candidate_key -> set(clip_id)
    meta = {}                                  # candidate_key -> candidate dict
    # Total train clips containing each normalised word (by language), used to
    # compute miss rate so ordinary words like "now" or "work" are never favored.
    word_freq = collections.defaultdict(int)   # (lang, norm) -> clip count
    mined_clip_ids = []

    def record_candidate(kind: str, language: str, term: str, clip_id: str,
                         heard: tuple = (), source_tag: str = 'night'):
        term = findings.term_of(term) if kind == 'favored' else findings.clean(term)
        if not term:
            return
        if kind == 'favored' and "'" in term and any(term.lower().endswith(s) for s in ("'re", "'t", "'ll", "'ve", "'m", "'d")):
            return
        norm_terms = [n for _, n in align.tokens(term)]
        if not norm_terms or all(findings.is_common(n, language) for n in norm_terms):
            return
        if kind == 'favored' and len(norm_terms) == 1 and _conflicts_with_known(norm_terms[0], known_words):
            return
        cand = {
            'kind': kind, 'language': language, 'term': term,
            'heard': list(heard), 'profile': '', 'source': 'auto',
            'origin': source_tag,
        }
        key = _candidate_key(cand)
        if _key_str(key) in rejected_keys:
            return
        evidence[key].add(clip_id)
        meta.setdefault(key, cand)

    for r in records:
        if r.get('split') != 'train' or r.get('outcome') != 'typed':
            continue
        clip_id = r.get('id')
        if not clip_id or clip_id in said_again:
            continue

        # Count word frequency across all typed train clips for miss-rate filtering.
        clip_lang = (r.get('night') or {}).get('language') or r.get('language') or ''
        ref_for_freq = (r.get('night') or {}).get('text') or r.get('final_text') or (r.get('live') or {}).get('text', '')
        for norm in {n for _, n in align.tokens(ref_for_freq)}:
            word_freq[(clip_lang, norm)] += 1

        # Source 1: Night Pass trusted `differs` on local clips.
        night = r.get('night') or {}
        if not is_cloud_clip(r) and r.get('trust') == 'agreement' and night.get('verdict') == 'differs':
            live_text = (r.get('live') or {}).get('text', '')
            ref_text = night.get('text', '')
            lang = night.get('language') or r.get('language') or ''
            if live_text and ref_text:
                if not r.get('distilled_at'):
                    mined_clip_ids.append(clip_id)
                comp = align.compare(ref_text, live_text)
                for span in comp.get('spans', []):
                    # Protect user's known vocabulary: if live wrote a word the
                    # user owns, the vocabulary-free teachers are likely wrong.
                    if any(h in known_words for h in span['heard_norm']):
                        continue
                    expected = [findings.clean(w) for w in span['expected']]
                    for word, norm in zip(expected, span['expected_norm']):
                        if word and not findings.is_common(norm, lang):
                            record_candidate('favored', lang, word, clip_id, source_tag='night')
                    if span['status'] != align.WRONG or not span['heard_norm']:
                        continue
                    if all(findings.is_common(n, lang) for n in span['expected_norm']):
                        continue
                    if all(findings.is_common(n, lang) for n in span['heard_norm']):
                        continue
                    if len(expected) > findings.MAX_CORRECTION_WORDS or len(span['heard_norm']) > findings.MAX_HEARD_WORDS:
                        continue
                    canonical = ' '.join(expected).strip()
                    heard_str = ' '.join(span['heard_norm']).strip()
                    if canonical and heard_str and normalize_spoken(canonical) != heard_str:
                        if not _is_simple_inflection(heard_str, canonical):
                            record_candidate('correction', lang, canonical, clip_id,
                                             heard=(heard_str,), source_tag='night')

        # Source 2: Smart Correction `ai.changes` (Cloud AI and local clips).
        ai = r.get('ai') or {}
        if ai.get('kind') in ('correct', 'grammar') and ai.get('changes'):
            lang = clip_lang
            if not lang:
                continue
            if not r.get('distilled_at') and clip_id not in mined_clip_ids:
                mined_clip_ids.append(clip_id)
            for ch in ai['changes']:
                src = str(ch.get('from') or '').strip()
                dst = str(ch.get('to') or '').strip()
                if not src or not dst:
                    continue
                src_tokens = [n for _, n in align.tokens(src)]
                dst_tokens = [n for _, n in align.tokens(dst)]
                if not src_tokens or not dst_tokens or src_tokens == dst_tokens:
                    continue
                if all(findings.is_common(n, lang) for n in dst_tokens):
                    continue
                if all(findings.is_common(n, lang) for n in src_tokens):
                    continue
                if len(src_tokens) == 1 and len(dst_tokens) == 1 and _is_simple_inflection(src_tokens[0], dst_tokens[0]):
                    continue
                # Domain compounds ("ג'מבו מייל" -> "ג'מבומייל", "right click" -> "right-click")
                # or non-common word fixes.
                if len(dst_tokens) <= findings.MAX_CORRECTION_WORDS and len(src_tokens) <= findings.MAX_HEARD_WORDS:
                    record_candidate('correction', lang, dst, clip_id,
                                     heard=(src.lower(),), source_tag='ai')
                if len(dst_tokens) == 1:
                    record_candidate('favored', lang, dst, clip_id, source_tag='ai')

    candidates = []
    for key, clips in evidence.items():
        if len(clips) < min_clips:
            continue
        cand = dict(meta[key])
        if cand['kind'] == 'favored':
            norm_terms = [n for _, n in align.tokens(cand['term'])]
            seen = max(len(clips), *(word_freq.get((cand['language'], n), 0) for n in norm_terms))
            miss_rate = len(clips) / seen if seen else 0.0
            if miss_rate < MIN_MISS_RATE:
                continue
            cand['miss_rate'] = round(miss_rate, 2)
        cand['count'] = len(clips)
        if cand['kind'] == 'correction':
            cand['reason'] = f"Auto-learned from {len(clips)} clips ({cand['origin']})"
        else:
            cand['reason'] = f"Missed {len(clips)} times ({int(cand['miss_rate'] * 100)}% miss rate, {cand['origin']})"
        candidates.append(cand)

    candidates = findings.drop_known(candidates, hotwords, corrections or {}, learned_items)
    candidates.sort(key=lambda c: (-c['count'], c['kind'], c['term'].lower()))
    return candidates, mined_clip_ids


# ── Holdout gate ─────────────────────────────────────────────────────────────

# Reference text for a holdout clip, or '' when it has no trusted label.
def _holdout_reference(record: dict) -> tuple:
    if record.get('split') != 'holdout' or record.get('outcome') != 'typed':
        return '', '', ''
    live = (record.get('live') or {}).get('text', '')
    if not live:
        return '', '', ''
    night = record.get('night') or {}
    if not is_cloud_clip(record) and record.get('trust') == 'agreement' and night.get('text'):
        lang = night.get('language') or record.get('language') or ''
        return lang, live, night['text']
    if record.get('trust') == 'cloud' or is_cloud_clip(record):
        ref = record.get('final_text') or live
        return record.get('language') or '', live, ref
    return '', '', ''


# Evaluates every candidate against the held-back 30% split.
#   - Corrections must strictly improve >= 1 holdout clip and regress 0.
#   - Favored words must appear in >= 1 holdout reference and regress 0 clips
#     under `word_snap.snap_to_words`.
def gate_on_holdout(candidates: list, records: list) -> tuple:
    from ..text_postprocess import _apply_corrections
    from ..word_snap import snap_to_words

    by_lang = collections.defaultdict(list)
    ref_vocab = collections.defaultdict(set)
    for r in records:
        lang, live, ref = _holdout_reference(r)
        if not live or not ref:
            continue
        by_lang[lang].append((live, ref))
        for _, norm in align.tokens(ref):
            ref_vocab[lang].add(norm)

    passed, failed = [], []
    for cand in candidates:
        lang = cand.get('language') or ''
        clips = by_lang.get(lang, [])
        if not clips:
            failed.append({**cand, 'gate_reason': 'no holdout clips for language'})
            continue

        if cand['kind'] == 'correction':
            corr = {cand['term']: cand['heard']}
            fixed, broken = 0, 0
            for live, ref in clips:
                after = _apply_corrections(live, corr)
                if after == live:
                    continue
                before_acc = align.compare(ref, live)['accuracy']
                after_acc = align.compare(ref, after)['accuracy']
                if after_acc > before_acc:
                    fixed += 1
                elif after_acc < before_acc:
                    broken += 1
            if fixed >= 1 and broken == 0:
                passed.append({**cand, 'holdout_fixed': fixed, 'holdout_broken': 0})
            else:
                failed.append({**cand, 'holdout_fixed': fixed, 'holdout_broken': broken,
                               'gate_reason': 'regressed holdout' if broken else 'no holdout improvement'})

        elif cand['kind'] == 'favored':
            term_norms = [n for _, n in align.tokens(cand['term'])]
            if not term_norms or not all(n in ref_vocab.get(lang, set()) for n in term_norms):
                failed.append({**cand, 'gate_reason': 'not seen in holdout references'})
                continue
            fixed, broken = 0, 0
            for live, ref in clips:
                after = snap_to_words(live, [cand['term']])
                if after == live:
                    continue
                before_acc = align.compare(ref, live)['accuracy']
                after_acc = align.compare(ref, after)['accuracy']
                if after_acc > before_acc:
                    fixed += 1
                elif after_acc < before_acc:
                    broken += 1
            if broken == 0:
                passed.append({**cand, 'holdout_fixed': fixed, 'holdout_broken': 0})
            else:
                failed.append({**cand, 'holdout_fixed': fixed, 'holdout_broken': broken,
                               'gate_reason': 'word_snap regressed holdout'})

    passed.sort(key=lambda c: (-c.get('holdout_fixed', 0), -c.get('count', 0), c['kind']))
    return passed, failed


# ── Fix-rate & mic health metrics ────────────────────────────────────────────

# Fixes per 100 typed dictations (repeats + after-drops) inside [start, end].
def fix_rate(records: list, start: datetime.datetime, end: datetime.datetime) -> tuple:
    lo = start.isoformat(timespec='seconds')
    hi = end.isoformat(timespec='seconds')
    typed, fixes = 0, 0
    for r in records:
        ts = r.get('ts') or ''
        if not (lo <= ts <= hi) or r.get('outcome') != 'typed':
            continue
        typed += 1
        sig = r.get('signals') or {}
        if sig.get('repeats') or sig.get('after_drop'):
            fixes += 1
    rate = round(100.0 * fixes / typed, 2) if typed else 0.0
    return rate, typed, fixes


# Per-microphone false-drop summary over the last `days` days.
def mic_health(records: list, now: datetime.datetime, days: int = 30) -> list:
    since = (now - datetime.timedelta(days=days)).isoformat(timespec='seconds')
    by_mic = collections.defaultdict(lambda: {'total': 0, 'dropped': 0, 'false_drops': 0})
    for r in records:
        if (r.get('ts') or '') < since:
            continue
        mic = r.get('mic') or 'Default'
        entry = by_mic[mic]
        entry['total'] += 1
        outcome = str(r.get('outcome') or '')
        if outcome.startswith('dropped'):
            entry['dropped'] += 1
            if (r.get('night') or {}).get('verdict') == 'speech':
                entry['false_drops'] += 1
        elif (r.get('signals') or {}).get('after_drop'):
            entry['false_drops'] += 1
    out = []
    for mic, d in by_mic.items():
        if d['total'] < 5:
            continue
        pct = round(100.0 * d['false_drops'] / d['total'], 1)
        out.append({'mic': mic, **d, 'false_drop_pct': pct,
                    'warn': d['total'] >= MIC_WARN_MIN_CLIPS and pct >= MIC_DROP_WARN_PCT})
    out.sort(key=lambda m: -m['total'])
    return out


# ── AutoLearner controller ───────────────────────────────────────────────────

class AutoLearner:
    def __init__(self, recorder, vocab_provider: Callable[[], object],
                 on_vocab_changed: Optional[Callable[[], None]] = None,
                 state_path: Optional[Path] = None,
                 clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        self.recorder = recorder
        self.store = recorder.store
        self._vocab_provider = vocab_provider
        self._on_vocab_changed = on_vocab_changed
        self.state_path = Path(state_path) if state_path else (self.store.folder / STATE_FILE)
        self._clock = clock
        self._lock = threading.Lock()

    # ── Persistent state ────────────────────────────────────────────────────

    def _load(self) -> dict:
        default = {'version': 1, 'last_run': None, 'trials': [], 'rejected': []}
        try:
            if self.state_path.exists():
                loaded = json.loads(self.state_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    default.update({k: loaded[k] for k in default if k in loaded})
        except (OSError, ValueError) as e:
            logger.warning(f"Couldn't read {STATE_FILE}: {e}")
        return default

    def _save(self, state: dict):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, self.state_path)

    def _user_vocab(self) -> tuple:
        cfg = getattr(self.recorder.cm, 'config', None) or {}
        hotwords = (cfg.get('whisper') or {}).get('hotwords') or []
        corrections = (cfg.get('postprocess') or {}).get('corrections') or {}
        vocab = self._vocab_provider()
        learned = vocab.items() if vocab is not None else []
        return hotwords, corrections, learned

    # ── Trial monitoring & rollback ─────────────────────────────────────────

    # Checks any active trial against the 7-day fix-rate gate. Rolls back
    # automatically if the fix rate rose; promotes once the trial completes.
    def check_trials(self) -> list:
        with self._lock:
            state = self._load()
            records = self.store.records()
            now = self._clock()
            changed = []
            for trial in state['trials']:
                if trial.get('status') != 'active':
                    continue
                started = datetime.datetime.fromisoformat(trial['started_at'])
                ends = datetime.datetime.fromisoformat(trial['ends_at'])
                rate, clips, fixes = fix_rate(records, started, now)
                trial['trial_fix_rate'] = rate
                trial['trial_clips'] = clips
                trial['trial_fixes'] = fixes
                baseline = float(trial.get('baseline_fix_rate') or 0.0)
                worse = clips >= MIN_TRIAL_CLIPS and rate > baseline + ROLLBACK_MARGIN
                if worse:
                    self._apply_rollback(trial, state, now,
                                         f"Fix rate rose from {baseline:.1f} to {rate:.1f} per 100 dictations")
                    changed.append(trial['id'])
                elif now >= ends and clips >= MIN_TRIAL_CLIPS:
                    trial['status'] = 'promoted'
                    trial['resolved_at'] = now.isoformat(timespec='seconds')
                    trial['reason'] = f"Passed 7-day trial ({rate:.1f} vs {baseline:.1f} fixes/100)"
                    logger.info(f"Auto-learn trial {trial['id']} promoted ({trial['reason']})")
                    changed.append(trial['id'])
            self._save(state)
        if changed and self._on_vocab_changed:
            self._on_vocab_changed()
        return changed

    def _apply_rollback(self, trial: dict, state: dict, now: datetime.datetime, reason: str):
        vocab = self._vocab_provider()
        if vocab is not None and trial.get('item_ids'):
            vocab.delete(trial['item_ids'])
        rejected = set(state.get('rejected') or [])
        for item in trial.get('items') or []:
            rejected.add(_key_str(_candidate_key(item)))
        state['rejected'] = sorted(rejected)
        trial['status'] = 'rolled_back'
        trial['resolved_at'] = now.isoformat(timespec='seconds')
        trial['reason'] = reason
        logger.warning(f"Auto-learn trial {trial['id']} rolled back: {reason}")

    # Manual undo from the Training screen.
    def rollback_trial(self, trial_id: str) -> dict:
        with self._lock:
            state = self._load()
            now = self._clock()
            for trial in state['trials']:
                if trial.get('id') == trial_id:
                    if trial.get('status') == 'rolled_back':
                        return trial
                    self._apply_rollback(trial, state, now, 'Undone by user')
                    self._save(state)
                    if self._on_vocab_changed:
                        self._on_vocab_changed()
                    return trial
        raise ValueError(f"Unknown trial: {trial_id}")

    # ── Mining & applying a new batch ───────────────────────────────────────

    # Runs only if enough time has passed since the last run.
    def maybe_run(self) -> dict:
        state = self._load()
        last = state.get('last_run')
        if last:
            try:
                elapsed = (self._clock() - datetime.datetime.fromisoformat(last)).total_seconds()
                if elapsed < RUN_INTERVAL_HOURS * 3600:
                    self.check_trials()
                    return {'skipped': True, 'reason': 'recent'}
            except ValueError:
                pass
        return self.run_once()

    # Checks active trials, then mines & gates new candidates if no trial is active.
    def run_once(self) -> dict:
        if not self.recorder.enabled():
            return {'skipped': True, 'reason': 'off'}
        self.check_trials()
        with self._lock:
            state = self._load()
            now = self._clock()
            state['last_run'] = now.isoformat(timespec='seconds')
            if any(t.get('status') == 'active' for t in state['trials']):
                self._save(state)
                return {'skipped': True, 'reason': 'trial_active'}

            records = self.store.records()
            hotwords, corrections, learned = self._user_vocab()
            rejected = set(state.get('rejected') or [])
            candidates, mined_ids = mine_candidates(records, hotwords, corrections, learned, rejected)
            passed, failed = gate_on_holdout(candidates, records)
            chosen = passed[:MAX_PER_TRIAL]

            added_trial = None
            if chosen:
                vocab = self._vocab_provider()
                trial_id = f"auto-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
                before_ids = {i['id'] for i in vocab.items()} if vocab is not None else set()
                if vocab is not None:
                    vocab.add(chosen, session=trial_id)
                after_items = [i for i in (vocab.items() if vocab is not None else []) if i['id'] not in before_ids]
                if after_items:
                    base_rate, base_clips, _ = fix_rate(records, now - datetime.timedelta(days=TRIAL_DAYS), now)
                    added_trial = {
                        'id': trial_id,
                        'started_at': now.isoformat(timespec='seconds'),
                        'ends_at': (now + datetime.timedelta(days=TRIAL_DAYS)).isoformat(timespec='seconds'),
                        'status': 'active',
                        'item_ids': [i['id'] for i in after_items],
                        'items': [{'kind': c['kind'], 'language': c['language'], 'term': c['term'],
                                   'heard': c.get('heard', []), 'count': c.get('count', 0),
                                   'holdout_fixed': c.get('holdout_fixed', 0)} for c in chosen],
                        'baseline_fix_rate': base_rate,
                        'baseline_clips': base_clips,
                        'trial_fix_rate': None,
                        'trial_clips': 0,
                        'resolved_at': None,
                        'reason': '',
                    }
                    state['trials'].append(added_trial)
                    logger.info(f"Auto-learn started trial {trial_id} with {len(after_items)} item(s)")

            if mined_ids:
                self.store.update_many(mined_ids, {'distilled_at': now.isoformat(timespec='seconds')})
            self._save(state)

        if added_trial and self._on_vocab_changed:
            self._on_vocab_changed()
        return {
            'candidates': len(candidates),
            'passed': len(passed),
            'rejected': len(failed),
            'applied': len(added_trial['item_ids']) if added_trial else 0,
            'trial': added_trial,
            'distilled': len(mined_ids),
        }

    # ── Status for the Training screen ──────────────────────────────────────

    def status(self) -> dict:
        state = self._load()
        records = self.store.records()
        now = self._clock()
        trials = list(reversed(state.get('trials') or []))
        active = next((t for t in trials if t.get('status') == 'active'), None)
        if active is not None:
            started = datetime.datetime.fromisoformat(active['started_at'])
            ends = datetime.datetime.fromisoformat(active['ends_at'])
            rate, clips, _ = fix_rate(records, started, now)
            active = {**active, 'trial_fix_rate': rate, 'trial_clips': clips,
                      'days_left': max(0, (ends - now).days + (1 if (ends - now).seconds > 0 else 0))}
        recent = [t for t in trials if t.get('status') != 'active'][:5]
        promoted_items = sum(len(t.get('item_ids') or []) for t in trials if t.get('status') == 'promoted')
        return {
            'last_run': state.get('last_run'),
            'active_trial': active,
            'recent_trials': recent,
            'promoted_items': promoted_items,
            'rejected_count': len(state.get('rejected') or []),
            'mics': mic_health(records, now),
        }
