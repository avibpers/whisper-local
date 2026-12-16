# online_stt/audio.py
# A recording as the online models want it: a 16 kHz mono 16-bit WAV file in
# memory, plus the language names OpenAI answers with turned back into codes,
# and the check that an answer is in one of the languages you speak.

import io
import unicodedata
import wave

import numpy as np

RATE = 16000


def to_wav(audio: np.ndarray) -> bytes:
    samples = np.clip(np.asarray(audio, dtype=np.float32).flatten(), -1.0, 1.0)
    pcm = (samples * 32767).astype('<i2').tobytes()
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


# "he" -> "Hebrew", for an instruction to the model.
def language_name(code: str) -> str:
    from ..settings.schema import LANGUAGES
    label = dict(LANGUAGES).get(str(code or ''), '')
    return label.split(' ')[0] if label else str(code or '')


# whisper-1's verbose answer names the language ("hebrew"); Koli keeps codes.
def language_code(name: str) -> str:
    name = str(name or '').strip().lower()
    if len(name) <= 3:
        return name
    from ..settings.schema import LANGUAGES
    for code, label in LANGUAGES:
        if label.split(' ')[0].lower() == name:
            return code
    return name


# ── Only your languages ──
# With he/en set, Gemini wrote Hindi for a one-word clip ("hurrah",
# 2026-12-16) although it was told you speak Hebrew or English. An answer is
# therefore checked: written in a script none of your languages uses, or
# named by the provider as another language, it isn't yours.

# The script each language is written in (the first word of a letter's
# Unicode name). Latin is always accepted: names and brands ("Xfield") come
# in Latin letters inside Hebrew too.
SCRIPTS = {
    'he': {'HEBREW'}, 'yi': {'HEBREW'},
    'ar': {'ARABIC'}, 'fa': {'ARABIC'}, 'ur': {'ARABIC'},
    'ru': {'CYRILLIC'}, 'uk': {'CYRILLIC'}, 'bg': {'CYRILLIC'}, 'sr': {'CYRILLIC'},
    'be': {'CYRILLIC'}, 'mk': {'CYRILLIC'}, 'kk': {'CYRILLIC'},
    'hi': {'DEVANAGARI'}, 'mr': {'DEVANAGARI'}, 'ne': {'DEVANAGARI'},
    'el': {'GREEK'}, 'th': {'THAI'}, 'ka': {'GEORGIAN'}, 'hy': {'ARMENIAN'},
    'zh': {'CJK'}, 'ja': {'CJK', 'HIRAGANA', 'KATAKANA'}, 'ko': {'HANGUL', 'CJK'},
    'bn': {'BENGALI'}, 'ta': {'TAMIL'}, 'te': {'TELUGU'}, 'gu': {'GUJARATI'},
    'pa': {'GURMUKHI'}, 'km': {'KHMER'}, 'lo': {'LAO'}, 'my': {'MYANMAR'}, 'am': {'ETHIOPIC'},
}
# Scripts that tell a language apart; any other letter (Latin, "µ") is ignored.
KNOWN_SCRIPTS = set().union(*SCRIPTS.values())
# Old codes some providers still answer with.
OLD_CODES = {'iw': 'he', 'ji': 'yi', 'in': 'id'}


def _code(code: str) -> str:
    code = language_code(code).split('-')[0].split('_')[0]
    return OLD_CODES.get(code, code)


# Why `text` isn't in one of `languages` (codes), or '' when it is. Empty
# `languages` means any language. `reported` is the language the provider
# said it heard, or ''.
def outside_languages(text: str, reported: str, languages) -> str:
    yours = {_code(c) for c in (languages or []) if c}
    if not yours or not (text or '').strip():
        return ''
    heard = _code(reported)
    if heard and len(heard) <= 3 and heard not in yours:
        return f"the model heard {heard}"
    scripts = set().union(*(SCRIPTS.get(c, set()) for c in yours))
    foreign = {}
    for ch in text:
        if not ch.isalpha():
            continue
        script = unicodedata.name(ch, '').split(' ')[0]
        if script in KNOWN_SCRIPTS and script not in scripts:
            foreign[script] = foreign.get(script, 0) + 1
    # One letter is enough: the transcription model, given your languages,
    # still wrote "בודك" (an Arabic kaf in a Hebrew word).
    if foreign:
        return f"it wrote {max(foreign, key=foreign.get).title()} letters"
    return ''
