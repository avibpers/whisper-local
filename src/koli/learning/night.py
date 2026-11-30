# learning/night.py
# The night model: a bigger, slower Whisper that hears a clip again with a
# wider search and no prompt. It backs the night pass (night_pass.py) and the
# Training screen's Test button, which shows how one clip is heard without
# saving anything. For Test, Hebrew goes to the Hebrew model and everything
# else to the official large-v3. A model loads on first use and unloads after
# a few quiet minutes, so it never sits in memory next to your dictation model
# for long. A night model the dictation already has loaded is borrowed, not
# loaded twice.
# Design: docs/design/self-learning.md › Phase 2.

import difflib
import logging
import threading
import time
import weakref
from typing import Callable, Optional

logger = logging.getLogger(__name__)

TEACHERS = {'he': 'hebrew-large-v3'}   # by language; anything else uses DEFAULT_TEACHER
DEFAULT_TEACHER = 'large'               # the official large-v3
NIGHT_BEAM = 8                          # wider than dictation's 5: slower, more careful
IDLE_UNLOAD_S = 180                     # unload after this long without a test
SPEECH_MIN_PROB = 0.5                   # a dropped clip whose words average this is real speech


def teacher_for(language: Optional[str]) -> str:
    return TEACHERS.get(language or '', DEFAULT_TEACHER)


# The night text's words, each marked when it differs from what Koli heard.
# Both sides are normalised like practice's comparison (case and punctuation
# don't count). Returns (words, same).
def compare(live_text: str, night_text: str) -> tuple:
    from ..practice.align import tokens
    live = tokens(live_text or '')
    night = tokens(night_text or '')
    matcher = difflib.SequenceMatcher(a=[t[1] for t in live], b=[t[1] for t in night], autojunk=False)
    words = []
    for op, a0, a1, b0, b1 in matcher.get_opcodes():
        for j in range(b0, b1):
            words.append({'text': night[j][0], 'changed': op != 'equal'})
    same = [t[1] for t in live] == [t[1] for t in night]
    return words, same


# Every night model in this process (the night pass has one, the Training
# screen's Test another), so a switch of the dictation model can clear them all.
_ALL = weakref.WeakSet()


# Frees every night model now: the dictation model changed, maybe its card too.
def unload_all():
    for night in list(_ALL):
        try:
            night.unload()
        except Exception as e:
            logger.warning(f"Night model not unloaded: {e}")


