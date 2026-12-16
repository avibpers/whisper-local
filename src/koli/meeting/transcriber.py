# meeting/transcriber.py
# Turns meeting chunks into transcript turns on one background worker. The
# Whisper engine is shared with dictation, so the worker waits whenever a
# dictation is being recorded or transcribed; the queue just grows and the
# panel shows how far behind it is. Sentences Whisper made up are dropped.
# Mic chunks are "You"; a loopback chunk is split by voice (diarize.py) and
# each voice gets a speaker from the tracker, one turn per voice. When the
# meeting app says who was talking (Google Meet, meet_feed.py), that name is
# the speaker and the audio teaches their voiceprint; while Meet's captions
# are the transcript, chunks come "voice only" and just teach voiceprints.

import collections
import logging
import queue
import threading
import time
from typing import Callable, List, Optional

import numpy as np

from ..online_stt import record_local
from ..usage.ledger import for_meeting
from ..dictation_cleanup import SHORT_CLIP_MIN_LOGPROB, SHORT_CLIP_S, is_prompt_echo, unsure_piece
from .diarize import parts_by_voice, voice_audio, voice_runs, voice_seconds
from .speakers import SpeakerTracker

logger = logging.getLogger(__name__)

RATE = 16000
MIN_RUN_S = 0.8           # a voice's run shorter than this isn't worth sending on its own
# A clip under SHORT_CLIP_S that Whisper wasn't clearly sure of is dropped
# whole (dictation_cleanup; auto-dictation uses the same rule). From a real
# Hebrew Meet: made-up clips under 2 s ("Bet.", "PR in Chile.", "We'll see
# you next time.") scored -0.45 to -1.12 log-prob per word, while real short
# speech ("כל פעם לפני שעולה גרסה.", 1.95 s) scored -0.09.


# The pieces (Whisper segments) of one clip worth keeping. Each is checked
# the way auto-dictation checks a clip nobody chose to record (silence,
# word-by-word certainty, repetition; mic garbage scored -1.5 to -4.5), and
# a short clip must be clearly sure. Without piece numbers (another
# backend), the whole text is one piece.
def believable_pieces(text: str, info: dict, seconds: float) -> List[dict]:
    pieces = [p for p in (info or {}).get('segments') or [] if (p.get('text') or '').strip()]
    if not pieces:
        return [{'text': text, 'start': 0.0, 'end': seconds}]
    if seconds < SHORT_CLIP_S and any(p.get('avg_logprob', 0) < SHORT_CLIP_MIN_LOGPROB for p in pieces):
        return []
    return [p for p in pieces if not unsure_piece(p)]


# ── Your microphone hearing the call ─────────────────────────────────────────
# Headphones leak: a real call reached the headset's own microphone 38 dB
# under the call, and Whisper turned that whisper into "You" sentences while
# nobody was speaking. A leak is far quieter than the call at the same moment
# AND rises and falls with it (0.63 measured); your own voice is neither, even
# on a microphone set very low. Loudness is tracked in 50 ms steps.
STEP_S = 0.05
LEAK_GAP_DB = 20.0        # the call is at least this much louder than the mic chunk
LEAK_FOLLOW = 0.45        # and the mic's loudness follows the call's this closely
CALL_HISTORY = 20 * 60 * 20   # 20 minutes of 50 ms steps

# ── Is it you? ───────────────────────────────────────────────────────────────
# A leak can be too garbled for the text check ("So great, Ilona, please
# send" came out "So we're going to be sending someone to DC") and too short
# for the loudness check, but it still sounds like the person on the call.
# Your own voice is learned on the meeting microphone from what you said
# while the call was silent (nothing can leak then); a "You" chunk spoken
# over the call is kept only when it sounds about as much like you as like
# anyone on the call. Until your voice is known, only a chunk that clearly
# sounds like a call speaker is dropped.
CALL_QUIET_DB = -45.0     # the call never got louder than this during the chunk: it was silent
LEARN_MIN_S = 2.0         # a chunk this long, over a silent call, teaches your voice
YOU_FIRM = 3              # chunks of your voice before it is trusted
CALL_VOICE = 0.55         # your voice unknown: sounding this much like a call speaker drops the chunk
YOU_MARGIN = 0.05         # your voice known: you may sound this much less like you than like the call

