# tests/test_wake_word.py
# The wake word: matching what Whisper heard against the spellings, the check
# budget, and the listener's states, fed fake audio frames with no hardware.
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# ── Matching ─────────────────────────────────────────────────────────────────

class MatchWakeTests(unittest.TestCase):
    def setUp(self):
        from koli import wake_word
        self.ww = wake_word
        self.medium = wake_word.ratio_for('medium')

    def match(self, text, ratio=None, spellings=None):
        return self.ww.match_wake(text, spellings or self.ww.DEFAULT_SPELLINGS, ratio or self.medium)

    def test_the_rest_of_the_sentence_is_kept(self):
        self.assertEqual(self.match('Hey, Koli! Play Spotify.'), 'play spotify')

    def test_said_alone_gives_an_empty_rest(self):
        self.assertEqual(self.match('Hey Koli.'), '')

    def test_hebrew(self):
        self.assertEqual(self.match('היי, קולי. תפעיל ספוטיפיי'), 'תפעיל ספוטיפיי')
        self.assertEqual(self.match('הי קולי'), '')

    def test_joined_or_split_words(self):
        self.assertEqual(self.match('Heykoli next'), 'next')
        self.assertEqual(self.match('hey ko li louder'), 'louder')

    def test_near_misses_stay_asleep(self):
        for text in ('hey kelly whats up', 'Hey Google', 'hey cool', 'Hey Charlie'):
            self.assertIsNone(self.match(text), text)

    def test_high_lets_a_one_letter_miss_through_and_low_does_not(self):
        self.assertEqual(self.match('hey cool', self.ww.ratio_for('high')), '')
        self.assertIsNone(self.match('hey kodi', self.ww.ratio_for('low')))
        self.assertEqual(self.match('Hey Coley.'), '', 'what Whisper wrote for a synthesised "Hey Koli"')

    def test_the_wake_word_must_come_first(self):
        self.assertIsNone(self.match('okay hey koli'))
        self.assertIsNone(self.match('I told Koli to stop'))

    def test_a_personal_word_has_a_wider_margin(self):
        self.assertIsNone(self.match('Coli, next', spellings=['koli']))
        self.assertEqual(self.match('Coli, next', self.ww.ratio_for('medium', personal=True), ['koli']), 'next')

    def test_unknown_sensitivity_means_medium(self):
        self.assertEqual(self.ww.ratio_for('loud'), self.medium)


class MatchWakeCommandWordTests(unittest.TestCase):
    def test_a_near_match_on_a_commands_first_word_isnt_the_wake_word(self):
        from koli.wake_word import match_wake
        self.assertIsNone(match_wake('Desk two', ['adeus'], 0.65, command_words={'desk'}))
        self.assertEqual(match_wake('Desk two', ['adeus'], 0.65), 'two', "without your commands it can't tell")

    def test_your_word_clearly_said_is_still_your_word(self):
        from koli.wake_word import match_wake
        self.assertEqual(match_wake('Viush desk two', ['viush', 'adeus'], 0.65, command_words={'desk'}), 'desk two')
        self.assertEqual(match_wake('desk two', ['desk'], 0.65, command_words={'desk'}), 'two',
                         'a word you chose yourself still wakes')


class SpellingsFromRecordingsTests(unittest.TestCase):
    def setUp(self):
        from koli.wake_word import spellings_from_recordings
        self.spellings = spellings_from_recordings

    def test_distinct_spellings_are_kept_in_order(self):
        self.assertEqual(self.spellings(['Koli.', 'Coli', 'koli']), ['koli', 'coli'])
        self.assertEqual(self.spellings(['קולי', 'קולי.', 'כולי']), ['קולי', 'כולי'])

    def test_different_words_are_refused(self):
        self.assertIsNone(self.spellings(['Koli', 'Hello', 'Koli']))

    def test_an_empty_recording_is_refused(self):
        self.assertIsNone(self.spellings(['Koli', '', 'Koli']))


# ── Check budget ─────────────────────────────────────────────────────────────

class CheckBudgetTests(unittest.TestCase):
    def setUp(self):
        from koli.wake_word import CheckBudget
        self.clock = FakeClock()
        self.budget = CheckBudget(self.clock)

    def test_at_most_per_minute_then_free_again(self):
        allowed = sum(self.budget.take() for _ in range(30))
        self.assertEqual(allowed, self.budget.PER_MINUTE)
        self.clock.advance(61)
        self.assertTrue(self.budget.take())

    def test_misses_in_a_row_slow_it_down(self):
        for _ in range(self.budget.MISSES_BEFORE_BACKOFF):
            self.assertTrue(self.budget.take())
            self.budget.missed()
            self.clock.advance(1)
        self.assertTrue(self.budget.backing_off())
        self.assertFalse(self.budget.take(), 'the last check was a second ago')
        self.clock.advance(self.budget.BACKOFF_INTERVAL)
        self.assertTrue(self.budget.take())
        self.clock.advance(5)
        self.assertFalse(self.budget.take())
        self.clock.advance(5)
        self.assertTrue(self.budget.take())
        self.clock.advance(self.budget.BACKOFF_SECONDS)
        self.assertFalse(self.budget.backing_off())

    def test_a_wake_starts_afresh(self):
        for _ in range(self.budget.MISSES_BEFORE_BACKOFF):
            self.budget.take()
            self.budget.missed()
        self.budget.woke()
        self.assertFalse(self.budget.backing_off())
        self.assertEqual(sum(self.budget.take() for _ in range(30)), self.budget.PER_MINUTE)


# ── The listener ─────────────────────────────────────────────────────────────
# Fake audio: a "word" is frames filled with its token value, and the fake
# Whisper reads the tokens back in order. Speech probability is 0.9 for a
# word frame and 0 for silence.

import numpy as np  # noqa: E402

# 8 is music from the speakers, quiet at the microphone: Whisper writes
# nothing for it, but TEN VAD hears it as speech. 9 is loud talk (a TV).
# 11 is how Whisper wrote your word one time ("Deus" for "Viush"); 10 a scrap.
WORDS = {1: 'hey koli', 2: 'next song', 3: 'undo', 4: 'koli', 5: 'ding', 7: 'hey', 8: '', 9: 'blah blah',
         10: 'ab', 11: 'deus', 12: 'desk two'}
COMMANDS = {'next song': 'media', 'undo': 'other'}
# How loud each token is at the microphone (dBFS); you speak at -18.
LEVELS = {0: -90.0, 8: -45.0}
MY_LEVEL = -18.0


def fake_transcribe(audio):
    tokens = []
    for value in np.round(audio).astype(int):
        if value and (not tokens or tokens[-1] != value):
            tokens.append(int(value))
    return ' '.join(WORDS[t] for t in tokens if WORDS[t]) or None


def fake_level(frame):
    return LEVELS.get(int(round(float(frame[0]))), MY_LEVEL)


class FakeStateManager:
    def __init__(self):
        self.is_paused = False
        self.idle = True
        self.meetings = None
        self.mic = 'Jabra'
        self.audio_recorder = FakeRecorder()
        self.agent_prepared = 0

    # The AI gets ready (windows, small model) when the wake word is heard.
    def prepare_agent(self):
        self.agent_prepared += 1

    def is_idle(self):
        return self.idle

    def _mic_key(self):
        return self.mic


class FakeRecorder:
    def __init__(self, chunks=()):
        self.taps = []
        self.chunks = list(chunks)

    def add_tap(self, fn):
        self.taps.append(fn)
        for chunk in self.chunks:       # a recording: what the mic hears next
            fn(chunk, 0.0)

    def remove_tap(self, fn):
        if fn in self.taps:
            self.taps.remove(fn)


class FakeMeetings:
    def __init__(self, running=False):
        self.running = running

    def is_running(self):
        return self.running


class Config:
    def __init__(self, **wake):
        self.config = {'wake_word': {'enabled': True, 'sensitivity': 'medium', 'command_timeout_seconds': 5,
                                     'follow_up_seconds': 5, **wake}}


