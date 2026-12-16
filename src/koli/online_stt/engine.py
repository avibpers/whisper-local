# online_stt/engine.py
# An online speech-to-text model in front of the local Whisper engine, with
# the same transcribe_audio / last_info the callers already use (like
# whisper_engine_cpp.py). Silence never leaves the computer (the local VAD
# checks first), each call is written to the usage ledger with its cost, and
# when the provider fails the same clip is transcribed locally, so a dead
# network never loses a dictation. Design: docs/design/online-models.md.

import logging
import time
from typing import Callable, Optional

import numpy as np

from ..llm import describe_error, routing
from ..llm.providers import PROVIDERS
from ..usage import budget, ledger, prices
from . import gemini, openai
from .audio import RATE, outside_languages, to_wav

logger = logging.getLogger(__name__)

TRANSPORTS = {'openai': openai.transcribe, 'gemini': gemini.transcribe}
# A failure is shown once in this many seconds; the rest only logged.
PROBLEM_EVERY_S = 600
_last_problem = {}


# Whether `spec` is a model Koli can send a recording to now: an upload model
# of a provider it speaks. A live-stream model or an unknown one is not.
def usable(spec: str) -> bool:
    parsed = routing.parse(spec)
    if not parsed or parsed[0] not in TRANSPORTS:
        return False
    entry = prices.entry(spec)
    # A model you typed that the list doesn't know is tried as an upload
    # model; a listed one must be one (not text-only, not live).
    return entry is None or entry.get('transcribe') == 'upload'