# ── Named by the meeting app ─────────────────────────────────────────────────
TEACH_MIN_S = 1.0         # speech a chunk needs before it teaches a named voiceprint (short ones are noisy)
TEACH_CLIP_S = 6.0        # a voice-only chunk teaches from this much of its middle: enough for a voiceprint, and cheap


# Whether a microphone chunk's voiceprint `vec` is you: `you` is your
# voiceprint (None until known), `others` the call speakers' voiceprints.
def sounds_like_you(vec, you, others: list) -> bool:
    # Voiceprints from another speaker model have another size: not comparable.
    others = [c for c in others if np.shape(c) == np.shape(vec)]
    if you is not None and np.shape(you) != np.shape(vec):
        you = None
    sim_call = max((float(np.dot(vec, c)) for c in others), default=-1.0)
    if you is not None:
        return float(np.dot(vec, you)) + YOU_MARGIN >= sim_call
    return sim_call < CALL_VOICE


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def loudness_steps(samples) -> np.ndarray:
    samples = np.asarray(samples, dtype=np.float32).reshape(-1)
    step = int(STEP_S * RATE)
    n = len(samples) // step
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    rms = np.sqrt(np.mean(samples[:n * step].reshape(n, step) ** 2, axis=1))
    return (20 * np.log10(rms + 1e-5)).astype(np.float32)


# Is `mic` (loudness steps from wall-clock `t0`) the call leaking in? `call`
# is [(time, dB)] of the call around that time. The streams' clocks differ by
# a little, so the best of small time shifts counts.
def is_leak(mic: np.ndarray, t0: float, call: list) -> bool:
    if len(mic) < 20 or len(call) < 20:
        return False
    times = np.array([c[0] for c in call])
    levels = np.array([c[1] for c in call], dtype=np.float32)
    mic_times = t0 + np.arange(len(mic)) * STEP_S
    best = -1.0
    for shift in np.arange(-0.3, 0.301, STEP_S):
        aligned = np.interp(mic_times + shift, times, levels, left=-100.0, right=-100.0)
        if np.std(aligned) < 1e-3 or np.std(mic) < 1e-3:
            continue
        follow = float(np.corrcoef(mic, aligned)[0, 1])
        if follow > best:
            best, call_level = follow, float(np.percentile(aligned, 75))
    if best < LEAK_FOLLOW:
        return False
    return call_level - float(np.percentile(mic, 75)) >= LEAK_GAP_DB


