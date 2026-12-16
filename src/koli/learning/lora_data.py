# learning/lora_data.py
# Prepares the Phase 5 LoRA fine-tuning dataset from kept hotkey clips.
# Only verified clips of the user's own voice (`speaker == 'you'`), with audio
# on disk and a trusted label (Cloud AI or Night Pass agreement), are exported.
# Train and holdout stay strictly separated by each clip's fixed `split`.
# Design: docs/design/self-learning.md › Phase 5.

import collections
import json
from pathlib import Path
from typing import Iterable, Optional

from ..practice.align import tokens
from .clips import is_cloud_clip

MIN_AUDIO_S = 0.5
MAX_AUDIO_S = 29.0            # Whisper's 30 s context window
MIN_TRAIN_CLIPS = 50          # minimum hotkey train clips before LoRA makes sense
DEFAULT_BASE_MODEL = 'openai/whisper-large-v3-turbo'


# Trusted reference text and language for a hotkey clip, or ('', '') if not usable.
def trusted_label(record: dict) -> tuple:
    if record.get('speaker') != 'you' or record.get('outcome') != 'typed':
        return '', ''
    sec = float(record.get('seconds') or 0)
    if sec < MIN_AUDIO_S or sec > MAX_AUDIO_S:
        return '', ''
    if not record.get('audio'):
        return '', ''

    # Cloud AI dictations are trusted directly.
    if record.get('trust') == 'cloud' or is_cloud_clip(record):
        text = (record.get('final_text') or (record.get('live') or {}).get('text') or '').strip()
        lang = (record.get('language') or (record.get('live') or {}).get('info', {}).get('language') or '').strip()
        return (text, lang) if text and lang else ('', '')

    # Local dictations require Night Pass agreement.
    night = record.get('night') or {}
    if record.get('trust') == 'agreement' and night.get('verdict') in ('same', 'differs') and night.get('text'):
        text = str(night['text']).strip()
        lang = str(night.get('language') or record.get('language') or '').strip()
        return (text, lang) if text and lang else ('', '')

    return '', ''


# Summarizes how many hotkey clips are ready for LoRA training right now.
def dataset_stats(store, languages: Optional[Iterable[str]] = None) -> dict:
    allowed = set(languages) if languages else None
    train_by_lang = collections.Counter()
    holdout_by_lang = collections.Counter()
    train_sec, holdout_sec = 0.0, 0.0

    for r in store.records():
        text, lang = trusted_label(r)
        if not text or (allowed and lang not in allowed):
            continue
        path = store.audio_path(r)
        if path is None or not path.exists():
            continue
        sec = float(r.get('seconds') or 0)
        if r.get('split') == 'holdout':
            holdout_by_lang[lang] += 1
            holdout_sec += sec
        else:
            train_by_lang[lang] += 1
            train_sec += sec

    train_total = sum(train_by_lang.values())
    holdout_total = sum(holdout_by_lang.values())
    return {
        'train': train_total,
        'holdout': holdout_total,
        'train_minutes': round(train_sec / 60.0, 1),
        'holdout_minutes': round(holdout_sec / 60.0, 1),
        'by_language': {lang: {'train': train_by_lang[lang], 'holdout': holdout_by_lang[lang]}
                        for lang in sorted(set(train_by_lang) | set(holdout_by_lang))},
        'ready': train_total >= MIN_TRAIN_CLIPS and holdout_total >= 10,
        'min_train': MIN_TRAIN_CLIPS,
    }


# Writes `train.jsonl` and `holdout.jsonl` into `out_dir`, each line holding
# {'id', 'audio', 'text', 'language', 'seconds', 'source'}. Returns counts.
def export_dataset(store, out_dir: Path, languages: Optional[Iterable[str]] = None,
                   max_holdout: int = 120) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    allowed = set(languages) if languages else None
    train_rows, holdout_rows = [], []

    for r in store.records():
        text, lang = trusted_label(r)
        if not text or (allowed and lang not in allowed):
            continue
        path = store.audio_path(r)
        if path is None or not path.exists():
            continue
        row = {
            'id': r['id'],
            'audio': str(path),
            'text': text,
            'language': lang,
            'seconds': float(r.get('seconds') or 0),
            'source': 'cloud' if (r.get('trust') == 'cloud' or is_cloud_clip(r)) else 'night',
        }
        if r.get('split') == 'holdout':
            holdout_rows.append(row)
        else:
            train_rows.append(row)

    # Cap holdout evaluation size (newest, balanced across languages) so gating
    # finishes in under a minute on GPU.
    if max_holdout and len(holdout_rows) > max_holdout:
        holdout_rows = _balanced_newest(holdout_rows, max_holdout)

    train_path = out_dir / 'train.jsonl'
    holdout_path = out_dir / 'holdout.jsonl'
    _write_jsonl(train_path, train_rows)
    _write_jsonl(holdout_path, holdout_rows)
    return {
        'train_path': str(train_path),
        'holdout_path': str(holdout_path),
        'train_count': len(train_rows),
        'holdout_count': len(holdout_rows),
    }


def _balanced_newest(rows: list, limit: int) -> list:
    by_lang = collections.defaultdict(list)
    for row in reversed(rows):
        by_lang[row['language']].append(row)
    out = []
    langs = sorted(by_lang)
    idx = 0
    while len(out) < limit and any(by_lang.values()):
        lang = langs[idx % len(langs)]
        if by_lang[lang]:
            out.append(by_lang[lang].pop(0))
        idx += 1
        langs = [l for l in langs if by_lang[l]]
        if not langs:
            break
    return out


def _write_jsonl(path: Path, rows: list):
    with path.open('w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')


# ── Word Error Rate (WER) ────────────────────────────────────────────────────

# Standard Levenshtein edit distance over normalised word tokens.
def word_errors(reference: str, hypothesis: str) -> tuple:
    ref = [t[1] for t in tokens(reference)]
    hyp = [t[1] for t in tokens(hypothesis)]
    if not ref:
        return len(hyp), 0
    prev = list(range(len(hyp) + 1))
    for i, r_tok in enumerate(ref, 1):
        curr = [i] + [0] * len(hyp)
        for j, h_tok in enumerate(hyp, 1):
            cost = 0 if r_tok == h_tok else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1], len(ref)


# Overall and per-language WER across [(reference, hypothesis, language)].
def compute_wer(pairs: list) -> dict:
    total_err, total_words = 0, 0
    by_lang = collections.defaultdict(lambda: [0, 0])
    for ref, hyp, lang in pairs:
        err, words = word_errors(ref, hyp)
        total_err += err
        total_words += words
        by_lang[lang][0] += err
        by_lang[lang][1] += words
    overall = round(total_err / total_words, 4) if total_words else 0.0
    per_lang = {lang: round(e / w, 4) if w else 0.0 for lang, (e, w) in sorted(by_lang.items())}
    return {'wer': overall, 'errors': total_err, 'words': total_words, 'by_language': per_lang}