class ListenerTestCase(unittest.TestCase):
    def make(self, voiceprint=None, locked=False, outcomes=None, learned_level=None, **wake):
        from koli import wake_word
        import tempfile
        self.ww = wake_word
        self.clock = FakeClock()
        self.sm = FakeStateManager()
        self.transcribed = []
        self.runs = []
        self.wake_flags = []      # per run: did its audio start with the wake word
        self.retries = []
        self.run_times = []
        self.events = []
        self.sounds = 0
        self.locked = locked
        self.outcomes = outcomes
        self.chat_flags = []          # per run: was it said in the conversation
        self.chat_open = False        # agent/chat.py's window, as the listener sees it
        self.open_chat_on_follow_up = True
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.voices = wake_word.WakeVoices(Path(tmp.name) / 'wake_voice.json')

        def transcribe(audio):
            text = fake_transcribe(audio)
            self.transcribed.append(text)
            return text

        def run_command(audio=None, text=None, only_media=False, report_miss=True, can_retry=False, chat=False):
            said = text if text is not None else (fake_transcribe(audio) or '')
            # Like StateManager.run_wake_command: the listener's own word is dropped.
            self.wake_flags.append(self.listener._wake_in_command)
            said = self.listener.strip_wake(said)
            self.runs.append({'text': said, 'audio': audio is not None, 'only_media': only_media,
                              'report_miss': report_miss})
            self.chat_flags.append(chat)
            if chat and self.open_chat_on_follow_up:
                self.chat_open = True
            self.retries.append(can_retry)
            self.run_times.append(self.clock.now)
            if self.outcomes:
                return self.outcomes.pop(0)
            if not said:
                return wake_word.EMPTY
            kind = next((k for phrase, k in COMMANDS.items() if phrase in said), None)
            if kind is None or (only_media and kind != 'media'):
                return wake_word.MISSED
            return wake_word.RAN

        def sound():
            self.sounds += 1

        self.listener = wake_word.WakeListener(
            self.sm, Config(**wake), transcribe=transcribe, voiceprint=voiceprint, run_command=run_command,
            wake_voices=self.voices, speech_prob=lambda frame: 0.9 if np.any(frame) else 0.0,
            is_locked=lambda: self.locked, publish=lambda topic, payload: self.events.append((topic, payload)),
            play_sound=sound, clock=self.clock, frame_level=fake_level,
            learned_level=lambda mic: learned_level, chat_open=lambda: self.chat_open)
        return self.listener

    def feed(self, value, seconds):
        frames = int(round(seconds / self.ww.FRAME_S))
        for _ in range(frames):
            self.listener.feed(np.full(self.ww.FRAME, float(value), dtype=np.float32), 0.9 if value else 0.0)
            self.clock.advance(self.ww.FRAME_S)

    def say(self, *words, seconds=0.7):
        for word in words:
            self.feed(word, seconds)

    def quiet(self, seconds):
        self.feed(0, seconds)

    def phases(self):
        return [p['phase'] for t, p in self.events if t == 'wake']


class WakeListenerTests(ListenerTestCase):
    def test_wake_then_a_pause_then_the_command(self):
        listener = self.make()
        self.say(1)
        self.quiet(1.0)
        self.assertEqual(listener.state, self.ww.WAITING)
        self.assertEqual(self.sounds, 1)
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.assertTrue(self.runs[-1]['audio'])
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)
        self.assertEqual(self.phases(), ['awake', 'follow_up'])

    # The wake check reads the word in its own language (faster, no
    # detection), so the command is read again in yours: "Hey Via תפעיל
    # מוזיקה" must not come out in English letters.
    def test_one_short_breath_runs_the_command_from_the_audio(self):
        listener = self.make()
        self.say(1, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.runs, [{'text': 'next song', 'audio': True, 'only_media': False, 'report_miss': True}])
        self.assertEqual(len(self.transcribed), 1, 'one wake check')
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)

    # ── Speed (2026-10-14: the chime came 1.0-1.5 s after "Hey Via") ──

    def test_the_wake_word_is_checked_at_the_first_short_pause(self):
        listener = self.make()
        self.say(1, seconds=0.6)
        self.quiet(0.35)                  # before the end of the burst (0.6 s)
        self.assertEqual(self.sounds, 1, 'the chime comes at the first short pause')
        self.assertEqual(self.transcribed, ['hey koli'])
        self.quiet(0.6)
        self.assertEqual(listener.state, self.ww.WAITING)
        self.assertEqual(self.runs, [])
        self.assertEqual(len(self.transcribed), 1, 'the wake word alone is not read twice')

    def test_a_gap_inside_the_wake_word_still_wakes(self):
        listener = self.make()
        self.say(7, seconds=0.4)          # "hey"
        self.quiet(0.35)                  # checked here: not the word yet
        self.say(4, seconds=0.4)          # "koli", the same burst
        self.quiet(0.8)
        self.assertEqual(self.transcribed, ['hey', 'hey koli'])
        self.assertEqual(self.sounds, 1)
        self.assertEqual(listener.state, self.ww.WAITING)

    def test_long_talk_is_checked_at_most_twice_per_burst(self):
        self.make()
        for _ in range(8):
            self.say(9, seconds=0.5)
            self.quiet(0.35)              # short gaps: one long burst
        self.quiet(0.8)
        self.assertLessEqual(len(self.transcribed), 2)

    def test_one_breath_is_checked_while_you_are_still_talking(self):
        listener = self.make()
        self.say(1, seconds=0.6)
        self.say(2, seconds=0.7)          # 1.3 s into the burst, still talking
        self.assertEqual(listener.state, self.ww.AWAKE)
        self.assertEqual(self.sounds, 1)

    def test_a_command_ends_after_a_shorter_pause(self):
        listener = self.make()
        self.say(1)
        self.quiet(1.0)
        self.assertEqual(listener.state, self.ww.WAITING)
        self.say(2)
        self.quiet(0.5)                   # 0.45 s ends a command
        self.assertEqual(self.runs[-1]['text'], 'next song')

    def test_the_wake_check_reads_the_word_in_its_own_language(self):
        listener = self.make(phrases=['hey via'])
        self.assertEqual(listener.wake_language(), 'en')
        listener = self.make(phrases=['היי קולי'])
        self.assertEqual(listener.wake_language(), 'he')
        listener = self.make(phrases=['привет коли'])
        self.assertIsNone(listener.wake_language())
        listener = self.make(phrases=['hey via'], spelling='היי ויה')
        self.assertEqual(listener.wake_language(), 'he', 'how you spell it wins')

    def test_the_engine_check_gets_the_words_language(self):
        import unittest.mock as mock
        from koli import wake_word
        sm = FakeStateManager()
        sm.whisper_engine = mock.Mock()
        sm.whisper_engine.transcribe_audio.return_value = 'hey via'
        sm.wake_language = lambda: 'auto'
        listener = wake_word.WakeListener(sm, Config(phrases=['hey via']), speech_prob=lambda f: 0.0,
                                          is_locked=lambda: False, publish=lambda *a: None, play_sound=lambda: None)
        listener._engine_transcribe(np.zeros(16000, dtype=np.float32))
        self.assertEqual(sm.whisper_engine.transcribe_audio.call_args.kwargs['language'], 'en')
        listener = wake_word.WakeListener(sm, Config(phrases=['привет коли']), speech_prob=lambda f: 0.0,
                                          is_locked=lambda: False, publish=lambda *a: None, play_sound=lambda: None)
        listener._engine_transcribe(np.zeros(16000, dtype=np.float32))
        self.assertEqual(sm.whisper_engine.transcribe_audio.call_args.kwargs['language'], 'auto')

    def test_the_engine_check_keeps_whispers_numbers(self):
        import unittest.mock as mock
        from koli import wake_word
        sm = FakeStateManager()
        sm.whisper_engine = mock.Mock()
        piece = {'text': 'hey via', 'no_speech_prob': 0.1, 'avg_logprob': -0.2, 'compression_ratio': 1.0}
        sm.whisper_engine.transcribe_audio.side_effect = lambda audio, **kw: kw['pieces'].append(piece) or 'hey via'
        sm.wake_language = lambda: 'auto'
        listener = wake_word.WakeListener(sm, Config(phrases=['hey via']), speech_prob=lambda f: 0.0,
                                          is_locked=lambda: False, publish=lambda *a: None, play_sound=lambda: None)
        listener._engine_transcribe(np.zeros(16000, dtype=np.float32))
        self.assertEqual(listener._last_pieces, [piece])

    # Told to expect the word, Whisper wrote "Viush" for noise (2026-10-16);
    # its own numbers said it was guessing.
    def unsure_whisper(self, listener, no_speech, log_prob):
        def transcribe(audio):
            listener._last_pieces = [{'no_speech_prob': no_speech, 'avg_logprob': log_prob, 'compression_ratio': 1.0}]
            self.transcribed.append(fake_transcribe(audio))
            return fake_transcribe(audio)
        listener._transcribe = transcribe

    def test_the_word_whisper_wasnt_sure_of_doesnt_wake(self):
        listener = self.make()
        self.unsure_whisper(listener, no_speech=0.1, log_prob=-1.8)
        self.say(1)
        self.quiet(1.0)
        self.assertEqual((self.sounds, listener.state), (0, self.ww.SLEEPING))

    # Your real word scored as low as -1.18 (2026-10-16): only clear guessing is dropped.
    def test_a_word_whisper_was_somewhat_unsure_of_still_wakes(self):
        listener = self.make()
        self.unsure_whisper(listener, no_speech=0.0, log_prob=-1.18)
        self.say(1)
        self.quiet(1.0)
        self.assertEqual(self.sounds, 1)

    def test_a_word_whisper_rated_silence_doesnt_wake(self):
        listener = self.make()
        self.unsure_whisper(listener, no_speech=0.8, log_prob=-0.3)
        self.say(1)
        self.quiet(1.0)
        self.assertEqual(self.sounds, 0)

    def test_the_word_whisper_was_sure_of_wakes(self):
        listener = self.make()
        self.unsure_whisper(listener, no_speech=0.1, log_prob=-0.3)
        self.say(1)
        self.quiet(1.0)
        self.assertEqual((self.sounds, listener.state), (1, self.ww.WAITING))

    # 2026-10-16: "¡Dios!" woke Koli, and the command, read again in your
    # language, came out "Views increase volume in 30%": "views" is only 0.60
    # like "viush", so it went to the AI with the command.
    def test_the_wake_word_read_another_way_is_dropped_from_the_command(self):
        listener = self.make(phrases=['viush', 'bios'], only_my_voice=True)
        listener._wake_heard = 'dios'
        self.assertEqual(listener.strip_wake('Views increase volume in 30%'), 'Views increase volume in 30%',
                         'a command said after a pause keeps its words')
        listener._wake_in_command = True
        self.assertEqual(listener.strip_wake('Views increase volume in 30%'), 'increase volume in 30%')
        self.assertEqual(listener.strip_wake('increase volume'), 'increase volume', 'nothing like the word stays')

    # 2026-10-20 16:34: "Viush" … pause … "Desk 6". The command, its own
    # audio, came out "Desk 6", and "desk" is 0.67 like the spelling "adeus":
    # it was dropped as the wake word and the AI got "6". After a pause only
    # a word that clearly is the wake word is dropped.
    def test_a_command_after_a_pause_keeps_a_word_only_like_the_wake_word(self):
        listener = self.make(phrases=['viush', 'víus', 'bios', 'adeus'], sensitivity='high', only_my_voice=True)
        self.assertFalse(listener._wake_in_command)
        self.assertEqual(listener.strip_wake('Desk 6'), 'Desk 6')
        self.assertEqual(listener.strip_wake('Viush desk 6'), 'desk 6', 'the word said again is still dropped')

    def test_only_a_command_in_the_wake_breath_starts_with_the_word(self):
        self.make()
        self.say(1, 2, seconds=0.6)           # one breath
        self.quiet(6)                         # past the follow-up window
        self.say(1)                           # a new wake, then a pause
        self.quiet(1.0)
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.wake_flags, [True, False])
        self.assertFalse(self.listener._wake_in_command, 'reset after the run')

    def test_one_long_breath_runs_the_whole_burst(self):
        listener = self.make()
        self.say(1, seconds=0.8)
        self.say(2, seconds=1.6)
        self.assertEqual(listener.state, self.ww.AWAKE)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.assertTrue(self.runs[-1]['audio'])

    def test_the_wake_word_alone_goes_back_to_sleep(self):
        listener = self.make()
        self.say(1)
        self.quiet(6)
        self.assertEqual(listener.state, self.ww.SLEEPING)
        self.assertEqual(self.runs, [])
        self.assertEqual(self.phases(), ['awake', 'sleeping'])

    def test_a_long_wake_word_with_no_command_waits_for_one(self):
        listener = self.make()
        self.say(1, seconds=2.5)          # past the head: the whole burst is run, and holds no command
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], '')
        self.assertEqual(listener.state, self.ww.WAITING)

    def test_other_speech_never_wakes(self):
        listener = self.make()
        self.say(9)
        self.quiet(1)
        self.say(3)
        self.quiet(1)
        self.assertEqual(listener.state, self.ww.SLEEPING)
        self.assertEqual(self.runs, [])
        self.assertEqual(self.sounds, 0)

    def test_a_follow_up_with_hey_koli_runs_media_only_and_misses_quietly(self):
        listener = self.make()
        self.say(1, 2, seconds=0.6)
        self.quiet(1.2)                   # the command ran; the chime played
        self.say(3)                       # "undo" from the song's lyrics
        self.quiet(0.8)
        self.assertEqual(self.runs[-1], {'text': 'undo', 'audio': True, 'only_media': True, 'report_miss': False})
        self.assertEqual(listener.state, self.ww.FOLLOW_UP, 'a miss keeps the window')
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.quiet(6)
        self.assertEqual(listener.state, self.ww.SLEEPING)

    # Found in a real test: "Didn't catch that" and Koli was asleep again, so
    # you had to say the wake word once more. A miss gets one more try.
    def test_a_first_miss_says_so_and_waits_for_one_more_try(self):
        listener = self.make()
        self.say(1, 9, seconds=0.6)
        self.quiet(0.8)
        self.assertTrue(self.runs[-1]['report_miss'])
        self.assertEqual(self.retries[-1], True, 'the miss says you can say it again')
        self.assertEqual(listener.state, self.ww.WAITING)
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)

    # Only one: a TV that keeps talking must not keep Koli awake.
    def test_a_second_miss_sleeps(self):
        listener = self.make()
        self.say(1, 9, seconds=0.6)
        self.quiet(0.8)
        self.say(9)
        self.quiet(0.8)
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.retries[-1], False, 'the last try says only that it missed')
        self.assertEqual(listener.state, self.ww.SLEEPING)

    def test_the_retry_window_runs_out(self):
        listener = self.make()
        self.say(1, 9, seconds=0.6)
        self.quiet(6)
        self.assertEqual(listener.state, self.ww.SLEEPING)
        self.assertEqual(len(self.runs), 1)

    def test_a_new_wake_after_a_retry_gets_its_own_retry(self):
        listener = self.make()
        for _ in range(2):
            self.say(1, 9, seconds=0.6)
            self.quiet(0.8)
            self.say(9)
            self.quiet(0.8)
            self.assertEqual(listener.state, self.ww.SLEEPING)
        self.assertEqual(self.retries, [True, False, True, False])

    def test_a_hotkey_in_the_middle_of_a_wake_drops_it(self):
        listener = self.make()
        self.say(1)
        self.quiet(1)
        self.sm.idle = False              # a dictation started
        self.quiet(0.3)
        self.assertEqual(listener.state, self.ww.SLEEPING)
        self.assertEqual(self.phases()[-1], 'sleeping')
        self.say(2)
        self.quiet(1)
        self.assertEqual(self.runs, [])

    def test_nothing_is_checked_while_busy_paused_locked_or_in_a_meeting(self):
        for setup in (lambda: setattr(self.sm, 'idle', False), lambda: setattr(self.sm, 'is_paused', True),
                      lambda: setattr(self, 'locked', True), lambda: setattr(self.sm, 'meetings', FakeMeetings(True))):
            self.make()
            setup()
            self.say(1, 2, seconds=0.6)
            self.quiet(1)
            self.assertEqual(self.transcribed, [])
            self.assertEqual(self.runs, [])

    def test_clicks_are_not_checked(self):
        self.make()
        self.say(1, seconds=0.1)
        self.quiet(1)
        self.assertEqual(self.transcribed, [])

    def test_the_budget_caps_whisper_under_a_tv(self):
        self.make()
        for _ in range(40):
            self.say(9, seconds=0.5)
            self.quiet(0.7)
        self.assertLessEqual(len(self.transcribed), self.ww.CheckBudget.PER_MINUTE)

    def test_the_chime_does_not_become_the_command(self):
        listener = self.make()
        self.say(1, seconds=0.6)
        self.quiet(0.6)                   # wake heard at the end of this burst: the chime plays now
        self.say(5, seconds=0.3)          # the chime through the speakers
        self.quiet(0.8)
        self.assertEqual(self.runs, [])
        self.assertEqual(listener.state, self.ww.WAITING)