class NightModel:
    def __init__(self, engine_provider: Callable[[], object], clock: Callable[[], float] = time.monotonic):
        _ALL.add(self)
        self._engine = engine_provider       # the live WhisperEngine: device, precision, registry
        self._clock = clock
        self._models = {}                    # key → WhisperModel, while loaded
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._timer: Optional[threading.Timer] = None

    def _live(self):
        engine = self._engine()
        # A model unloaded after idle minutes still tells the device and precision.
        if engine is None or (getattr(engine, 'model', None) is None and not getattr(engine, 'idle_unloaded', False)):
            raise ValueError('The speech model is still loading')
        return engine

    # Night models not on this computer yet, for the clip's language.
    def missing(self, language: Optional[str]) -> list:
        registry = getattr(self._live(), 'registry', None)
        keys = [teacher_for(language)] if language else [DEFAULT_TEACHER]
        if registry is None:
            return []
        return [k for k in keys if not registry.is_model_cached(k)]

    def is_missing(self, key: str) -> bool:
        registry = getattr(self._live(), 'registry', None)
        return registry is not None and not registry.is_model_cached(key)

    # ── Loading ─────────────────────────────────────────────────────────────

    # The dictation engine's own copy of `key` when it has one loaded, else None.
    # Both decode on the one engine thread, so sharing is safe; a borrowed model
    # is never kept in _models, so the night's unload leaves it alone.
    @staticmethod
    def _borrowed(engine, key: str):
        for model_key, model in ((getattr(engine, 'model_key', None), getattr(engine, 'model', None)),
                                 (getattr(engine, 'language_model_key', None), getattr(engine, 'language_model', None))):
            if model_key == key and model is not None:
                return model
        return None

    # A model loads once and stays until unload. One the dictation already has
    # is borrowed instead: a second copy of hebrew-large-v3 left no room for
    # `large` next to it on a 12 GB card (2026-11-30, out of memory all night).
    def _model(self, key: str):
        from ..whisper_engine import ENGINE_THREAD
        with self._lock:
            model = self._models.get(key)
        if model is not None:
            return model
        engine = self._live()
        borrowed = self._borrowed(engine, key)
        if borrowed is not None:
            return borrowed
        source = engine._get_model_source(key)
        from faster_whisper import WhisperModel
        print(f"🌙 Loading the night model [{key}]...")
        model = ENGINE_THREAD.run(WhisperModel, source, device=engine.device,
                                  device_index=engine.device_index if engine.device == 'cuda' else 0,
                                  compute_type=engine.compute_type)
        with self._lock:
            self._models[key] = model
        return model

    # Frees the models' graphics memory now, as the dictation engine does. Dropping
    # them and waiting for Python left one on the card for good when anything
    # still pointed at it, such as the out-of-memory error it raised (2026-11-30:
    # 7.1 GB held on a 12 GB card with one 4 GB dictation model loaded).
    def unload(self):
        from ..whisper_engine import ENGINE_THREAD
        with self._lock:
            models, self._models = self._models, {}
            if self._timer is not None:
                self._timer.cancel()
            self._timer = None
        if not models:
            return

        def free():
            for key, model in models.items():
                try:
                    model.model.unload_model()
                except Exception as e:
                    logger.debug(f"Unloading the night model [{key}] failed: {e}")
            models.clear()
        keys = ', '.join(models)
        ENGINE_THREAD.run(free)
        logger.info(f"Night models unloaded: {keys}")

    def _schedule_unload(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(IDLE_UNLOAD_S, self.unload)
            self._timer.daemon = True
            self._timer.start()

    # ── Hearing a clip ──────────────────────────────────────────────────────

    def _decode(self, key: str, audio, language: Optional[str]) -> dict:
        from ..whisper_engine import ENGINE_THREAD
        model = self._model(key)

        # Silences go first, as in a dictation: Whisper invents words in them.
        from ..whisper_engine import VAD_PARAMETERS

        def run():
            segments, info = model.transcribe(audio, beam_size=NIGHT_BEAM, language=language or None,
                                              task='transcribe', condition_on_previous_text=False,
                                              word_timestamps=True, vad_filter=True,
                                              vad_parameters=dict(VAD_PARAMETERS))
            words, texts = [], []
            for s in segments:
                texts.append(s.text)
                for w in s.words or []:
                    words.append({'word': w.word, 'prob': round(float(w.probability), 3)})
            return {'text': ''.join(texts).strip(), 'words': words, 'language': info.language,
                    'language_probability': round(float(info.language_probability or 0), 3)}
        return ENGINE_THREAD.run(run)

    # The language of `audio` by the official model, best-scoring among
    # `allowed` when given; '' when it can't tell.
    def detect(self, audio, allowed: Optional[list] = None) -> str:
        from ..whisper_engine import ENGINE_THREAD
        if len(audio) < 16000:      # too short for a fair guess
            return ''
        model = self._model(DEFAULT_TEACHER)

        def run():
            detected, _probability, scores = model.detect_language(audio, vad_filter=True)
            if not allowed:
                return detected
            listed = {code: score for code, score in (scores or []) if code in allowed}
            return max(listed, key=listed.get) if listed else ''
        result = ENGINE_THREAD.run(run)
        self._mark_used()
        return result

    # One teacher's hearing of `audio`, with its mean word confidence.
    def hear_with(self, key: str, audio, language: Optional[str]) -> dict:
        started = self._clock()
        result = self._decode(key, audio, language)
        probs = [w['prob'] for w in result['words']]
        result.update(model=key, seconds=round(self._clock() - started, 1),
                      mean_prob=round(sum(probs) / len(probs), 3) if probs else 0.0)
        self._mark_used()
        return result

    def _mark_used(self):
        self._last_used = self._clock()
        self._schedule_unload()

    # How the night pass would hear `audio`. An unknown language is detected
    # by the official model first; Hebrew is then heard again by the Hebrew one.
    def hear(self, audio, language: Optional[str]) -> dict:
        started = self._clock()
        key = teacher_for(language) if language else DEFAULT_TEACHER
        result = self._decode(key, audio, language)
        if not language and teacher_for(result['language']) != key:
            key = teacher_for(result['language'])
            result = self._decode(key, audio, result['language'])
        probs = [w['prob'] for w in result['words']]
        result.update(model=key, seconds=round(self._clock() - started, 1),
                      mean_prob=round(sum(probs) / len(probs), 3) if probs else 0.0)
        self._mark_used()
        return result