class OnlineEngine:
    def __init__(self, spec: str, local_provider: Callable[[], object], feature: str = 'dictation',
                 timeout: float = 60):
        self.spec = spec
        self.provider_id, self.model = routing.parse(spec)
        self.local_provider = local_provider
        self.feature = feature
        self.timeout = timeout
        self.last_info = None

    # Whether the text comes back with timings (Whisper-style segments). Only
    # OpenAI's whisper-1 answers verbose_json; without timings a meeting
    # chunk with several voices is sent one voice at a time (transcriber.py).
    @property
    def gives_timings(self) -> bool:
        return self.provider_id == 'openai' and self.model == 'whisper-1'

    # The local engine's settings carry over: language, prompt, words.
    def __getattr__(self, name):
        if name in ('language', 'initial_prompt', 'hotwords', 'vad_manager', 'task', 'beam_size'):
            return getattr(self.local_provider(), name, None)
        raise AttributeError(name)

    def _prompt(self, local) -> str:
        words = [w for w in (getattr(local, 'hotwords', None) or []) if w]
        prompt = getattr(local, 'initial_prompt', None) or ''
        return ' '.join(p for p in (prompt, ', '.join(words)) if p).strip()

    def transcribe_audio(self, audio_data: Optional[np.ndarray], language: Optional[str] = None,
                         use_prompt: bool = True, beam_size: Optional[int] = None, task: Optional[str] = None,
                         quiet: bool = False, hotwords: Optional[str] = None,
                         pieces: Optional[list] = None, chat_language: str = '') -> Optional[str]:
        # `chat_language` (the chat's language, for a weak guess) goes to local
        # Whisper only: the online models aren't told a language they didn't
        # hear (naming one made Gemini write English in Hebrew letters).
        local = self.local_provider()
        # Quick checks (wake word, commands) never go online.
        if quiet or (task or getattr(local, 'task', 'transcribe')) == 'translate':
            return local.transcribe_audio(audio_data, language=language, use_prompt=use_prompt, beam_size=beam_size,
                                          task=task, quiet=quiet, hotwords=hotwords, pieces=pieces,
                                          chat_language=chat_language)
        if audio_data is None or len(audio_data) == 0:
            return None
        # The month's budget is used up: the local model takes over, or with
        # none set nothing is sent and the caller shows why (last_info).
        if budget.over():
            if budget.fallback_model():
                return local.transcribe_audio(audio_data, language=language, use_prompt=use_prompt,
                                              chat_language=chat_language)
            message = budget.used_up_message()
            print(f"   ✗ {message}")
            self.last_info = {'backend': 'online', 'model': self.spec, 'budget_stop': message}
            return None
        audio = np.asarray(audio_data, dtype=np.float32).flatten()
        vad = getattr(local, 'vad_manager', None)
        if vad is not None and vad.is_available() and not vad.check_audio_for_speech(audio):
            print("   ✗ No speech detected, skipping transcription")
            return None

        forced = getattr(local, 'language', None) if language is None else (None if language == 'auto' else language)
        seconds = len(audio) / RATE
        prompt = self._prompt(local) if use_prompt else ''
        told = forced or ''
        try:
            text, info, elapsed, cost = self._ask(local, audio, told, prompt)
        except Exception as e:
            return self._fall_back(local, audio, language, use_prompt, e, chat_language)
        # Only your languages ("Languages I speak", while Language is
        # Auto-detect): an answer in another one is asked again, told the
        # chat's language or your first; still outside them, nothing is written.
        yours = [] if forced else [str(c) for c in (getattr(local, 'allowed_languages', None) or [])]
        why = outside_languages(text, info.get('language') or '', yours)
        if why:
            # Gemini's transcription model answers the same when asked again:
            # a model that reads the instruction hears it, told your languages.
            # Others are told the chat's language or your first one.
            model = gemini.retry_model(self.model) if self.provider_id == 'gemini' else None
            told = '' if model else (chat_language if chat_language in yours else yours[0])
            logger.info(f"Online answer isn't in your languages ({why}): asked again "
                        + (f"with {model}" if model else f"in {told}"))
            try:
                text, info, elapsed, cost = self._ask(local, audio, told, prompt, model=model)
            except Exception as e:
                return self._fall_back(local, audio, language, use_prompt, e, chat_language)
            why = outside_languages(text, info.get('language') or '', yours)
            if why:
                logger.warning(f"Online answer still isn't in your languages ({why}): nothing written")
                self.last_info = {'backend': 'online', 'model': self.spec, 'language': '', 'cost': cost,
                                  'audio_seconds': round(seconds, 2), 'seconds': round(elapsed, 2), 'segments': []}
                return None
        if pieces is not None:
            pieces.extend(info['segments'])
        self.last_info = {
            'language': info['language'] or told,
            'language_probability': None,
            'audio_seconds': round(seconds, 2), 'seconds': round(elapsed, 2),
            'model': self.spec, 'backend': 'online', 'device': 'cloud',
            'segments': info['segments'], 'cost': cost,
        }
        return text or None

    # One call to the provider in `language` ('' = not told), written to the
    # usage ledger and the console: (text, info, seconds taken, cost).
    def _ask(self, local, audio: np.ndarray, language: str, prompt: str, model: Optional[str] = None) -> tuple:
        model = model or self.model
        spec = f"{self.provider_id}/{model}"
        seconds = len(audio) / RATE
        started = time.monotonic()
        text, info = TRANSPORTS[self.provider_id](
            PROVIDERS[self.provider_id].key(), model, to_wav(audio), language=language,
            prompt=prompt, timeout=max(self.timeout, seconds),
            speaks=tuple(getattr(local, 'allowed_languages', None) or ()))
        elapsed = time.monotonic() - started
        rec = ledger.record(self.feature, spec, seconds=info.get('billed_seconds') or seconds,
                            tokens_in=info['tokens_in'], tokens_out=info['tokens_out'],
                            audio_tokens=info['audio_tokens'])
        cost = rec.get('cost')
        # The console shows the words, like local Whisper; app.log only when
        # logging.log_transcriptions allows (whisper_engine.py does the same).
        print(f"   ✓ {spec} transcribed in {elapsed:.1f} s" + (f" · ${cost:.4f}" if cost is not None else ''))
        if text:
            print(f"   ✓ Transcribed: '{text}'")
        logger.info(f"Online {self.feature}: {spec} in {elapsed:.2f}s, {seconds:.1f} s audio, "
                    f"{info['audio_tokens']} audio + {info['tokens_in']} text → {info['tokens_out']} tokens, "
                    f"cost {cost if cost is not None else 'unknown'}")
        return text, info, elapsed, cost

    # The provider failed: say why (once in a while), and use the local model.
    def _fall_back(self, local, audio, language, use_prompt, error: Exception, chat_language: str = '') -> Optional[str]:
        reason = describe_error(self.provider_id, error)
        logger.warning(f"Online {self.feature} with {self.spec} failed, using local Whisper: {reason}")
        now = time.monotonic()
        if now - _last_problem.get(self.spec, -PROBLEM_EVERY_S) >= PROBLEM_EVERY_S:
            _last_problem[self.spec] = now
            try:
                from ..ui.events import report_problem
                report_problem(f"{self.spec} didn't answer, so local Whisper transcribed instead: {reason}")
            except Exception:
                pass
        text = local.transcribe_audio(audio, language=language, use_prompt=use_prompt, chat_language=chat_language)
        # The caller records the local call (record_local), as for any local one.
        info = dict(getattr(local, 'last_info', None) or {})
        info['online_error'] = reason
        self.last_info = info
        return text

    def is_loading(self) -> bool:
        return False

    def cancel(self):
        local = self.local_provider()
        if hasattr(local, 'cancel'):
            local.cancel()


# A local Whisper transcription, for the ledger: free, but a meeting still
# says which model wrote it.
def record_local(feature: str, info: dict, meeting_id: Optional[str] = None) -> None:
    if not info or info.get('backend') == 'online':
        return
    ledger.record(feature, f"local/{info.get('model') or 'whisper'}", seconds=info.get('audio_seconds') or 0,
                  meeting_id=meeting_id, cost=0.0)