# Music from the speakers sounds like speech to TEN VAD. Quieter than your
# voice by more than the margin, it is silence, so bursts end when you stop;
# and whatever keeps sounding, a command never waits for the 8 s cut.
class BackgroundSoundTests(ListenerTestCase):
    def test_quiet_music_doesnt_hold_bursts_open(self):
        listener = self.make(learned_level=MY_LEVEL)
        self.say(8, seconds=3)                 # music before you speak
        self.say(1, 2, seconds=0.6)            # "hey koli next song", over the music
        spoke = self.clock.now
        self.say(8, seconds=3)                 # the music goes on
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.assertLess(self.run_times[-1] - spoke, 1.0, 'runs when you stop, not at the 8 s cut')
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)

    def test_your_recorded_words_level_gates_without_a_learned_one(self):
        self.make()
        self.voices.set('Jabra', [np.ones(3, dtype=np.float32)], level_db=MY_LEVEL)
        self.say(8, seconds=3)
        self.say(1, 2, seconds=0.6)
        spoke = self.clock.now
        self.say(8, seconds=3)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.assertLess(self.run_times[-1] - spoke, 1.0)

    # Found in the second real test: the recorded level is your loud end
    # (-13.5 dB) and "Only my voice" had a 4 dB margin, so normal speech
    # (-18 to -26 dB on the 0.3 s average) was all taken for background. The
    # wake word's gate has its own wide margin: it only has to drop music.
    def test_your_normal_speech_isnt_taken_for_background(self):
        LEVELS[6] = -26.0                      # you, saying the word normally
        WORDS[6] = 'hey koli'
        self.addCleanup(LEVELS.pop, 6)
        self.addCleanup(WORDS.pop, 6)
        self.make()
        self.sm._voice_margin_db = lambda: 4.0  # the dictation setting must not narrow it
        self.voices.set('Jabra', [np.ones(3, dtype=np.float32)], level_db=-13.5)
        self.say(6, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')
        self.say(8, seconds=2)                 # speaker music, 30 dB under you, still isn't speech
        self.assertEqual(len(self.transcribed), 1)

    # Every log line re-renders the app window; one per gated stretch under
    # music (135 in ten minutes) kept wiping what was typed in Snippets.
    def test_background_is_logged_as_one_summary_per_half_minute(self):
        listener = self.make(learned_level=MY_LEVEL)
        with self.assertLogs('koli.wake_word', level='INFO') as logs:
            for _ in range(40):                # a minute of music: a stretch, a gap
                self.say(8, seconds=0.8)
                self.quiet(0.7)
            listener.logger.info('end')
        gated = [line for line in logs.output if 'taken as background' in line]
        self.assertLessEqual(len(gated), 3)
        self.assertIn('stretch(es)', gated[0])

    # Awake, a command quieter than the gate is otherwise lost without a word:
    # the console says it was too quiet. Asleep, background stays in the log.
    def test_a_too_quiet_command_says_so_in_the_console(self):
        import unittest.mock as mock
        listener = self.make(learned_level=MY_LEVEL)
        with mock.patch('builtins.print') as out:
            self.say(8, seconds=1.0)
            self.quiet(0.5)
            self.assertEqual(out.call_count, 0, 'background while asleep')
            self.say(1)
            self.quiet(1)
            self.assertEqual(listener.state, self.ww.WAITING)
            self.say(8, seconds=1.0)
            self.quiet(0.5)
        lines = [' '.join(str(a) for a in c.args) for c in out.call_args_list]
        self.assertTrue(any('quiet' in l.lower() and '-45' in l and '-33' in l for l in lines), lines)

    # "Hey Koli" sends every burst to Whisper: only what comes close to the
    # wake word is shown, never a TV's sentences.
    def test_with_hey_koli_the_console_shows_only_close_tries(self):
        import unittest.mock as mock
        self.make()
        with mock.patch('builtins.print') as out:
            self.say(9)
            self.quiet(1)
            self.assertEqual(out.call_count, 0)
            self.say(1, 2, seconds=0.6)
            self.quiet(0.8)
        self.assertTrue(any('woke' in ' '.join(map(str, c.args)) for c in out.call_args_list))

    def test_without_a_level_the_command_is_cut_soon_after_the_wake(self):
        self.make()
        start = self.clock.now
        self.say(1, 2, seconds=0.8)            # wake and command...
        self.say(9, seconds=8)                 # ...then loud talk that never stops
        self.assertTrue(self.runs)
        self.assertEqual(self.runs[0]['text'], 'next song blah blah')
        self.assertLessEqual(self.run_times[0] - start, 2.0 + self.ww.WakeListener.COMMAND_AFTER_WAKE_S + 0.1)

    def test_waiting_for_a_command_doesnt_wait_for_the_8_s_cut(self):
        listener = self.make()
        self.say(1)
        self.quiet(1)
        self.assertEqual(listener.state, self.ww.WAITING)
        start = self.clock.now
        self.say(9, seconds=8)
        self.assertTrue(self.runs)
        self.assertLessEqual(self.run_times[0] - start, self.ww.WakeListener.COMMAND_MAX_S + 0.1)


class PersonalWakeWordTests(ListenerTestCase):
    def setUp(self):
        self.mine = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        self.theirs = np.array([0.0, 1.0, 0.0], dtype=np.float32)

    def make_personal(self, voice):
        listener = self.make(voiceprint=lambda audio: voice, phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine, self.mine * 2])
        return listener

    # With AI actions on, a command after your word is a sentence: it isn't
    # cut at 4 s, and a 1 s pause doesn't end it (2 s does).
    def make_sentences(self, quick=None):
        listener = self.make_personal(self.mine)
        self.peeks = []
        listener._ai_listens = lambda: True
        listener._quick_command = lambda audio: self.peeks.append(fake_transcribe(audio)) or (
            quick(fake_transcribe(audio)) if quick else self.ww.MISSED)
        return listener

    def test_a_long_sentence_runs_until_a_two_second_pause(self):
        listener = self.make_sentences()
        self.say(4, seconds=0.6)
        self.say(9, seconds=6)          # talking for 6 s, past the 4 s command cut
        self.quiet(1.0)                 # a pause to think
        self.say(3, seconds=1)
        self.quiet(1.0)
        self.assertEqual(self.runs, [], 'still listening after a 1 s pause')
        self.quiet(1.2)
        self.assertEqual(self.runs[-1]['text'], 'blah blah undo')
        self.assertEqual(len(self.peeks), 2, 'a quick check at each short pause, at most two')

    def test_a_fixed_command_still_runs_at_the_short_pause(self):
        listener = self.make_sentences(quick=lambda text: self.ww.RAN if text == 'koli next song' else self.ww.MISSED)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.6)
        self.assertEqual(self.peeks, ['koli next song'])
        self.assertEqual(self.runs, [], 'the full run never happens')
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)

    def test_without_the_ai_commands_stay_short(self):
        listener = self.make_personal(self.mine)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.6)
        self.assertEqual(self.runs[-1]['text'], 'next song')

    def test_your_word_in_your_voice_wakes(self):
        listener = self.make_personal(self.mine)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')

    def test_another_voice_is_dropped_before_whisper(self):
        listener = self.make_personal(self.theirs)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.transcribed, [])
        self.assertEqual(listener.state, self.ww.SLEEPING)

    def test_hey_koli_no_longer_wakes(self):
        self.make_personal(self.mine)
        self.say(1, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.runs, [])

    def test_follow_ups_must_sound_like_you_and_may_be_any_command(self):
        voice = {'now': self.mine}
        listener = self.make(voiceprint=lambda audio: voice['now'], phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine])
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        voice['now'] = self.theirs
        self.say(3)
        self.quiet(0.8)
        self.assertEqual(len(self.runs), 1, 'someone else in the room')
        voice['now'] = self.mine
        self.say(3)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1], {'text': 'undo', 'audio': True, 'only_media': False, 'report_miss': False})
        self.assertEqual(self.chat_flags[-1], True, 'what you say after "Anything else?" is the conversation')
        self.assertEqual(listener.state, self.ww.CHAT)

    # Noise after a real wake became "Via" (2026-10-16): the command after a
    # pause has to be you too, and Koli keeps waiting for one that is.
    def test_a_first_command_in_another_voice_is_skipped(self):
        voice = {'now': self.mine}
        listener = self.make(voiceprint=lambda audio: voice['now'], phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine])
        self.say(4)
        self.quiet(1.0)
        self.assertEqual(listener.state, self.ww.WAITING)
        voice['now'] = self.theirs
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs, [])
        self.assertEqual(listener.state, self.ww.WAITING)
        voice['now'] = self.mine
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')

    # Your recording holds one word, so another word in your voice scores low
    # against it (BY-V20, 2026-11-04: 25% of your own speech passed, every other
    # saved voice stayed under 0.30 against your dictations). A command is
    # also judged by the voice your dictations taught on this microphone.
    def test_a_command_in_the_voice_you_dictate_with_runs(self):
        voice = {'now': self.mine}
        listener = self.make(voiceprint=lambda audio: voice['now'], phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine])
        listener._my_voice = lambda audio, mic: 0.62
        self.say(4)
        self.quiet(1.0)
        voice['now'] = self.theirs           # far from the recorded word
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs[-1]['text'], 'next song')

    def test_a_command_unlike_both_your_word_and_your_dictations_is_skipped(self):
        voice = {'now': self.mine}
        listener = self.make(voiceprint=lambda audio: voice['now'], phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine])
        listener._my_voice = lambda audio, mic: 0.30
        self.say(4)
        self.quiet(1.0)
        voice['now'] = self.theirs
        self.say(2)
        self.quiet(0.8)
        self.assertEqual(self.runs, [])
        self.assertEqual(listener.state, self.ww.WAITING)

    # Your own talk mostly stays out of Whisper because the wake check asks for
    # the recorded word: your dictations must not open it to every sentence.
    def test_your_dictated_voice_doesnt_open_the_wake_check(self):
        listener = self.make_personal(self.theirs)
        listener._my_voice = lambda audio, mic: 0.9
        self.say(4, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.transcribed, [])
        self.assertEqual(listener.state, self.ww.SLEEPING)

    # What guards something asks about the recorded word only.
    def test_the_password_check_ignores_your_dictated_voice(self):
        listener = self.make_personal(self.theirs)
        listener._my_voice = lambda audio, mic: 0.9
        self.assertLess(listener.similarity(np.zeros(16000, dtype=np.float32), borrow=False), 0.1)

    # An answer to the AI is judged like a command; nothing to judge it by
    # leaves it unchecked, as before.
    def test_an_answer_counts_as_you_by_your_dictated_voice(self):
        listener = self.make_personal(self.theirs)
        audio = np.zeros(16000, dtype=np.float32)
        listener._my_voice = lambda audio, mic: 0.62
        self.assertIs(listener.judge_speech(audio)[0], True)
        listener._my_voice = lambda audio, mic: 0.2
        self.assertIs(listener.judge_speech(audio)[0], False)
        listener._my_voice = lambda audio, mic: None
        self.assertIs(listener.judge_speech(audio)[0], False, 'your recorded word still says it is not you')
        self.voices.clear()
        self.assertIsNone(listener.judge_speech(audio)[0], 'nothing to compare with')

    # The speaker model changed on 2026-11-01: your recording on this microphone
    # stopped counting and Koli said "no recording" in the log, nothing to you.
    def test_a_recording_from_another_speaker_model_is_told_once(self):
        listener = self.make_personal(self.mine)
        self.sm.mic = 'BY-V20'
        self.voices.set('BY-V20', [np.ones(5, dtype=np.float32)])
        audio = np.zeros(16000, dtype=np.float32)
        self.assertIsNotNone(listener.similarity(audio), 'still checked against your other microphones')
        listener.similarity(audio)
        notes = [p['message'] for t, p in self.events if t == 'notify']
        self.assertEqual(len(notes), 1, notes)
        self.assertIn('another speaker model', notes[0])
        self.assertTrue(listener.recording_is_stale('BY-V20'))
        self.assertFalse(listener.recording_is_stale('Jabra'))

    # "desk" is 0.67 like the spelling "adeus": "Desk 2" woke Koli and the AI
    # was asked about "two" (2026-11-04).
    def test_a_command_said_alone_isnt_taken_for_your_word(self):
        listener = self.make(voiceprint=lambda audio: self.mine, phrases=['adeus'], only_my_voice=True,
                             sensitivity='high')
        self.voices.set('Jabra', [self.mine])
        self.sm.voice_command_manager = mock.Mock(enabled=True)
        self.sm.voice_command_manager.first_words.return_value = {'desk'}
        self.say(12, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.sounds, 0)
        self.assertEqual(listener.state, self.ww.SLEEPING)

    def test_a_command_keeps_its_first_word_when_whisper_dropped_your_word(self):
        listener = self.make(voiceprint=lambda audio: self.mine, phrases=['viush', 'adeus'], only_my_voice=True,
                             sensitivity='high')
        self.sm.voice_command_manager = mock.Mock(enabled=True)
        self.sm.voice_command_manager.first_words.return_value = {'desk'}
        listener._wake_in_command, listener._wake_heard = True, 'viush'
        self.assertEqual(listener.strip_wake('Desk two.'), 'Desk two.')
        self.assertEqual(listener.strip_wake('Viush, desk two'), 'desk two')

    # The console says when Koli heard a try at the wake word and what Whisper
    # made of it, so you know whether it was heard at all. Other voices and
    # the TV (far from your voice) stay out of it.
    def printed(self, run):
        import unittest.mock as mock
        with mock.patch('builtins.print') as out:
            run()
        return [' '.join(str(a) for a in c.args) for c in out.call_args_list]

    def test_the_console_says_when_your_word_woke_koli(self):
        self.make_personal(self.mine)
        lines = self.printed(lambda: (self.say(4, 2, seconds=0.6), self.quiet(0.8)))
        self.assertTrue(any('koli' in l and 'woke' in l and '1.00' in l for l in lines), lines)

    def test_the_ai_gets_ready_when_the_wake_word_is_heard(self):
        self.make_personal(self.mine)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.sm.agent_prepared, 1)

    def test_the_console_shows_a_try_that_almost_sounded_like_you(self):
        almost = np.array([0.40, 0.9165, 0.0], dtype=np.float32)    # 0.40 against 0.45
        self.make_personal(almost)
        lines = self.printed(lambda: (self.say(4, seconds=0.6), self.quiet(0.8)))
        self.assertTrue(any('0.40' in l and '0.45' in l for l in lines), lines)

    def test_the_console_stays_quiet_for_other_voices(self):
        self.make_personal(self.theirs)
        self.assertEqual(self.printed(lambda: (self.say(4, seconds=0.6), self.quiet(0.8))), [])

    def test_the_console_shows_what_whisper_heard_when_it_isnt_your_word(self):
        self.make_personal(self.mine)
        lines = self.printed(lambda: (self.say(3, seconds=0.6), self.quiet(0.8)))
        self.assertTrue(any('undo' in l and 'not' in l for l in lines), lines)

    # A microphone without its own recording is checked against your other
    # microphones' recordings: changing microphone needs no new teaching.
    def test_a_microphone_without_your_word_uses_your_other_ones(self):
        self.make_personal(self.mine)
        self.sm.mic = 'Laptop mic'
        self.say(4, seconds=0.6)
        self.quiet(0.8)
        self.assertTrue(self.transcribed, 'your voice from the Jabra recording is checked, and Whisper hears it')
        self.assertEqual([p for t, p in self.events if t == 'notify'], [])

    # What guards something (the spoken password for AI actions, your answer
    # to the AI) asks without borrowing: on a microphone you never recorded,
    # the best of your other microphones is too loose a match to approve by.
    def test_the_password_check_never_borrows_another_microphone(self):
        listener = self.make_personal(self.mine)
        audio = np.zeros(16000, dtype=np.float32)
        self.assertIsNotNone(listener.similarity(audio, borrow=False), 'its own recording counts')
        self.sm.mic = 'Laptop mic'
        self.assertIsNotNone(listener.similarity(audio), 'the wake word borrows the Jabra recording')
        self.assertIsNone(listener.similarity(audio, borrow=False))

    def test_another_voice_on_a_new_microphone_still_isnt_you(self):
        self.make_personal(self.theirs)
        self.sm.mic = 'Laptop mic'
        self.say(4, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.transcribed, [])

    # Meetings › Speaker model changed after the word was recorded: the new
    # model's voiceprints have another size. Said once, never a crash per frame.
    def test_a_recording_from_another_speaker_model_asks_to_record_again(self):
        self.make_personal(np.ones(5, dtype=np.float32))
        for _ in range(3):            # feed() raised here before: shapes not aligned
            self.say(4, seconds=0.6)
            self.quiet(0.8)
        self.assertEqual(self.transcribed, [])
        notices = [p['message'] for t, p in self.events if t == 'notify']
        self.assertEqual(len(notices), 1)
        self.assertIn('another speaker model', notices[0])

    def test_no_voiceprint_yet_doesnt_wake(self):
        self.make_personal(None)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(self.runs, [])
        self.assertIn('loading', [p for t, p in self.events if t == 'notify'][0]['message'])

    # While the voice model loads it says so once, whichever microphone.
    def test_the_loading_notice_is_said_once(self):
        self.make_personal(None)
        self.say(4, seconds=0.6)
        self.quiet(0.8)
        self.sm.mic = 'Laptop mic'
        self.say(4, seconds=0.6)
        self.quiet(0.8)
        messages = [p['message'] for t, p in self.events if t == 'notify']
        self.assertEqual(len(messages), 1)
        self.assertIn('loading', messages[0])

    # The voice model starts loading as soon as a personal word is set, so
    # the first try after launch isn't lost to it.
    def test_the_voice_model_is_warmed_for_a_personal_word(self):
        asked = []

        class LoadingMeetings(FakeVoiceMeetings):
            def voiceprint_ready(self):
                asked.append(True)
                return len(asked) >= 2

        self.make_personal(self.mine)
        self.sm.meetings = LoadingMeetings(self.mine)
        self.quiet(5)
        self.assertEqual(len(asked), 2, 'asked until ready, every couple of seconds, then never again')

    def test_hey_koli_doesnt_load_the_voice_model(self):
        self.make()
        asked = []
        self.sm.meetings = FakeVoiceMeetings(self.mine)
        self.sm.meetings.voiceprint_ready = lambda: asked.append(True) or True
        self.quiet(3)
        self.assertEqual(asked, [])


