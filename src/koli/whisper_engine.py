# whisper_engine.py
# The default speech-recognition backend, wrapping faster-whisper (CTranslate2).
# Loads the model once at startup and warms it with a dummy transcription so the
# user's first real recording isn't slowed by lazy initialisation. Model switches
# happen on a background thread with progress callbacks so the UI stays live.
# `whisper_engine_cpp.py` mirrors this class's API for the opt-in whisper.cpp
# backend — keep the two signatures in sync.

import logging
import queue
import re
import time
import threading
from typing import Optional, Callable

import numpy as np
from faster_whisper import WhisperModel

# Approximate on-disk download sizes for the standard Whisper models, shown in
# the first-run download message so the wait is expected, not mysterious. Keyed
# by the leading size token (handles ".en" and "large-v3" style keys). Unknown
# models just omit the size hint.
_MODEL_SIZE_HINTS = {
    'tiny': '~75 MB',
    'base': '~141 MB',
    'small': '~465 MB',
    'medium': '~1.5 GB',
    'large': '~3 GB',
    'distil': '~1.5 GB',
}


def _model_size_hint(model_key: str) -> str:
    key = (model_key or '').lower()
    for prefix, size in _MODEL_SIZE_HINTS.items():
        if key.startswith(prefix):
            return size
    return ''


# ── The engine thread ────────────────────────────────────────────────────────
# ctranslate2 keeps per-thread CUDA state and tears it down in a thread-exit
# callback that calls cudaSetDevice. On a machine with two graphics cards that
# call threw a std::runtime_error with nowhere to go, and Windows aborted the
# whole process (crash dumps of 2026-10-08: RtlExitUserThread → TLS callback →
# ctranslate2::set_device_index → throw). Any Python thread that transcribed
# and then ended did it: the silence-stop path ran the transcription on a
# thread spawned per event, while hotkey stops ran on the listener thread,
# which never ends. So every ctranslate2 call goes through this one daemon
# thread, which is never joined: it ends only with the process, and no
# thread-exit callbacks run then.
#
# A call that hangs (a GPU driver fault inside a segment) can't be killed, but
# it needn't block everything after it: run_with_deadline stops waiting, the
# stuck thread is left behind (never joined, so it still never exits), and a
# fresh thread takes the calls queued behind it.
class EngineTimeout(RuntimeError):
    pass


class _EngineThread:
    def __init__(self, name: str = 'whisper-engine'):
        self._name = name
        self._queue = queue.SimpleQueue()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    # Runs fn on the engine thread and waits for it; re-raises what it raised.
    # Already on the engine thread (a nested call): run it inline.
    def run(self, fn, *args, **kwargs):
        return self.run_with_deadline(None, fn, *args, **kwargs)

    # The same, giving up after `seconds` (None = wait for ever): the thread
    # stuck in fn is abandoned and EngineTimeout raised.
    def run_with_deadline(self, seconds: Optional[float], fn, *args, **kwargs):
        if threading.current_thread() is self._thread:
            return fn(*args, **kwargs)
        work_queue = self._ensure_started()
        done = threading.Event()
        box = {}
        work_queue.put((fn, args, kwargs, done, box))
        if not done.wait(seconds):
            self._abandon(work_queue)
            raise EngineTimeout(f"the speech model didn't answer within {seconds:.0f} seconds")
        if 'error' in box:
            raise box['error']
        return box['result']

    def is_engine_thread(self) -> bool:
        return threading.current_thread() is self._thread

    def _ensure_started(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, args=(self._queue,), name=self._name, daemon=True)
                self._thread.start()
            return self._queue

    # Leaves the thread serving `stuck_queue` behind: a new queue and thread
    # take over, with whatever was waiting behind the stuck call.
    def _abandon(self, stuck_queue):
        with self._lock:
            if self._queue is not stuck_queue:
                return   # another caller already moved on
            self._queue = queue.SimpleQueue()
            self._thread = None
            while True:
                try:
                    self._queue.put(stuck_queue.get_nowait())
                except queue.Empty:
                    break
        logging.getLogger(__name__).error("The speech model stopped answering; continuing on a fresh engine thread")
        self._ensure_started()

    # Each thread serves only its own queue, so an abandoned one that wakes
    # up later never takes work from its replacement.
    @staticmethod
    def _loop(work_queue):
        while True:
            fn, args, kwargs, done, box = work_queue.get()
            try:
                box['result'] = fn(*args, **kwargs)
            except BaseException as e:  # noqa: BLE001 - handed back to the caller
                box['error'] = e
            finally:
                done.set()


ENGINE_THREAD = _EngineThread()


# Whisper's segments, read one by one until `stop` is set: a Stop on the
# bubble ends a long dictation's transcription between two segments.
def take_segments(segments, stop: Optional[threading.Event]) -> list:
    out = []
    for segment in segments:
        if stop is not None and stop.is_set():
            break
        out.append(segment)
    return out


# Silero's settings for skipping silence in a dictation: a lower speech
# threshold than faster-whisper's 0.5 so quiet or whispered words stay, and
# the default 2 s of silence before a cut, padded 0.4 s on each side.
VAD_PARAMETERS = {'threshold': 0.35, 'min_silence_duration_ms': 2000, 'speech_pad_ms': 400}


# A problem you must see (bubble and app). The UI's event module is optional
# here: the engine also runs headless (--serve, tests).
def _report_problem(message: str) -> None:
    try:
        from .ui.events import report_problem
        report_problem(message)
    except Exception:
        pass