# The middle `seconds` of a chunk (all of it when shorter): a chunk's edges are
# where another person's words are most likely to have slipped in.
def middle_of(audio, seconds: float):
    keep = int(seconds * RATE)
    extra = len(audio) - keep
    return audio[extra // 2:extra // 2 + keep] if extra > 0 else audio


class MeetingTranscriber:
    def __init__(self, engine_provider: Callable, is_busy: Callable[[], bool], tracker: SpeakerTracker,
                 language_provider: Callable[[], str], on_turn: Callable[[dict], None],
                 on_speaker: Callable[[dict, Optional[str]], None], on_pending: Callable[[Optional[str]], None],
                 on_behind: Callable[[float], None], poll_s: float = 0.1,
                 keep_audio: Optional[Callable[[dict], None]] = None,
                 name_at: Optional[Callable[[Optional[str], float, float], Optional[str]]] = None):
        self.engine_provider = engine_provider
        self.is_busy = is_busy
        self.tracker = tracker
        self.language_provider = language_provider
        self.on_turn = on_turn
        self.on_speaker = on_speaker
        self.on_pending = on_pending
        self.on_behind = on_behind
        self.poll_s = poll_s
        self.keep_audio = keep_audio      # saves a chunk's audio when meeting.keep_audio is on
        # (meeting id, t0, t1) -> the one other person the meeting app saw
        # talking then, or None (Google Meet through the extension).
        self.name_at = name_at
        # Finds the voices in a chunk: audio -> [(start_s, end_s, voice)];
        # set once its model is loaded, until then a chunk is one voice.
        self.split: Optional[Callable[[np.ndarray], list]] = None
        self._call = collections.deque(maxlen=CALL_HISTORY)   # (time, dB) of the call, 50 ms steps
        self._you_saved = None            # your voiceprint from earlier meetings, or None
        self._you_sum, self._you_n = None, 0   # your voice learned in this meeting
        self._queue = queue.Queue()
        self._queued_s = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.working = False

    def queued_seconds(self) -> float:
        with self._lock:
            return self._queued_s

    # Every block of call audio, as it arrives (ending at wall-clock `t_end`):
    # its loudness is what a microphone chunk is compared with.
    def note_call(self, samples, t_end: float):
        levels = loudness_steps(samples)
        start = t_end - len(levels) * STEP_S
        with self._lock:
            self._call.extend((start + i * STEP_S, float(db)) for i, db in enumerate(levels))

    def _call_around(self, t0: float, t1: float) -> list:
        with self._lock:
            return [c for c in self._call if t0 - 1.0 <= c[0] <= t1 + 1.0]

    # ── Your voice ───────────────────────────────────────────────────────────

    # A meeting starts: your voice from earlier meetings (or None), and
    # nothing learned in this one yet.
    def set_you(self, voiceprint=None):
        self._you_saved = _unit(voiceprint) if voiceprint is not None else None
        self._you_sum, self._you_n = None, 0

    # Your voice as learned in this meeting: (voiceprint, chunks), or None.
    def you_learned(self) -> Optional[tuple]:
        if self._you_n == 0:
            return None
        return [float(x) for x in _unit(self._you_sum)], self._you_n

    def _you_now(self):
        if self._you_n >= YOU_FIRM:
            learned = _unit(self._you_sum)
            return _unit(learned + self._you_saved) if self._you_saved is not None else learned
        return self._you_saved

    # (keep, voiceprint to learn from or None) for a microphone chunk.
    def _check_you(self, chunk: dict) -> tuple:
        embed = self.tracker.embed
        if embed is None:
            return True, None
        try:
            vec = embed(chunk['audio'])
        except Exception as e:
            logger.debug(f"Voiceprint of a microphone chunk failed: {e}")
            vec = None
        if vec is None:
            return True, None
        vec = _unit(vec)
        call = [db for t, db in self._call_around(chunk['t0'], chunk['t1']) if chunk['t0'] <= t <= chunk['t1']]
        if not call or max(call) <= CALL_QUIET_DB:
            long_enough = len(chunk['audio']) / RATE >= LEARN_MIN_S
            return True, (vec if long_enough else None)
        others = [_unit(s['centroid']) for s in self.tracker.export() if s['count'] >= 2]
        return sounds_like_you(vec, self._you_now(), others), None

    def submit(self, chunk: dict):
        with self._lock:
            self._queued_s += float(chunk['t1'] - chunk['t0'])
            behind = self._queued_s
        self._queue.put(chunk)
        self.on_behind(round(behind, 1))

    # Drop what is queued (a meeting ended or was cancelled).
    def clear(self):
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass
        with self._lock:
            self._queued_s = 0.0
        self.on_behind(0.0)

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name='meeting-transcriber')
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._queue.put(None)
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(5.0)

    def _run(self):
        while not self._stop.is_set():
            chunk = self._queue.get()
            if chunk is None:
                break
            while self.is_busy() and not self._stop.is_set():
                time.sleep(self.poll_s)
            if self._stop.is_set():
                break
            self.working = True
            try:
                self._transcribe(chunk)
            except Exception as e:
                logger.error(f"Meeting chunk failed: {e}")
            finally:
                with self._lock:
                    self._queued_s = max(0.0, self._queued_s - float(chunk['t1'] - chunk['t0']))
                    behind = self._queued_s
                self.on_behind(round(behind, 1))
                self.on_pending(None)
                self.working = False

    def _transcribe(self, chunk: dict):
        if chunk.get('voice_only'):
            # Meet's captions are this meeting's transcript: no Whisper, the
            # audio only teaches the voice of whoever Meet says was talking.
            self._keep_audio(chunk)
            self._learn_voice(chunk)
            return
        engine = self.engine_provider()
        if engine is None:
            return
        self.on_pending(chunk['stream'])
        self._keep_audio(chunk)
        if chunk['stream'] == 'mic' and is_leak(loudness_steps(chunk['audio']), chunk['t0'],
                                                self._call_around(chunk['t0'], chunk['t1'])):
            logger.info("Left out a microphone chunk that was the call leaking in")
            return
        learn = None
        if chunk['stream'] == 'mic':
            keep, learn = self._check_you(chunk)
            if not keep:
                logger.info("Left out a microphone chunk that sounds like the call, not you")
                return
        # A model that gives no timings can't say which words fall in which
        # voice: with several voices in the chunk, each is sent on its own.
        voices = None
        if chunk['stream'] == 'loopback' and not getattr(engine, 'gives_timings', True):
            voices = self._voices_in(chunk['audio'])
            if len({v for _, _, v in voices}) >= 2:
                self._transcribe_by_voice(engine, chunk, voices)
                return
        # No dictation prompt: it's a style hint for the app in front, and on a
        # short or quiet clip Whisper wrote it back as the turn ("Friendly tone.").
        # The call's cost lands on this meeting (an online model's own record,
        # or a free one naming the local model).
        with for_meeting(chunk.get('meeting_id')):
            text = engine.transcribe_audio(chunk['audio'], language=self.language_provider() or 'auto', use_prompt=False)
        info = getattr(engine, 'last_info', None) or {}
        if text:
            record_local('meeting', info, chunk.get('meeting_id'))
        if not text or is_prompt_echo(text, getattr(engine, 'initial_prompt', None), info):
            return
        lang = info.get('language') or ''
        seconds = len(chunk['audio']) / RATE
        pieces = believable_pieces(text, info, seconds)
        if not pieces:
            logger.info(f"Dropped a {seconds:.1f} s {chunk['stream']} clip Whisper wasn't sure of")
            return
        base = {'stream': chunk['stream'], 'lang': lang, 'meeting_id': chunk.get('meeting_id')}
        if chunk['stream'] == 'mic':
            if learn is not None:           # real speech over a silent call: this is your voice
                self._you_sum = learn if self._you_sum is None else self._you_sum + learn
                self._you_n += 1
            self.on_turn({**base, 't0': chunk['t0'], 't1': chunk['t1'], 'speaker': 'you',
                          'text': ''.join(p['text'] for p in pieces).strip()})
            return
        if voices is None:
            voices = self._voices_in(chunk['audio'])
        if len({v for _, _, v in voices}) < 2:
            speaker = self._label(chunk['audio'], chunk.get('speech_s'), (), chunk.get('meeting_id'),
                                  span=(chunk['t0'], chunk['t1']))
            self.on_turn({**base, 't0': chunk['t0'], 't1': chunk['t1'], 'speaker': speaker,
                          'text': ''.join(p['text'] for p in pieces).strip()})
            return
        # Several voices: one turn per run of one voice, each voice labelled
        # once from all its audio here, and never as another voice of this chunk.
        speakers, previous = {}, None
        for part in parts_by_voice(pieces, voices):
            previous = self._voice_speaker(chunk, voices, part, speakers, previous)
            self.on_turn({**base, 't0': chunk['t0'] + part['start'], 't1': chunk['t0'] + part['end'],
                          'speaker': previous, 'text': part['text']})

    # A chunk with several voices for a model without timings: each run of one
    # voice is transcribed on its own and becomes its own turn. The online
    # models bill by the second of audio, so the parts cost what the whole did.
    def _transcribe_by_voice(self, engine, chunk: dict, voices: list):
        speakers, previous = {}, None
        for run in voice_runs(voices):
            clip = chunk['audio'][int(run['start'] * RATE):int(run['end'] * RATE)]
            seconds = len(clip) / RATE
            if seconds < MIN_RUN_S:
                continue
            with for_meeting(chunk.get('meeting_id')):
                text = engine.transcribe_audio(clip, language=self.language_provider() or 'auto', use_prompt=False)
            info = getattr(engine, 'last_info', None) or {}
            if text:
                record_local('meeting', info, chunk.get('meeting_id'))
            if not text or is_prompt_echo(text, getattr(engine, 'initial_prompt', None), info):
                continue
            pieces = believable_pieces(text, info, seconds)
            if not pieces:
                logger.info(f"Dropped a {seconds:.1f} s voice of a call chunk the model wasn't sure of")
                continue
            previous = self._voice_speaker(chunk, voices, run, speakers, previous)
            self.on_turn({'stream': chunk['stream'], 'lang': info.get('language') or '',
                          'meeting_id': chunk.get('meeting_id'),
                          't0': chunk['t0'] + run['start'], 't1': chunk['t0'] + run['end'],
                          'speaker': previous, 'text': ''.join(p['text'] for p in pieces).strip()})

    # The speaker of `part`'s voice, labelled once per chunk from all that
    # voice's audio here (remembered in `speakers`), and never as another
    # voice of this chunk. Too little of a voice for a voiceprint stays with
    # the voice before it (`previous`).
    def _voice_speaker(self, chunk: dict, voices: list, part: dict, speakers: dict, previous: Optional[str]) -> str:
        voice = part['voice']
        if voice not in speakers:
            speaker = self._label(voice_audio(chunk['audio'], voices, voice), voice_seconds(voices, voice),
                                  [s for s in speakers.values() if s != SpeakerTracker.UNKNOWN],
                                  chunk.get('meeting_id'),
                                  span=(chunk['t0'] + part['start'], chunk['t0'] + part['end']))
            if speaker == SpeakerTracker.UNKNOWN and self.tracker.embed is not None and previous:
                speaker = previous
            speakers[voice] = speaker
        return speakers[voice]

    # The voices the splitter hears in a chunk; none when it isn't loaded or fails.
    def _voices_in(self, audio) -> list:
        if self.split is None:
            return []
        try:
            return self.split(audio)
        except Exception as e:
            logger.debug(f"Splitting a chunk by voice failed: {e}")
            return []

    # The speaker of a voice: the person the meeting app saw talking over
    # `span` (wall-clock t0, t1) when it says so, else the tracker's guess by voice.
    def _label(self, audio, speech_s, exclude, meeting_id: Optional[str] = None, span: Optional[tuple] = None) -> str:
        named = self._named_speaker(audio, speech_s, exclude, meeting_id, span)
        if named is not None:
            return named
        speaker, entry = self.tracker.label(audio, speech_s=speech_s, exclude=exclude)
        if entry is not None:
            self.on_speaker(entry, meeting_id)
        return speaker

    # The id of the speaker the meeting app names over `span`, created on
    # first use, with the audio taught to their voiceprint; None when the app
    # names nobody (or a voice this chunk already gave to someone else).
    def _named_speaker(self, audio, speech_s, exclude, meeting_id: Optional[str], span: Optional[tuple]) -> Optional[str]:
        if self.name_at is None or span is None:
            return None
        try:
            name = self.name_at(meeting_id, float(span[0]), float(span[1]))
        except Exception as e:
            logger.debug(f"Meeting app names unavailable: {e}")
            return None
        if not name:
            return None
        speaker, entry = self.tracker.named(name)
        if speaker in set(exclude):
            return None
        if entry is not None:
            self.on_speaker(entry, meeting_id)
        if speech_s is None or float(speech_s) >= TEACH_MIN_S:
            taught = self.tracker.teach(speaker, audio)
            if taught is not None:
                self.on_speaker(taught, meeting_id)
        return speaker

    # A voice-only chunk teaches whoever the meeting app names over it, with
    # enough speech. The app's answer already means one person and no one else
    # (name_at), so the voice splitter isn't asked: with captions as the
    # transcript this is all the audio is used for, and it should cost little.
    def _learn_voice(self, chunk: dict):
        if chunk['stream'] != 'loopback' or float(chunk.get('speech_s') or 0) < TEACH_MIN_S:
            return
        self._named_speaker(middle_of(chunk['audio'], TEACH_CLIP_S), chunk.get('speech_s'), (),
                            chunk.get('meeting_id'), (chunk['t0'], chunk['t1']))

    def _keep_audio(self, chunk: dict):
        if self.keep_audio is None:
            return
        try:
            self.keep_audio(chunk)
        except Exception as e:
            logger.warning(f"Meeting audio not kept: {e}")