class ChatTests(ListenerTestCase):
    setUp = PersonalWakeWordTests.setUp
    make_personal = PersonalWakeWordTests.make_personal

    # 2026-11-06: "music", then "open download folder" in the window after it,
    # matched no fixed command and was dropped without a word.
    def test_what_you_say_after_a_command_opens_the_conversation(self):
        listener = self.make_personal(self.mine)
        self.say(4, 2, seconds=0.6)
        self.quiet(0.8)
        self.assertEqual(listener.state, self.ww.FOLLOW_UP)
        self.assertEqual(self.chat_flags, [False], 'the quick command stays quick')
        self.say(3)
        self.quiet(1.6)
        self.assertEqual(self.chat_flags[-1], True)
        self.assertEqual(listener.state, self.ww.CHAT)
        self.assertEqual(self.phases()[-1], 'chat')

    def test_in_the_conversation_no_wake_word_is_needed_and_a_miss_keeps_it(self):
        listener = self.make_personal(self.mine)
        self.chat_open = True
        listener._enter(self.ww.CHAT)
        self.say(9)
        self.quiet(1.6)
        self.assertIn('blah', self.runs[-1]['text'], 'no wake word, anything goes')
        self.assertEqual(self.chat_flags[-1], True)
        self.assertEqual(listener.state, self.ww.CHAT, 'a miss keeps the conversation')

    def test_someone_else_in_the_room_is_not_heard(self):
        voice = {'now': self.mine}
        listener = self.make(voiceprint=lambda audio: voice['now'], phrases=['koli'], only_my_voice=True)
        self.voices.set('Jabra', [self.mine])
        self.chat_open = True
        listener._enter(self.ww.CHAT)
        voice['now'] = self.theirs
        self.say(3)
        self.quiet(1.6)
        self.assertEqual(self.runs, [])

    def test_it_ends_when_the_window_closes(self):
        listener = self.make_personal(self.mine)
        self.chat_open = True
        listener._enter(self.ww.CHAT)
        self.quiet(30)
        self.assertEqual(listener.state, self.ww.CHAT, 'the window keeps the time, not the listener')
        self.chat_open = False
        self.quiet(0.5)
        self.assertEqual(listener.state, self.ww.SLEEPING)

    # The agent waits for your answer or password (between its tries too):
    # what you say then is hers, never a new message that would stop her.
    def test_an_answer_to_her_question_is_not_a_new_message(self):
        from types import SimpleNamespace
        listener = self.make_personal(self.mine)
        self.sm.agent = SimpleNamespace(waiting_for_you=True)
        self.chat_open = True
        listener._enter(self.ww.CHAT)
        self.say(3)
        self.quiet(1.6)
        self.assertEqual(self.runs, [])
        self.sm.agent.waiting_for_you = False
        self.quiet(0.5)
        self.assertEqual(listener.state, self.ww.CHAT, 'back in the conversation after the answer')
        self.say(3)
        self.quiet(1.6)
        self.assertEqual(len(self.runs), 1, 'heard again once she has your answer')

    def test_a_conversation_opened_by_the_hotkey_is_heard(self):
        listener = self.make_personal(self.mine)
        self.chat_open = True
        self.quiet(0.5)
        self.assertEqual(listener.state, self.ww.CHAT)

    def test_a_conversation_ends_at_a_shorter_pause_than_a_first_command(self):
        listener = self.make_personal(self.mine)
        listener._ai_listens = lambda: True
        self.chat_open = True
        listener._enter(self.ww.CHAT)
        self.say(3)
        self.quiet(1.0)
        self.assertEqual(self.runs, [], 'a 1 s pause to think')
        self.quiet(0.7)
        self.assertEqual(self.runs[-1]['text'], 'undo')

    def test_with_hey_koli_there_is_no_conversation(self):
        listener = self.make()
        self.say(1)
        self.say(2)
        self.quiet(0.8)
        self.say(3)
        self.quiet(0.8)
        self.assertEqual(self.chat_flags, [False, False], 'anyone can say Hey Koli: follow-ups stay media only')
        self.chat_open = True
        self.quiet(0.5)
        self.assertNotEqual(listener.state, self.ww.CHAT)