class WhisperEngine:
    # Skip silence with Silero voice detection before decoding a dictation
    # (whisper.vad_filter). One preference for every engine (dictation,
    # meetings, swaps), so it lives on the class; main.py and the settings
    # applier set it.
    vad_filter = True

    def __init__(self,
                 model_key: str = "tiny",
                 device: str = "cpu",
                 compute_type: str = "int8",
                 language: str = None,
                 beam_size: int = 5,
                 initial_prompt: str = "",
                 hotwords: list = None,
                 task: str = "transcribe",
                 vad_manager = None,
                 model_registry = None,
                 log_transcriptions: bool = False,
                 device_index: int = 0,
                 language_model: Optional[tuple] = None,
                 allowed_languages: Optional[list] = None):

        self.model_key = model_key
        # The languages auto-detect may pick from (["en", "he"]); empty = any.
        # Stops a short clip from coming back as a language you never speak.
        self.allowed_languages = [str(code) for code in (allowed_languages or [])]
        # An optional second model for one language, as (language, model key):
        # ("he", "hebrew-large-v3-turbo") loads ivrit-ai locally, while an
        # online spec ("he", "openai/gpt-4o-transcribe") routes that language
        # to the provider with zero extra GPU memory.
        self.language_model = None
        self.language_model_online = None
        self.language_model_lang, self.language_model_key = language_model or (None, None)
        self.device = device
        # Which graphics card, when there is more than one (0 = the first).
        self.device_index = int(device_index or 0)
        self.compute_type = compute_type
        self.language = None if language == 'auto' else language
        self.beam_size = beam_size
        self.initial_prompt = initial_prompt or None
        self.hotwords = ", ".join(hotwords) if hotwords else None
        self.task = task if task in ('transcribe', 'translate') else 'transcribe'
        self.model = None
        self.logger = logging.getLogger(__name__)
        self.registry = model_registry
        self.log_transcriptions = log_transcriptions

        self._loading_thread = None
        self._progress_callback = None
        # Details of the most recent transcription, for the Live trace.
        self.last_info = None

        self.vad_manager = vad_manager

        self._load_model()
    
    def _get_model_source(self, model_key: str) -> str:
        if self.registry:
            return self.registry.get_source(model_key)
        return model_key

    def _is_model_cached(self, model_key: str = None) -> bool:
        if model_key is None:
            model_key = self.model_key
        if self.registry:
            return self.registry.is_model_cached(model_key)
        return False

    def _load_model(self):
        try:
            print(f"🧠 Loading Whisper AI model [{self.model_key}]...")

            was_cached = self._is_model_cached()
            if not was_cached:
                size = _model_size_hint(self.model_key)
                size_note = f" ({size})" if size else ""
                print(f"⬇  Downloading the '{self.model_key}' model{size_note} — "
                      "first run only. This can take a few minutes; a progress bar "
                      "appears below.")

            if self.device == 'cuda':
                self._verify_gpu_runtime()

            model_source = self._get_model_source(self.model_key)
            self.model = ENGINE_THREAD.run(
                WhisperModel,
                model_source,
                device=self.device,
                device_index=self.device_index if self.device == 'cuda' else 0,
                compute_type=self.compute_type
            )

            if not was_cached:
                print("\n")  # Workaround for download status bar misplacement

            print(f"   ✓ Whisper model [{self.model_key}] ready!")
            device_label = "GPU" if self.device == "cuda" else "CPU"
            print(f"   ✓ Running on {device_label} with {self.compute_type} precision")
            ENGINE_THREAD.run(self._warmup)

        except Exception as e:
            self.logger.error(f"Failed to load Whisper model: {e}")
            raise
        self._load_language_model()

    # The second model, loaded next to the main one so switching per dictation
    # costs nothing. Online specs ("openai/...", "gemini/...") aren't loaded
    # into GPU memory at all — they route over HTTPS when that language is heard.
    def _load_language_model(self):
        if not self.language_model_lang or not self.language_model_key:
            return
        from .online_stt import usable as online_usable
        if online_usable(self.language_model_key):
            self.language_model = None
            self.language_model_online = self.language_model_key
            print(f"   ✓ {self.language_model_lang} speech goes online to [{self.language_model_key}] (no extra GPU memory)")
            self.logger.info(f"Second model for {self.language_model_lang}: online [{self.language_model_key}]")
            return
        try:
            print(f"🧠 Loading the {self.language_model_lang} model [{self.language_model_key}]...")
            self.language_model = ENGINE_THREAD.run(
                WhisperModel,
                self._get_model_source(self.language_model_key),
                device=self.device,
                device_index=self.device_index if self.device == 'cuda' else 0,
                compute_type=self.compute_type
            )
            print(f"   ✓ {self.language_model_lang} speech goes to [{self.language_model_key}]")
        except Exception as e:
            self.language_model = None
            self.logger.error(f"Second model [{self.language_model_key}] failed to load, using the main model: {e}")
            print(f"   ⚠ The {self.language_model_lang} model could not load; the main model does everything")
            _report_problem(f"The second model ({self.language_model_key}) could not load, so the main model "
                            f"transcribes everything. {e}")

    # Which model transcribes this clip, in which language, with which prompt.
    # A language set in settings, a rule or a profile is used as is; a list of
    # one language works the same way. Otherwise, with a language list or a
    # second model, the main model detects the language (fast, one pass) and
    # passes it on, so Whisper doesn't detect again. Speech in the second
    # model's language goes to that model, without the prompt: an English
    # prompt pushes a Hebrew model off course. Runs on the engine thread,
    # inside the decode.
    # Returns (model, key, language, prompt, detection probability or None).
    # `language` overrides the engine's setting for one call (meeting mode):
    # None keeps the setting, 'auto' detects, anything else forces that one.
    # A detected language goes to the second model only when Whisper is this
    # sure of it: told "Hebrew", that model translates whatever else it hears.
    # On 2026-10-12 a 47 s English dictation scored Hebrew 0.45 and half of it
    # came out in Hebrew; real Hebrew dictations scored 0.8-1.0.
    SECOND_MODEL_MIN_CONFIDENCE = 0.6
    # Small models guess languages too badly to hand speech to the second
    # model: on 2026-10-19 `base` said Hebrew (0.83) for a minute of English,
    # which the Hebrew model then translated; large-v3-turbo read it as
    # English at 1.00.
    SMALL_MODELS = ('tiny', 'base', 'small')
    # The first of your languages is your main one. Another of them wins only
    # when Whisper is at least this sure of it: on 2026-10-28 a short Hebrew
    # clip scored English 0.15 and came out as English.
    OTHER_LANGUAGE_MIN_CONFIDENCE = 0.5

    # ── ivrit.ai alone ──
    # ivrit.ai's models detect Hebrew for everything: 120 of 120 English
    # dictations came back as Hebrew (2026-11-30), and told "Hebrew", Whisper
    # translates English speech into Hebrew. Told "English" instead, they
    # still write Hebrew speech in Hebrew (220 of 220, short ones included,
    # 111 of 120 word for word the same) and keep English in English (104 of
    # 120; short English is weaker: 78 of 126). So such a main model, alone,
    # gets this tag instead of a detection, and the dictation is labelled by
    # the letters it came out in.
    TAG_INSTEAD_OF_DETECTING = {'ivrit-ai/': 'en'}

    # The tag to give the main model instead of detecting, or None.
    def _language_tag(self) -> Optional[str]:
        try:
            source = str(self._get_model_source(self.model_key) or '').lower()
        except Exception:
            return None
        for prefix, tag in self.TAG_INSTEAD_OF_DETECTING.items():
            if source.startswith(prefix):
                return tag
        return None

    # The language a tagged decode was really written in, by its letters:
    # Hebrew when they are mostly Hebrew, else the tag.
    @staticmethod
    def _written_language(text: str, tag: str) -> str:
        hebrew = len(re.findall(r'[֐-׿]', text or ''))
        latin = len(re.findall(r'[A-Za-z]', text or ''))
        return 'he' if hebrew > latin else tag

    # `chat_language`: the language you've been writing in the chat this
    # dictation goes to (transcript_log.chat_language), or ''. A weak guess
    # takes it before your main language.
    def _route(self, audio: np.ndarray, language: Optional[str] = None, chat_language: str = '') -> tuple:
        self._raw_language_probability = None
        self._raw_top_language = None
        self._language_from_chat = False
        self._tagged = None
        second = getattr(self, 'language_model', None) or getattr(self, 'language_model_online', None)
        allowed = getattr(self, 'allowed_languages', None) or []
        forced = self.language if language is None else (None if language == 'auto' else language)
        language, probability = forced, None
        if not language and len(allowed) == 1:
            language = allowed[0]
        # An ivrit.ai main model alone, the language not set: its tag, no detection.
        tag = self._language_tag() if not language and second is None else None
        if tag and (not allowed or tag in allowed):
            self._tagged = tag
            return self.model, self.model_key, tag, self.initial_prompt, None
        detected = False
        if not language and (allowed or second is not None):
            language, probability = self._detect_language(audio, allowed)
            detected = True
            # A weak guess loses to the language of the chat you're writing
            # in, and with no chat to go by, to your main one. The main model
            # writes it, told that language: a weak guess never goes to the
            # second model (it would translate). The chat's language fixed
            # "Commit it" and "As you recommended", English written as Hebrew.
            main = allowed[0] if len(allowed) > 1 else None
            fallback = chat_language if main and chat_language in allowed else main
            sure = getattr(self, '_raw_language_probability', None)
            top = getattr(self, '_raw_top_language', None)
            weak = top in allowed and sure is not None and sure < self.OTHER_LANGUAGE_MIN_CONFIDENCE
            if fallback and language and weak:
                # Also when the weak guess is the chat's language: without
                # the chat it would have lost to your main one.
                self._language_from_chat = fallback != main
                why = (f"this chat is written in {fallback}" if self._language_from_chat
                       else f"your main language {main} is used")
                if language != fallback:
                    self.logger.info(f"Only {sure:.2f} sure it's {language}: {why}")
                    return self.model, self.model_key, fallback, self.initial_prompt, probability
                if self._language_from_chat:
                    self.logger.info(f"Only {sure:.2f} sure it's {language}, as {why}")
                    return self.model, self.model_key, fallback, self.initial_prompt, probability
        if second is not None and language == self.language_model_lang:
            # Online provider models (OpenAI, Gemini) are multilingual, so they
            # don't suffer from Hebrew-only ivrit.ai mistranslating unsure speech.
            if isinstance(second, str):
                return second, self.language_model_key, language, None, probability
            sure = getattr(self, '_raw_language_probability', None)
            small = self._main_model_is_small()
            if not detected or (sure is not None and sure >= self.SECOND_MODEL_MIN_CONFIDENCE and not small):
                return second, self.language_model_key, language, None, probability
            lead = (f"{self.model_key} guessed {language} ({sure or 0:.2f}), too small a model to trust" if small
                    else f"Only {sure or 0:.2f} sure it's {language}")
            # Whisper's top guess is outside your languages (Arabic for
            # Hebrew speech, 2026-10-19): left to decide, the main model wrote
            # Arabic. It writes the best of your languages instead.
            top = getattr(self, '_raw_top_language', None)
            if allowed and top and top not in allowed:
                self.logger.info(f"{lead}, and {top} isn't one of your languages: the main model writes {language}")
                return self.model, self.model_key, language, self.initial_prompt, probability
            # Unsure: the main model, not told a language, writes each one as spoken.
            self.logger.info(f"{lead}: the main model writes it as spoken "
                             f"(the {language} model would translate other speech)")
            return self.model, self.model_key, None, self.initial_prompt, probability
        return self.model, self.model_key, language, self.initial_prompt, probability

    def _main_model_is_small(self) -> bool:
        name = str(getattr(self, 'model_key', '') or '').lower()
        return name.split('.')[0].split('-')[0] in self.SMALL_MODELS

    # ── A short clip heard again in the chat's language ──
    # One or two Hebrew words in a Hebrew chat came out as English gibberish
    # ("Nakhon" for נכון, "Dov." for טוב, 2026-11-24): Whisper was sure enough
    # of English, or its top guess was Arabic, so the weak-guess rule never
    # asked the chat. A short clip written in another language than the chat's
    # is decoded again in the chat's language, and that version is kept when
    # Whisper is clearly more confident of it. A replay of 509 short clips:
    # the redo in Hebrew fixed the gibberish and left real English ("Remove
    # and delete the tree") alone; the other way round (Hebrew clips in an
    # English chat) it broke as many as it fixed, so only your main language
    # is tried.
    REDO_MAX_SECONDS = 4.5
    # How much better (average log-probability) the chat's version must be.
    # Run through the engine, "Dev3" became דב 3 at 0.13 better.
    REDO_MIN_GAIN = 0.15
    # Forced to Hebrew, Whisper invents a thank-you for English it can't place
    # ("Automate" became תודה רבה); such a redo never wins.
    REDO_INVENTED = ('תודה רבה', 'תודה', 'תודה רבה, ביי ביי', 'הלו', 'יאללה ביי', 'יאללה, ביי', 'ביי ביי')

    # The language to decode a short clip in again, or None: your main one,
    # when it's the chat's language and Whisper wrote another. Only when the
    # language wasn't forced and the chat didn't already decide.
    def _redo_language(self, written: str, chat_language: str, language: Optional[str],
                       audio_seconds: float, text: str, task: str) -> Optional[str]:
        allowed = getattr(self, 'allowed_languages', None) or []
        forced = self.language if language is None else (None if language == 'auto' else language)
        if forced or len(allowed) < 2 or not chat_language or chat_language != allowed[0]:
            return None
        if not text or written == chat_language or task != 'transcribe':
            return None
        if getattr(self, '_language_from_chat', False) or audio_seconds > self.REDO_MAX_SECONDS:
            return None
        # Told the chat's Hebrew, an ivrit.ai model would translate the English back.
        if getattr(self, '_tagged', None):
            return None
        return chat_language

    # Whisper's confidence in a decode: the pieces' log-probability, weighted
    # by how long each one is.
    @staticmethod
    def _confidence(pieces: list) -> Optional[float]:
        weights = [(max(p['end'] - p['start'], 0.01), p['avg_logprob']) for p in pieces]
        total = sum(w for w, _ in weights)
        return sum(w * lp for w, lp in weights) / total if total else None

    # English that isn't English: every word is spelled from pieces in
    # Whisper's vocabulary, where real words are one piece. "Atma Dehima"
    # (את מדהימה, 2026-11-24) is two pieces a word, "Continue" and "Battery
    # status" one. Lowercased, since a capital splits "Merge" in two; your
    # favored words (JumboMail, Koli) never count as made up.
    def _looks_made_up(self, text: str) -> bool:
        tokenizer = getattr(self.model, 'hf_tokenizer', None)
        words = re.findall(r"[A-Za-z']+", text or '')
        if tokenizer is None or not words:
            return False
        yours = {w.lower() for w in re.findall(r"[A-Za-z']+", str(self.hotwords or ''))}
        try:
            return all(w.lower() not in yours
                       and len(tokenizer.encode(' ' + w.lower(), add_special_tokens=False).ids) >= 2
                       for w in words)
        except Exception as e:
            self.logger.debug(f"Tokenizer unavailable for the made-up check: {e}")
            return False

    # When the English is made up, the chat's version needs only to be about
    # as sure (within this much). "Atma Dehima" lost to את מדהימה by 0.06;
    # the nearest real English in the replay, "Grokbot", was 0.10 surer.
    REDO_MADE_UP_SLACK = 0.08

    # Whether the redo in the chat's language replaces the first decode.
    def _redo_wins(self, first: list, again: list) -> bool:
        text = ''.join(p['text'] for p in again).strip()
        if not text or text.rstrip('.!?') in self.REDO_INVENTED:
            return False
        before, after = self._confidence(first), self._confidence(again)
        if before is None or after is None:
            return False
        if after >= before + self.REDO_MIN_GAIN:
            return True
        first_text = ''.join(p['text'] for p in first).strip()
        return after >= before - self.REDO_MADE_UP_SLACK and self._looks_made_up(first_text)

    # Your prompt and favored words with what practice taught Koli for this
    # language (`vocabulary_extras`, set by the state manager; every language
    # when `lang` isn't known yet). Prompt terms go to the main model only:
    # the Hebrew second model gets no prompt, only favored words.
    def _with_learned(self, model, lang, prompt, words) -> tuple:
        extras_for = getattr(self, 'vocabulary_extras', None)
        if extras_for is None:
            return prompt, words
        try:
            extras = extras_for(lang) or {}
        except Exception as e:
            self.logger.debug(f"Learned vocabulary unavailable: {e}")
            return prompt, words
        learned = [w for w in extras.get('hotwords') or [] if w]
        if learned:
            words = ", ".join(([words] if words else []) + learned)
        terms = [t for t in extras.get('prompt_terms') or [] if t]
        if terms and model is self.model:
            prompt = f"{prompt} Terms: {', '.join(terms)}." if prompt else f"Terms: {', '.join(terms)}."
        return prompt, words

    # One practice reading, word by word: the text, each word with Whisper's
    # confidence, and the language and model used. Routed like a dictation
    # (`language` None = your Language setting, 'auto' = detect). With
    # `with_vocabulary`, `prompt` plus your favored words and learned items;
    # without, nothing: what Whisper hears from your voice alone. None when
    # the model isn't loaded.
    def transcribe_words(self, audio_data: np.ndarray, language: Optional[str] = None,
                         prompt: Optional[str] = None, with_vocabulary: bool = True) -> Optional[dict]:
        if audio_data is None or len(audio_data) == 0:
            return None
        if self.model is None and not self.ensure_loaded():
            return None
        audio = np.asarray(audio_data, dtype=np.float32).reshape(-1)

        def decode():
            model, key, lang, routed_prompt, _probability = self._route(audio, language)
            # Word-level practice scoring requires a local Whisper model.
            if isinstance(model, str):
                model, key = self.model, self.model_key
            kwargs = dict(beam_size=self.beam_size, language=lang, task='transcribe',
                          condition_on_previous_text=False, word_timestamps=True)
            if with_vocabulary:
                # The second model never takes a prompt (see _route).
                base = (prompt or None) if model is self.model else None
                full_prompt, words = self._with_learned(model, lang, base, self.hotwords)
                if full_prompt:
                    kwargs['initial_prompt'] = full_prompt
                if words:
                    kwargs['hotwords'] = words
            segments, info = model.transcribe(audio, **kwargs)
            words_out = []
            for segment in segments:
                for w in getattr(segment, 'words', None) or []:
                    words_out.append({'word': w.word, 'prob': round(float(w.probability), 3),
                                      'start': round(float(w.start), 2), 'end': round(float(w.end), 2)})
            written = info.language
            if getattr(self, '_tagged', None):
                written = self._written_language(''.join(w['word'] for w in words_out), self._tagged)
            return words_out, written, key

        try:
            words, detected, used_key = self._run_decode(decode, len(audio) / 16000)
        except Exception as e:
            self.logger.error(f"Practice transcription failed: {e}")
            return None
        return {'text': ''.join(w['word'] for w in words).strip(), 'words': words,
                'language': detected, 'model': used_key}

    # The clip's language and how sure the main model is. Without a list, an
    # unsure guess (under 50%) comes back as None so Whisper decides while
    # transcribing. With a list, the best-scoring listed language always wins,
    # and the certainty is its share among the listed ones: Icelandic 55%,
    # Hebrew 30%, English 5% with [en, he] gives Hebrew at 86%. The raw score
    # of the language picked (30% there) is kept too: the share is always high
    # with a short list, and auto-dictation's "is this even speech?" guard
    # needs how sure Whisper really was.
    def _detect_language(self, audio: np.ndarray, allowed: list) -> tuple:
        # English-only models (base.en, ...) can't detect; they only do English.
        if not getattr(getattr(self.model, 'model', None), 'is_multilingual', True):
            return 'en', None
        detected, probability, all_probs = self._detect_on_speech(audio)
        self._raw_top_language = detected
        if not allowed:
            self.logger.info(f"Detected {detected} ({probability:.2f})")
            self._raw_language_probability = probability
            return (detected if probability >= 0.5 else None), probability
        scores = {code: score for code, score in (all_probs or []) if code in allowed}
        total = sum(scores.values())
        if not total:
            self.logger.info(f"Detected {detected} ({probability:.2f}); no score for {', '.join(allowed)}")
            return (detected if detected in allowed else None), None
        best = max(scores, key=scores.get)
        share = scores[best] / total
        self._raw_language_probability = scores[best]
        self.logger.info(f"Detected {detected} ({probability:.2f}); among {', '.join(allowed)}: {best} ({share:.2f})")
        return best, share

    # Language detection listens to the speech only when voice detection is
    # on: a quiet or noisy start otherwise drags the guess down. A clip where
    # it finds no speech is detected whole.
    def _detect_on_speech(self, audio: np.ndarray):
        if self.vad_filter and len(audio) >= 16000:
            try:
                return self.model.detect_language(audio, vad_filter=True)
            except Exception as e:
                self.logger.debug(f"Language detection on speech only failed ({e}); using the whole clip")
        return self.model.detect_language(audio)

    # Fail fast when the CUDA runtime is incomplete. The model itself loads
    # without cuBLAS/cuDNN; their absence only shows on the first inference,
    # as a hang rather than an error (issue #15). Raising RuntimeError here
    # routes through the caller's GPU-failure path, which offers GPU setup or
    # CPU instead of freezing on the user's first dictation.
    def _verify_gpu_runtime(self):
        try:
            from .hardware_detection import missing_gpu_libraries
        except ImportError:
            return  # no platform backend (Linux CI): nothing to probe
        missing = missing_gpu_libraries()
        if missing:
            raise RuntimeError(
                f"CUDA libraries not found: {', '.join(missing)}. "
                "Re-run GPU setup to install them, or switch to CPU."
            )

    def _load_model_async(self,
                          new_model_key: str,
                          progress_callback: Optional[Callable[[str], None]] = None):
        def _background_loader():
            # Capture before any callback so the except handler can always restore
            # it (a progress_callback that raises must not cause UnboundLocalError).
            old_model_key = self.model_key
            try:
                if progress_callback:
                    progress_callback("Checking model cache...")

                was_cached = self._is_model_cached(new_model_key)

                if progress_callback:
                    if was_cached:
                        progress_callback("Loading cached model...")
                    else:
                        progress_callback("Downloading model...")

                self.logger.info(f"Loading Whisper model: {new_model_key} (async)")

                model_source = self._get_model_source(new_model_key)
                new_model = ENGINE_THREAD.run(
                    WhisperModel,
                    model_source,
                    device=self.device,
                    device_index=self.device_index if self.device == 'cuda' else 0,
                    compute_type=self.compute_type
                )
                self.model = new_model

                self.model_key = new_model_key
                self.logger.info(f"Whisper model [{new_model_key}] loaded successfully (async)")

                if progress_callback:
                    progress_callback("Model ready!")

            except Exception as e:
                self.model_key = old_model_key
                self.logger.error(f"Failed to load Whisper model async: {e}")
                if progress_callback:
                    progress_callback(f"Failed to load model: {e}")
                raise
            finally:
                self._loading_thread = None
                self._progress_callback = None

        if self._loading_thread and self._loading_thread.is_alive():
            self.logger.warning("Model loading already in progress, ignoring new request")
            return
        
        self._progress_callback = progress_callback
        self._loading_thread = threading.Thread(target=_background_loader, daemon=True)
        self._loading_thread.start()
    
    def is_loading(self) -> bool:
        return self._loading_thread is not None and self._loading_thread.is_alive()
    

    def _warmup(self):
        try:
            silent = np.zeros(16000, dtype=np.float32)
            t0 = time.time()
            segments, _ = self.model.transcribe(
                silent, language=self.language, beam_size=1, vad_filter=False
            )
            for _ in segments:
                pass
            self.logger.info(f"Whisper warmup completed in {time.time() - t0:.2f}s")
        except Exception as e:
            self.logger.debug(f"Whisper warmup skipped: {e}")

    # Mono float32 @ 16 kHz in, plain text out (None/'' when there's no speech).
    # An optional VAD pre-check short-circuits silent clips so we don't pay for a
    # full decode on an accidental hotkey press. Callers rely on this contract —
    # whisper_engine_cpp and system_audio both feed it the same array shape.
    # `use_prompt=False` leaves out the dictation prompt (meeting mode): it is
    # a style hint for the app in front ("Friendly tone."), which a meeting
    # never wants, and on a short or quiet clip Whisper writes it back as text.
    # The wake word's checks pass `beam_size` (1, fast), `task` ("transcribe",
    # even under the Translate profile) and `quiet`: nothing printed or logged
    # about the text, and `last_info` left to the dictation it describes.
    # `hotwords` replaces your favored words for one call: the wake word's
    # spelling, so Whisper writes "Hey Avia" and not "hey yeah".
    # `pieces`, a list, gets each piece with Whisper's numbers on how sure it
    # was: a quiet call has no `last_info`, and the wake check needs them.
    # The event a Stop sets; made on first use.
    def _stop_flag(self) -> threading.Event:
        stop = self.__dict__.get('_stop')
        if stop is None:
            stop = self._stop = threading.Event()
        return stop

    # Stop the dictation being transcribed: Whisper ends at its next segment.
    def cancel(self):
        self._stop_flag().set()

    # Sends a clip routed to an online second model (e.g. "openai/gpt-4o-transcribe")
    # to the provider over HTTPS, records cost in the usage ledger, and sets last_info.
    # Returns (True, text_or_None) on success, or (False, None) so the caller falls
    # back cleanly to the local main model when over budget or on any provider error.
    def _transcribe_online_second(self, spec: str, audio: np.ndarray, lang: Optional[str],
                                  use_prompt: bool, hotwords: Optional[str], pieces: Optional[list],
                                  detected_probability: Optional[float],
                                  raw_probability: Optional[float]) -> tuple:
        from .llm import describe_error, routing
        from .llm.providers import PROVIDERS
        from .online_stt.audio import RATE, to_wav
        from .online_stt.engine import TRANSPORTS
        from .usage import budget, ledger

        if budget.over():
            self.logger.info(f"Online second model [{spec}] skipped (monthly budget used up); using local [{self.model_key}]")
            return False, None
        parsed = routing.parse(spec)
        if not parsed or parsed[0] not in TRANSPORTS:
            return False, None
        provider_id, model_name = parsed
        seconds = len(audio) / RATE
        words = self.hotwords if hotwords is None else hotwords
        if hotwords is None and use_prompt:
            _, words = self._with_learned(None, lang, None, self.hotwords)
        prompt_text = str(words or '').strip() if use_prompt else ''
        started = time.monotonic()
        try:
            text, info = TRANSPORTS[provider_id](
                PROVIDERS[provider_id].key(), model_name, to_wav(audio), language=lang or '',
                prompt=prompt_text, timeout=max(60.0, seconds),
                speaks=tuple(getattr(self, 'allowed_languages', None) or ()))
        except Exception as e:
            why = describe_error(provider_id, e)
            self.logger.warning(f"Online second model [{spec}] failed ({why}); falling back to local [{self.model_key}]")
            return False, None

        elapsed = time.monotonic() - started
        rec = ledger.record('dictation', spec, seconds=info.get('billed_seconds') or seconds,
                            tokens_in=info['tokens_in'], tokens_out=info['tokens_out'],
                            audio_tokens=info['audio_tokens'])
        cost = rec.get('cost')
        print(f"   ✓ {spec} transcribed in {elapsed:.1f} s" + (f" · ${cost:.4f}" if cost is not None else ''))
        if text:
            print(f"   ✓ Transcribed: '{text}'")
        self.logger.info(f"Online second model {spec} ({lang}) in {elapsed:.2f}s, {seconds:.1f}s audio, "
                         f"cost {cost if cost is not None else 'unknown'}")
        # Written in a language you don't speak: the local main model, which
        # picks only from your languages, writes it instead.
        from .online_stt.audio import outside_languages
        why = outside_languages(text, info.get('language') or '', getattr(self, 'allowed_languages', None) or [])
        if why:
            self.logger.info(f"Online second model's answer isn't in your languages ({why}); local [{self.model_key}] writes it")
            return False, None
        if pieces is not None:
            pieces.extend(info['segments'])
        confidence = detected_probability if detected_probability is not None else 1.0
        raw = raw_probability if raw_probability is not None else confidence
        self.last_info = {
            'language': info.get('language') or lang or '',
            'language_probability': round(float(confidence or 0), 3),
            'language_raw_probability': round(float(raw or 0), 3),
            'audio_seconds': round(seconds, 2),
            'seconds': round(elapsed, 2),
            'model': spec,
            'device': provider_id,
            'compute_type': '',
            'beam_size': 0,
            'backend': 'online',
            'cost': cost,
            'segments': info['segments'],
        }
        return True, (text or None)

    def transcribe_audio(self,
                         audio_data: np.ndarray,
                         language: Optional[str] = None,
                         use_prompt: bool = True,
                         beam_size: Optional[int] = None,
                         task: Optional[str] = None,
                         quiet: bool = False,
                         hotwords: Optional[str] = None,
                         pieces: Optional[list] = None,
                         chat_language: str = '') -> Optional[str]:
        if self.model is None and not self.ensure_loaded():
            return None
        if not quiet:
            self._stop_flag().clear()     # a Stop belongs to the dictation it was pressed on

        if audio_data is None or len(audio_data) == 0:
            self.logger.warning("No audio data to transcribe")
            return None
        
        try:
            speech_detected = True
            if self.vad_manager and self.vad_manager.is_available():
                speech_detected = self.vad_manager.check_audio_for_speech(audio_data)
            
            if not speech_detected:
                if not quiet:
                    print("   ✗ No speech detected, skipping transcription")
                return None
                       
            start_time = time.time() # Time transcription for user feedback
            
            # Prep audio for faster-whisper
            if len(audio_data.shape) > 1:
                audio_data = audio_data.flatten()
            
            audio_data = audio_data.astype(np.float32)
            
            # The segments come back as a lazy generator; consuming it is where
            # the decoding runs, so that stays on the engine thread too, along
            # with picking the model. Each piece keeps Whisper's own numbers on
            # how sure it was, so auto-dictation can leave out what was noise.
            # `redo`: decode again told this language, on the main model,
            # without routing (which would reset the guess) and without the
            # prompt or favored words: written in English, they pulled the
            # Hebrew redo to Latin letters ("Ganttahini" for כן תכיני).
            def decode(redo: Optional[str] = None):
                if redo:
                    model, key, lang, prompt, detected_probability = self.model, self.model_key, redo, None, None
                else:
                    model, key, lang, prompt, detected_probability = self._route(audio_data, language, chat_language)
                # Online second model: hand off outside ENGINE_THREAD so the GPU
                # thread isn't blocked by HTTP; quiet/translate stay local.
                if isinstance(model, str):
                    if quiet or (task or self.task) == 'translate':
                        model, key = self.model, self.model_key
                    else:
                        return ('online', model, lang, detected_probability,
                                getattr(self, '_raw_language_probability', None))
                kwargs = dict(beam_size=beam_size or self.beam_size, language=lang, task=task or self.task,
                              condition_on_previous_text=False)
                # Learned words join yours only on ordinary calls: the wake
                # word passes its own spelling as `hotwords`.
                if redo:
                    words = None
                elif hotwords is None and use_prompt:
                    prompt, words = self._with_learned(model, lang, prompt, self.hotwords)
                else:
                    words = self.hotwords if hotwords is None else hotwords
                if prompt and use_prompt:
                    kwargs["initial_prompt"] = prompt
                if words:
                    kwargs["hotwords"] = words
                # A wake check is a short burst already cut by VAD; a dictation
                # loses its silences here, where Whisper invents words.
                if self.vad_filter and not quiet:
                    kwargs["vad_filter"] = True
                    kwargs["vad_parameters"] = dict(VAD_PARAMETERS)
                segments, info = model.transcribe(audio_data, **kwargs)
                segments = take_segments(segments, None if quiet else self._stop_flag())
                pieces = [{'text': s.text, 'start': float(s.start), 'end': float(s.end),
                           'no_speech_prob': round(float(s.no_speech_prob), 3),
                           'avg_logprob': round(float(s.avg_logprob), 3),
                           'compression_ratio': round(float(s.compression_ratio), 2)} for s in segments]
                return pieces, info, key, detected_probability, getattr(self, '_raw_language_probability', None)

            audio_seconds = len(audio_data) / 16000
            result = self._run_decode(decode, audio_seconds)
            if isinstance(result, tuple) and result and result[0] == 'online':
                _, spec, online_lang, detected_probability, raw_probability = result
                ok, online_text = self._transcribe_online_second(
                    spec, audio_data, online_lang, use_prompt, hotwords, pieces,
                    detected_probability, raw_probability)
                if ok:
                    return online_text
                # Online second model failed or over budget: fall back to the local main model.
                result = self._run_decode(lambda: decode(online_lang), audio_seconds)
            decoded, info, used_key, detected_probability, raw_probability = result
            # If an online second model is configured and local Whisper produced
            # a very low-confidence decode (garbled/hallucinated), rescue it online.
            online_second = getattr(self, 'language_model_online', None)
            if online_second and not quiet and (task or self.task) != 'translate' and decoded:
                local_conf = self._confidence(decoded)
                if local_conf is not None and local_conf < -0.75:
                    self.logger.info(f"Low local confidence ({local_conf:.2f}); rescuing with online second model [{online_second}]")
                    ok, online_text = self._transcribe_online_second(
                        online_second, audio_data, info.language, use_prompt, hotwords, pieces,
                        detected_probability, raw_probability)
                    if ok:
                        return online_text
            redo_from_chat = False
            if not quiet:
                redo = self._redo_language(info.language, chat_language, language, audio_seconds,
                                           ''.join(p['text'] for p in decoded).strip(), task or self.task)
                if redo:
                    again, again_info, again_key, _, _ = self._run_decode(lambda: decode(redo), audio_seconds)
                    before, after = self._confidence(decoded), self._confidence(again)
                    if self._redo_wins(decoded, again):
                        self.logger.info(f"Short clip written in {info.language} ({before:.2f}), this chat is in "
                                         f"{redo}: heard again in {redo} ({after:.2f}), kept")
                        decoded, info, used_key, redo_from_chat = again, again_info, again_key, True
                    else:
                        self.logger.info(f"Short clip written in {info.language} ({before if before is not None else 0:.2f}); "
                                         f"heard again in {redo} ({after if after is not None else 0:.2f}), not clearer")
            if pieces is not None:
                pieces.extend(decoded)
            pieces = decoded
            transcribed_text = ''.join(p['text'] for p in pieces).strip()
            if quiet:
                self.logger.debug(f"Wake check: {time.time() - start_time:.2f}s, {len(transcribed_text)} chars")
                return transcribed_text or None

            end_time = time.time()
            transcription_time = end_time - start_time
            print(f"   ✓ Transcription completed in {transcription_time:.1f} seconds")

            # Log some info about what we transcribed. A language Koli detected
            # and passed on reads as certain to Whisper; the detection's own
            # confidence is the honest one.
            detected_language = info.language
            if getattr(self, '_tagged', None):
                detected_language = self._written_language(transcribed_text, self._tagged)
            confidence = detected_probability if detected_probability is not None else info.language_probability
            # `language_raw_probability`: Whisper's own score for the language
            # picked (not its share of your language list), for the guards;
            # `audio_seconds`: how long the clip was.
            raw = raw_probability if raw_probability is not None else confidence
            self.last_info = {
                'language': detected_language,
                'language_probability': round(float(confidence or 0), 3),
                'language_raw_probability': round(float(raw or 0), 3),
                'audio_seconds': round(len(audio_data) / 16000, 2),
                'seconds': round(transcription_time, 2),
                'model': used_key, 'device': self.device,
                'compute_type': self.compute_type, 'beam_size': self.beam_size,
                'backend': 'faster_whisper',
                'segments': pieces,
            }
            # Whisper was unsure and the chat's language decided (History and
            # the kept clip show it).
            if getattr(self, '_language_from_chat', False) or redo_from_chat:
                self.last_info['language_from'] = 'chat'
            # ivrit.ai alone was told this language instead of detecting: short
            # English in Hebrew letters gets a second look (smart_correction).
            if getattr(self, '_tagged', None):
                self.last_info['tagged'] = self._tagged
            self.logger.info(f"Transcription complete. Language: {detected_language} (confidence: {confidence:.2f}) - Time: {transcription_time:.2f}s")
            # The numbers only, never the text: why a piece was kept or left out.
            self.logger.info("Pieces (no-speech / log-prob / repetition): " + ', '.join(
                f"{p['no_speech_prob']:.2f}/{p['avg_logprob']:.2f}/{p['compression_ratio']:.1f}" for p in pieces))
            if self.log_transcriptions:
                self.logger.info(f"Transcribed text: '{transcribed_text}'")
            else:
                self.logger.info(f"Transcribed {len(transcribed_text)} chars")
            
            if transcribed_text:
                print(f"   ✓ Transcribed: '{transcribed_text}'")
                return transcribed_text
            else:
                self.logger.info("Transcription was empty")
                return None
                
        except Exception as e:
            self.logger.error(f"Transcription failed: {e}")
            if not quiet:   # a failing wake check would otherwise pop a problem per burst
                _report_problem(f"Transcription failed: {e}")
            return None
    
    
    # ── Unloading when idle ──────────────────────────────────────────────────
    # whisper.unload_after_minutes frees the card's (or RAM's) memory while
    # Koli sits unused (after Handy). The state manager decides when; the next
    # use loads the model again, and a hotkey press starts that load while you
    # speak.

    def _load_lock(self) -> threading.Lock:
        return self.__dict__.setdefault('_loading_lock', threading.Lock())

    def unload_idle(self) -> bool:
        with self._load_lock():
            if self.model is None:
                return False
            self.unload()
            self._idle_unloaded = True
        return True

    # Loads the model again after unload_idle; True when a model is ready.
    # A model never loaded or swapped out stays as it is.
    def ensure_loaded(self) -> bool:
        if self.model is not None:
            return True
        if not self.__dict__.get('_idle_unloaded'):
            return False
        with self._load_lock():
            if self.model is None:
                try:
                    self._load_model()
                    self._idle_unloaded = False
                except Exception as e:
                    self.logger.error(f"Could not load the model again: {e}")
                    _report_problem(f"The speech model couldn't be loaded again: {e}")
        return self.model is not None

    @property
    def idle_unloaded(self) -> bool:
        return bool(self.__dict__.get('_idle_unloaded')) and self.model is None

    # ── When the model hangs or the graphics card fails ──────────────────────
    # A decode gets a deadline from the clip's length (after Handy's: GPU 10x
    # the audio, at least a minute; CPU 20x, at least five minutes). A hang or
    # a CUDA error moves this engine to a fresh model on the CPU for the rest
    # of the session (the card may stay broken until a restart) and the clip
    # is decoded once more there; a hang on the CPU reloads the CPU model, as
    # CTranslate2's single worker would otherwise queue behind the stuck call.
    LOAD_DEADLINE_S = 300.0

    def _deadline_for(self, audio_seconds: float) -> float:
        if getattr(self, 'device', 'cpu') == 'cuda':
            return max(60.0, 10.0 * audio_seconds)
        return max(300.0, 20.0 * audio_seconds)

    @staticmethod
    def _is_gpu_error(error) -> bool:
        text = str(error).lower()
        return any(s in text for s in ('cuda', 'cublas', 'cudnn', 'out of memory', 'device-side'))

    # Runs `decode` on the engine thread within the deadline; after a hang or
    # a graphics card error, recovers and runs it once more.
    def _run_decode(self, decode, audio_seconds: float):
        generation = self.__dict__.get('_model_generation', 0)
        try:
            return ENGINE_THREAD.run_with_deadline(self._deadline_for(audio_seconds), decode)
        except Exception as e:
            on_gpu = getattr(self, 'device', 'cpu') == 'cuda'
            recoverable = isinstance(e, EngineTimeout) or (on_gpu and self._is_gpu_error(e))
            if not recoverable or not self._recover(e, generation):
                raise
        return ENGINE_THREAD.run_with_deadline(self._deadline_for(audio_seconds), decode)

    # A fresh CPU model in place of the one that failed. `generation` is the
    # model the failing call used: when another call already recovered, its
    # model is used as it is. True when a model is ready to retry with.
    def _recover(self, error, generation: int) -> bool:
        lock = self.__dict__.setdefault('_recover_lock', threading.Lock())
        with lock:
            if self.__dict__.get('_model_generation', 0) != generation:
                return True
            from_gpu = self.device == 'cuda'
            self.logger.error(f"Speech model failed on the {'GPU' if from_gpu else 'CPU'} ({error}); "
                              "loading a fresh model on the CPU")
            try:
                fresh = ENGINE_THREAD.run_with_deadline(
                    self.LOAD_DEADLINE_S, WhisperModel, self._get_model_source(self.model_key),
                    device='cpu', compute_type='int8')
            except Exception as load_error:
                self.logger.error(f"Could not load the model on the CPU: {load_error}")
                return False
            self.model = fresh
            self.device, self.compute_type = 'cpu', 'int8'
            if from_gpu:
                # The second model was on the card too; dictation carries on
                # with the main one.
                self.language_model = None
            self._model_generation = generation + 1
        if from_gpu:
            _report_problem("The graphics card stopped working for transcription, so Koli switched to the "
                            "CPU for now (slower). Restart Koli to use the graphics card again.")
        else:
            _report_problem("The speech model stopped answering and was restarted.")
        return True

    # Gives the graphics memory back now instead of whenever Python collects
    # the engine: after a few model switches the old weights would otherwise
    # keep a card too full for a second model. Called on a swapped-out engine.
    def unload(self) -> None:
        def free():
            for model in (self.model, getattr(self, 'language_model', None)):
                if model is None:
                    continue
                try:
                    model.model.unload_model()
                except Exception as e:
                    self.logger.debug(f"Unloading a model failed: {e}")
        ENGINE_THREAD.run(free)
        self.model = None
        self.language_model = None
        self.language_model_online = None
        self.logger.info(f"Unloaded [{self.model_key}]"
                         + (f" and [{self.language_model_key}]" if getattr(self, 'language_model_key', None) else ''))

    def change_model(self,
                     new_model_key: str,
                     progress_callback: Optional[Callable[[str], None]] = None):
        
        if new_model_key == self.model_key:
            if progress_callback:
                progress_callback("Model already loaded")
            return
        
        self._load_model_async(new_model_key, progress_callback)
    