class WakeListenerWiringTests(ListenerTestCase):
    def test_the_tap_follows_the_current_recorder(self):
        listener = self.make()
        self.assertTrue(listener.start())
        self.addCleanup(listener.stop)
        first = self.sm.audio_recorder
        self.assertEqual(first.taps, [listener._on_tap])
        swapped = FakeRecorder()
        swapped.taps = list(first.taps)   # a new microphone copies the taps
        self.sm.audio_recorder = swapped
        listener.stop()
        self.assertEqual(swapped.taps, [])
        self.assertEqual(first.taps, [])

    def test_settings_turn_it_on_and_off(self):
        listener = self.make()
        listener.cm.config['wake_word']['enabled'] = False
        listener.apply_settings()
        self.assertFalse(listener.is_running())
        listener.cm.config['wake_word']['enabled'] = True
        listener.apply_settings()
        self.addCleanup(listener.stop)
        self.assertTrue(listener.is_running())
        listener.cm.config['wake_word']['enabled'] = False
        listener.apply_settings()
        self.assertFalse(listener.is_running())
        self.assertEqual(self.sm.audio_recorder.taps, [])

    def test_falling_too_far_behind_starts_clean(self):
        listener = self.make()
        self.say(1)
        self.quiet(1)
        listener._on_tap(np.zeros(int(listener.QUEUE_SECONDS * self.ww.RATE) + 1, dtype=np.float32))
        self.assertIsNone(listener._take_pending())
        self.assertEqual(listener.state, self.ww.SLEEPING)

    def test_capturing_your_word_returns_one_burst_and_removes_its_tap(self):
        listener = self.make()
        silence = np.zeros(self.ww.FRAME * 20, dtype=np.float32)
        word = np.full(self.ww.FRAME * 40, 4.0, dtype=np.float32)
        self.sm.audio_recorder = FakeRecorder([silence, word, silence, silence, silence])
        audio = listener.capture_word(timeout=1.0)
        self.assertIsNotNone(audio)
        self.assertEqual(fake_transcribe(audio), 'koli')
        self.assertEqual(self.sm.audio_recorder.taps, [])
        self.assertFalse(listener._enrolling)

    def test_capturing_nothing_gives_none(self):
        listener = self.make()
        self.sm.audio_recorder = FakeRecorder([np.zeros(self.ww.FRAME * 10, dtype=np.float32)])
        self.assertIsNone(listener.capture_word(timeout=0.3))


# ── Running the command (StateManager) ───────────────────────────────────────

class WakeCommandStateManagerTests(unittest.TestCase):
    def _sm(self, heard='hey koli next song', commands=None):
        import threading
        import unittest.mock as mock
        from koli.state_manager import StateManager
        from koli.voice_commands import VoiceCommandManager
        sm = StateManager.__new__(StateManager)
        sm.logger = __import__('logging').getLogger('test')
        sm._state_lock = threading.Lock()
        sm._idle_actions = []
        sm._command_mode = False
        sm._rephrase_mode = False
        sm._auto_started = False
        sm.is_paused = False
        sm.is_processing = False
        sm.is_model_loading = False
        sm.level_overlay = mock.Mock()
        sm.audio_recorder = mock.Mock()
        sm.audio_recorder.get_recording_status.return_value = False
        sm.config_manager = mock.Mock()
        sm.config_manager.get_logging_config.return_value = {}
        sm.config_manager.get_whisper_config.return_value = {'language': 'auto'}
        sm.whisper_engine = mock.Mock()
        sm.whisper_engine.transcribe_audio.return_value = heard
        manager = VoiceCommandManager.__new__(VoiceCommandManager)
        manager.logger = sm.logger
        manager.enabled = True
        manager.commands = commands or [{'trigger': 'next song', 'hotkey': 'media_next'},
                                        {'trigger': 'undo', 'hotkey': 'ctrl+z'}]
        manager.execute_command = mock.Mock()
        sm.voice_command_manager = manager
        listener = mock.Mock()
        listener.spellings.return_value = ['hey koli']
        listener.match_ratio.return_value = 0.9
        listener.personal.return_value = False
        # The real stripping, over the mock's spellings.
        from koli.wake_word import WakeListener
        listener._wake_in_command, listener._wake_heard = False, ''
        listener.WAKE_IN_COMMAND_RATIO = WakeListener.WAKE_IN_COMMAND_RATIO
        listener.STRIP_AFTER_PAUSE_RATIO = WakeListener.STRIP_AFTER_PAUSE_RATIO
        listener.WAKE_FRAGMENT_LETTERS = WakeListener.WAKE_FRAGMENT_LETTERS
        listener._command_words.return_value = set()
        listener.strip_wake.side_effect = lambda text: WakeListener.strip_wake(listener, text)
        sm._wake_listener = listener
        return sm

    def run_(self, sm, **kwargs):
        import unittest.mock as mock
        with mock.patch('builtins.print'), mock.patch('koli.state_manager.publish'):
            return sm.run_wake_command(**kwargs)

    # "¡Dios!" woke Koli; the command read "Views next song" in one breath.
    def test_the_wake_word_read_another_way_is_dropped_too(self):
        from koli.wake_word import RAN
        sm = self._sm(heard='Views next song')
        sm._wake_listener.spellings.return_value = ['viush', 'bios']
        sm._wake_listener.match_ratio.return_value = 0.65
        sm._wake_listener._wake_in_command, sm._wake_listener._wake_heard = True, 'dios'
        self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32)), RAN)
        self.assertEqual(sm.voice_command_manager.execute_command.call_args[0][0]['hotkey'], 'media_next')

    # "Viaš, Desk tu": the loose match took "viaš desk" as "adeus" and the AI
    # got "tu" (2026-10-20). A split wake word ("via uš") is still dropped.
    def test_the_loose_match_keeps_the_commands_first_word(self):
        from koli.wake_word import RAN
        commands = [{'trigger': 'Desk{n}', 'hotkey': 'ctrl+alt+{n}'}]
        for heard in ('Viaš, Desk tu', 'Via uš desk two'):
            sm = self._sm(heard=heard, commands=commands)
            sm._wake_listener.spellings.return_value = ['viush', 'víus', 'bios', 'adeus']
            sm._wake_listener.match_ratio.return_value = 0.65
            sm._wake_listener._wake_in_command, sm._wake_listener._wake_heard = True, 'viush'
            self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32)), RAN, heard)
            self.assertEqual(sm.voice_command_manager.execute_command.call_args[0][0]['hotkey'], 'ctrl+alt+2')
            self.assertIn(sm._wake_listener.strip_wake(heard).lower(), ('viaš, desk tu', 'desk two'), heard)

    def test_the_wake_word_is_dropped_and_the_command_runs(self):
        from koli.wake_word import RAN
        sm = self._sm()
        self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32)), RAN)
        sm.voice_command_manager.execute_command.assert_called_once()
        self.assertEqual(sm.voice_command_manager.execute_command.call_args[0][0]['hotkey'], 'media_next')
        kwargs = sm.whisper_engine.transcribe_audio.call_args.kwargs
        self.assertEqual((kwargs['language'], kwargs['use_prompt'], kwargs['task']), ('auto', False, 'transcribe'))
        self.assertEqual(kwargs['beam_size'], 1, 'commands are short: the fast setting')
        sm.level_overlay.flash_success.assert_called_once()
        self.assertFalse(sm.is_processing)

    def test_text_from_the_head_skips_whisper(self):
        from koli.wake_word import RAN
        sm = self._sm()
        self.assertEqual(self.run_(sm, text='next song'), RAN)
        sm.whisper_engine.transcribe_audio.assert_not_called()

    def test_only_the_wake_word_is_empty(self):
        from koli.wake_word import EMPTY
        sm = self._sm(heard='Hey Koli.')
        self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32)), EMPTY)
        sm.voice_command_manager.execute_command.assert_not_called()
        sm.level_overlay.flash_failure.assert_not_called()

    def test_a_first_miss_says_so(self):
        from koli.wake_word import MISSED
        sm = self._sm(heard='hey koli make coffee')
        self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32)), MISSED)
        sm.level_overlay.flash_failure.assert_called_once_with("Didn't catch that")

    def test_a_miss_with_a_retry_open_asks_you_to_say_it_again(self):
        from koli.wake_word import MISSED
        sm = self._sm(heard='hey koli make coffee')
        self.assertEqual(self.run_(sm, audio=np.zeros(16000, dtype=np.float32), can_retry=True), MISSED)
        sm.level_overlay.flash_failure.assert_called_once_with("Didn't catch that - say it again")

    def test_a_media_only_follow_up_skips_other_commands_quietly(self):
        from koli.wake_word import MISSED
        sm = self._sm(heard='undo')
        result = self.run_(sm, audio=np.zeros(16000, dtype=np.float32), only_media=True, report_miss=False)
        self.assertEqual(result, MISSED)
        sm.voice_command_manager.execute_command.assert_not_called()
        sm.level_overlay.flash_failure.assert_not_called()
        self.assertTrue(sm.whisper_engine.transcribe_audio.call_args.kwargs['quiet'])

    # Anyone can say "Hey Koli" (a TV, a video): a command that runs a program
    # must ask first. Your own word passed the voice check, so it doesn't.
    def test_hey_koli_commands_confirm_their_runs_and_your_word_doesnt(self):
        sm = self._sm()
        self.run_(sm, text='next song')
        self.assertTrue(sm.voice_command_manager.execute_command.call_args.kwargs.get('confirm_runs'))
        sm = self._sm()
        sm._wake_listener.personal.return_value = True
        self.run_(sm, text='next song')
        self.assertFalse(sm.voice_command_manager.execute_command.call_args.kwargs.get('confirm_runs', False))

    def test_refuses_while_a_dictation_runs(self):
        from koli.wake_word import BUSY
        sm = self._sm()
        sm.audio_recorder.get_recording_status.return_value = True
        self.assertEqual(self.run_(sm, text='next song'), BUSY)
        sm.voice_command_manager.execute_command.assert_not_called()
        self.assertFalse(sm.is_processing)

    def test_the_settings_switch_starts_and_stops_the_listener(self):
        import unittest.mock as mock
        from koli.settings.appliers import Appliers
        appliers = Appliers(mock.Mock())
        listener = appliers.ctx.state_manager._wake_listener
        appliers.wake_word('wake_word.enabled', True, False)
        listener.apply_settings.assert_called_once()
        appliers.wake_word('wake_word.sensitivity', 'high', 'medium')
        listener.apply_settings.assert_called_once()


# ── Recording your word (services/commands) ──────────────────────────────────

class CommandLanguageTests(unittest.TestCase):
    def _sm(self, chosen):
        from koli.state_manager import StateManager
        sm = StateManager.__new__(StateManager)
        sm.config_manager = mock.Mock()
        sm.config_manager.get_whisper_config.return_value = {'language': 'auto'}
        sm.config_manager.get_path.side_effect = lambda path, default=None: (
            chosen if path == 'voice_commands.language' else default)
        return sm

    def test_a_chosen_language_is_what_commands_are_heard_in(self):
        sm = self._sm('en')
        self.assertEqual(sm.command_language(), 'en')
        self.assertEqual(sm.wake_language(), 'en', 'no detection: the engine is told the language')

    def test_auto_detects_as_before(self):
        sm = self._sm('auto')
        self.assertEqual(sm.command_language(), '')
        self.assertEqual(sm.wake_language(), 'auto')

    # The real path of the 2026-11-04 miss: the engine's detector never runs.
    def test_a_told_language_skips_the_detector(self):
        from koli.whisper_engine import WhisperEngine
        engine = WhisperEngine.__new__(WhisperEngine)
        engine.language = None
        engine.allowed_languages = ['he', 'en']
        engine.language_model = None
        engine.language_model_lang = None
        engine.model, engine.model_key, engine.initial_prompt = object(), 'turbo', ''
        engine._detect_language = mock.Mock(side_effect=AssertionError('detected anyway'))
        routed = engine._route(np.zeros(16000, dtype=np.float32), language='en')
        self.assertEqual(routed[2], 'en')
        engine._detect_language.assert_not_called()


class FakeSettings:
    def __init__(self, cm):
        self.cm = cm
        self.sets = []

    def set(self, path, value, source='ui', record_undo=True):
        self.sets.append((path, value, source))
        self.cm.config['wake_word'][path.split('.', 1)[1]] = value
        return {'ok': True}


class FakeVoiceMeetings(FakeMeetings):
    def __init__(self, voice):
        super().__init__()
        self.voice = voice

    def voiceprint_of(self, audio):
        return self.voice

    def voiceprint_ready(self):
        return True


class WakeSetupTests(ListenerTestCase):
    def setUp(self):
        try:
            from koli.services import commands
            self.commands = commands
        except ImportError as e:
            self.skipTest(f'services.commands needs deps the lean env lacks: {e}')
        self.mine = np.array([1.0, 0.0], dtype=np.float32)

    def setup(self, words, voice=None):
        listener = self.make(voiceprint=lambda audio: self.sm.meetings.voice)
        self.sm.meetings = FakeVoiceMeetings(self.mine if voice is None else voice)
        self.sm._wake_listener = listener
        said = [np.full(16000, float(w), dtype=np.float32) for w in words]
        listener.capture_word = lambda timeout=6.0, max_seconds=3.0: said.pop(0) if said else None
        self.settings = FakeSettings(listener.cm)
        return listener

    def test_three_recordings_make_your_word(self):
        listener = self.setup([4, 4, 4])
        self.assertTrue(self.commands.wake_prepare(self.sm)['ready'])
        for i in range(3):
            self.assertEqual(self.commands.wake_record(self.sm)['count'], i + 1)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual((status['personal'], status['word'], status['recorded_here']), (True, 'koli', True))
        self.assertIn(('wake_word.only_my_voice', True, 'app'), self.settings.sets)
        self.assertIsNotNone(listener.wake_voices.get('Jabra'))
        self.assertIsNotNone(listener.wake_voices.level('Jabra'), 'how loud you said it gates quieter sound')
        self.assertEqual(listener.recordings, [])

    def test_different_words_are_refused_and_start_over(self):
        listener = self.setup([4, 9, 4])
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        with self.assertRaisesRegex(ValueError, 'different words'):
            self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(listener.recordings, [])
        self.assertFalse(listener.personal())

    def test_silence_or_no_voiceprint_must_be_said_again(self):
        self.setup([])
        self.commands.wake_prepare(self.sm)
        with self.assertRaisesRegex(ValueError, "Didn't hear"):
            self.commands.wake_record(self.sm)
        self.setup([4], voice=None)
        self.sm.meetings.voice = None
        with self.assertRaisesRegex(ValueError, 'too quiet'):
            self.commands.wake_record(self.sm)

    def test_the_same_word_on_another_mic_adds_to_it(self):
        listener = self.setup([4, 4, 4, 4, 4, 4])
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.commands.wake_save(self.sm, self.settings)
        self.sm.mic = 'Laptop mic'
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(sorted(listener.wake_voices.mics()), ['Jabra', 'Laptop mic'])

    def test_test_shows_the_word_and_the_voice_score(self):
        listener = self.setup([4, 4, 4, 4])
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.commands.wake_save(self.sm, self.settings)
        result = self.commands.wake_test(self.sm)
        self.assertEqual((result['woke'], result['heard'], result['similarity']), (True, 'koli', 1.0))
        self.assertEqual(result['needs'], listener.voice_match())

    # Found in the third real test: "Hey Avia" came out "hey yeah" three
    # times. Typed, the spelling is told to Whisper while recording and in
    # every check after, and saved first among the spellings.
    def test_a_typed_spelling_guides_whisper_and_comes_first(self):
        listener = self.setup([1, 1, 1, 1])
        hints = []
        real_transcribe = listener._transcribe
        listener._transcribe = lambda audio: hints.append(listener.spelling_hint()) or real_transcribe(audio)
        self.commands.wake_prepare(self.sm, '  Hey Avia ')
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.assertEqual(hints, ['Hey Avia'] * 3)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(listener.spellings()[0], 'hey avia')
        self.assertIn('hey koli', listener.spellings(), 'what Whisper wrote is kept too')
        self.assertEqual(status['word'], 'Hey Avia')
        self.assertEqual(listener.spelling_hint(), 'Hey Avia', 'later checks expect it too')
        self.commands.wake_reset(self.sm, self.settings)
        self.assertEqual(listener.spelling_hint(), 'Hey Koli')

    # ── Adding recordings to your saved word ──

    def saved_word(self, more_words, voice=None):
        listener = self.setup([4, 4, 4] + more_words)
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.commands.wake_save(self.sm, self.settings)
        if voice is not None:
            self.sm.meetings.voice = voice
        return listener

    def test_added_recordings_join_your_voice_and_keep_a_new_spelling(self):
        listener = self.saved_word([11, 4])
        prepared = self.commands.wake_prepare(self.sm, more=True)
        self.assertEqual((prepared['needed'], prepared['most']), (1, self.commands.WAKE_MAX_ADDED))
        first = self.commands.wake_record(self.sm)
        self.assertEqual((first['heard'], first['new_spelling'], first['similarity']), ('deus', True, 1.0))
        self.assertFalse(self.commands.wake_record(self.sm)['new_spelling'])
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(status['added_spellings'], ['deus'])
        self.assertEqual(listener.spellings(), ['koli', 'deus'])
        self.assertEqual((status['samples'], status['added_recordings']), (5, 2))
        self.assertFalse(listener.recording_more)

    def test_a_new_spelling_in_another_voice_isnt_kept(self):
        listener = self.saved_word([11], voice=np.array([0.0, 1.0], dtype=np.float32))
        self.commands.wake_prepare(self.sm, more=True)
        self.commands.wake_record(self.sm)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(status['added_spellings'], [])
        self.assertEqual(status['skipped_spellings'][0]['spelling'], 'deus')
        self.assertIn('other recordings', status['skipped_spellings'][0]['why'])
        self.assertEqual(listener.spellings(), ['koli'])

    def test_a_scrap_isnt_kept_as_a_spelling(self):
        listener = self.saved_word([10])
        self.commands.wake_prepare(self.sm, more=True)
        self.commands.wake_record(self.sm)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(status['skipped_spellings'][0]['spelling'], 'ab')
        self.assertEqual(listener.spellings(), ['koli'])

    # Adding on a new microphone starts its own recording there (weighed
    # against your other microphone); the first microphone keeps its own.
    def test_adding_on_a_new_microphone_starts_its_own(self):
        self.setup([])
        with self.assertRaisesRegex(ValueError, 'first'):
            self.commands.wake_prepare(self.sm, more=True)
        listener = self.saved_word([4])
        self.sm.mic = 'Laptop mic'
        self.commands.wake_prepare(self.sm, more=True)
        self.commands.wake_record(self.sm)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual((status['recorded_here'], status['samples']), (True, 1))
        self.assertEqual(listener.wake_voices.count('Jabra'), 3)
        self.assertEqual(sorted(status['recorded_on']), ['Jabra', 'Laptop mic'])

    # The speaker model changed after the word was recorded: added
    # recordings can't be averaged with the old ones, so they start over.
    def test_adding_after_a_speaker_model_change_starts_over(self):
        listener = self.saved_word([4], voice=np.array([1.0, 0.0, 0.0], dtype=np.float32))
        self.commands.wake_prepare(self.sm, more=True)
        self.commands.wake_record(self.sm)
        status = self.commands.wake_save(self.sm, self.settings)
        self.assertEqual(status['samples'], 1)
        self.assertEqual(listener.wake_voices.get('Jabra').shape, (3,))

    def test_reset_goes_back_to_hey_koli(self):
        listener = self.setup([4, 4, 4])
        self.commands.wake_prepare(self.sm)
        for _ in range(3):
            self.commands.wake_record(self.sm)
        self.commands.wake_save(self.sm, self.settings)
        status = self.commands.wake_reset(self.sm, self.settings)
        self.assertEqual((status['personal'], status['word']), (False, 'Hey Koli'))
        self.assertIsNone(listener.wake_voices.get('Jabra'))


# ── Running programs from a wake word, and the locked check ──────────────────

class CommandFirstWordsTests(unittest.TestCase):
    def test_first_words_cover_every_phrase_and_numbers(self):
        from koli.voice_commands import VoiceCommandManager
        manager = VoiceCommandManager.__new__(VoiceCommandManager)
        manager._reload_if_changed = lambda: None
        manager.commands = [{'trigger': 'Desk{n}', 'other_triggers': ['\u05d3\u05e1\u05e7 {n}'], 'hotkey': 'x'},
                            {'trigger': 'next song', 'hotkey': 'y'}, {'match_regex': 'x+', 'hotkey': 'z'}]
        self.assertEqual(manager.first_words(), {'desk', '\u05d3\u05e1\u05e7', 'next'})


class WakeSafetyTests(unittest.TestCase):
    def _manager(self):
        import logging
        import unittest.mock as mock
        from koli.voice_commands import VoiceCommandManager
        manager = VoiceCommandManager.__new__(VoiceCommandManager)
        manager.logger = logging.getLogger('test')
        manager._confirm_risky_command = mock.Mock(return_value=False)
        return manager

    def test_a_wake_run_command_asks_and_doesnt_run_when_declined(self):
        import unittest.mock as mock
        manager = self._manager()
        with mock.patch('koli.voice_commands.subprocess.Popen') as popen, mock.patch('builtins.print'):
            manager.execute_command({'trigger': 'open notes', 'run': 'notepad.exe', 'confirm': False}, confirm_runs=True)
        manager._confirm_risky_command.assert_called_once()
        self.assertTrue(manager._confirm_risky_command.call_args.kwargs['fail_closed'])
        popen.assert_not_called()

    def test_then_steps_ask_too(self):
        import unittest.mock as mock
        manager = self._manager()
        manager._send_hotkey = mock.Mock()
        with mock.patch('koli.voice_commands.subprocess.Popen') as popen, mock.patch('builtins.print'):
            manager.execute_command({'trigger': 'go', 'hotkey': 'ctrl+s', 'then': [{'run': 'calc.exe'}]}, confirm_runs=True)
        popen.assert_not_called()

    def test_a_hotkey_command_runs_unasked(self):
        import unittest.mock as mock
        manager = self._manager()
        with mock.patch('koli.voice_commands.subprocess.Popen') as popen, mock.patch('builtins.print'):
            manager.execute_command({'trigger': 'open notes', 'run': 'notepad.exe'})
        manager._confirm_risky_command.assert_not_called()
        popen.assert_called_once()

    def test_without_a_dialog_a_command_that_must_ask_doesnt_run(self):
        import logging
        import unittest.mock as mock
        from koli.voice_commands import VoiceCommandManager
        manager = VoiceCommandManager.__new__(VoiceCommandManager)
        manager.logger = logging.getLogger('test')
        with mock.patch('koli.voice_commands.os.name', 'posix'):
            self.assertFalse(manager._confirm_risky_command('x', 'y', fail_closed=True))
            self.assertTrue(manager._confirm_risky_command('x', 'y'))

    def test_the_mac_lock_check_fails_closed(self):
        if sys.platform == 'darwin':
            self.skipTest('Quartz is here; this checks the fallback')
        import importlib.util
        # Just the file: the macOS package itself doesn't import elsewhere.
        spec = importlib.util.spec_from_file_location(
            'mac_session', ROOT / 'src' / 'koli' / 'platform' / 'macos' / 'session.py')
        session = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(session)
        self.assertTrue(session.is_locked(), "no Quartz: can't tell, so locked")

    def test_the_windows_lock_check_fails_closed(self):
        import unittest.mock as mock
        if sys.platform != 'win32':
            self.skipTest('Windows only')
        from koli.platform.windows import session
        self.assertIsInstance(session.is_locked(), bool)   # this desktop may be locked or not right now
        with mock.patch.object(session, '_user32', None):
            self.assertTrue(session.is_locked())
        broken = mock.Mock()
        broken.OpenInputDesktop.side_effect = OSError('access denied')
        with mock.patch.object(session, '_user32', broken):
            self.assertTrue(session.is_locked())

    def test_the_listener_treats_a_failing_lock_check_as_locked(self):
        from koli.wake_word import WakeListener

        def broken():
            raise RuntimeError('no session')
        listener = WakeListener(FakeStateManager(), Config(), is_locked=broken, transcribe=lambda a: None,
                                speech_prob=lambda f: 0.0, publish=lambda *a: None, play_sound=lambda: None)
        self.assertFalse(listener.may_listen())


class WakeVoicesTests(unittest.TestCase):
    def test_kept_per_microphone_as_a_unit_average_and_cleared(self):
        import tempfile
        from koli.wake_word import WakeVoices
        with tempfile.TemporaryDirectory() as tmp:
            voices = WakeVoices(Path(tmp) / 'wake_voice.json')
            voices.set('Jabra', [np.array([2.0, 0.0]), np.array([0.0, 2.0])])
            got = voices.get('Jabra')
            self.assertAlmostEqual(float(np.linalg.norm(got)), 1.0, places=5)
            self.assertAlmostEqual(float(got[0]), float(got[1]), places=5)
            self.assertIsNone(voices.get('Laptop mic'))
            voices.clear()
            self.assertIsNone(voices.get('Jabra'))

    # Three more recordings move the average as much as the first three set it.
    def test_added_recordings_are_weighed_by_count(self):
        import tempfile
        from koli.wake_word import WakeVoices
        with tempfile.TemporaryDirectory() as tmp:
            voices = WakeVoices(Path(tmp) / 'wake_voice.json')
            self.assertFalse(voices.add('Jabra', [np.array([1.0, 0.0])]), 'nothing saved to add to')
            voices.set('Jabra', [np.array([1.0, 0.0])] * 3, level_db=-20.0)
            self.assertTrue(voices.add('Jabra', [np.array([0.0, 1.0])] * 3, level_db=-30.0))
            got = voices.get('Jabra')
            self.assertAlmostEqual(float(got[0]), float(got[1]), places=5)
            self.assertEqual(voices.count('Jabra'), 6)
            self.assertAlmostEqual(voices.level('Jabra'), -20.0, msg='quieter recordings never lower the gate')
            voices.add('Jabra', [np.array([1.0, 0.0])], level_db=-15.0)
            self.assertAlmostEqual(voices.level('Jabra'), -15.0)

    def test_each_recording_is_scored_without_itself(self):
        from koli.wake_word import leave_one_out_scores
        mine, theirs = np.array([1.0, 0.0]), np.array([0.0, 1.0])
        scores = leave_one_out_scores([mine, theirs], saved=mine, count=3)
        self.assertAlmostEqual(scores[0], 3 / np.sqrt(10), places=5, msg='against 3 saved and the other one')
        self.assertAlmostEqual(scores[1], 0.0, places=5)


if __name__ == '__main__':
    unittest.main()
