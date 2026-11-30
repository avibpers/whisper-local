# tests/test_spelled_english.py
# ivrit.ai alone writes short English in Hebrew letters a third of the time
# ("פוש טו גיט"). The Polish model reads such a dictation back as English;
# real Hebrew, full of English loanwords, must stay as it is.

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from koli import smart_correction as sc  # noqa: E402

MODEL = 'ollama/gemma4:e4b'


class FakeResult:
    def __init__(self, text='', error=''):
        self.text, self.error = text, error


class FakeLlm:
    def __init__(self, answer=None, error=''):
        self.answer, self.error, self.calls = answer, error, []

    def __call__(self, feature, messages, **kw):
        self.calls.append((feature, messages, kw))
        return FakeResult(json.dumps(self.answer) if self.answer is not None else '', self.error)


def ready_warmer():
    warmer = sc.Warmer(lambda spec, options: None)
    warmer._ready[MODEL] = True
    return warmer


class MaybeSpelledEnglishTests(unittest.TestCase):
    def test_short_spelled_english_is_asked(self):
        self.assertTrue(sc.maybe_spelled_english('פוש טו גיט', 1.5))
        self.assertTrue(sc.maybe_spelled_english('אוקיי, פיקס איט.', 1.2))
        self.assertTrue(sc.maybe_spelled_english('קונטיניו', 0.8))

    def test_a_hebrew_only_word_means_hebrew(self):
        self.assertFalse(sc.maybe_spelled_english('תבדוק את הדיפלוי', 1.5))
        self.assertFalse(sc.maybe_spelled_english('כן, תעשה קומיט', 1.5))
        self.assertFalse(sc.maybe_spelled_english('מה ביקשת ממנו?', 1.5))

    # 2026-11-30: "Check JumboMedia" came out as צ'ק ג'מבו מדיה, and מדיה is also Hebrew.
    def test_shared_words_next_to_english_are_asked(self):
        self.assertTrue(sc.maybe_spelled_english("צ'ק ג'מבו מדיה", 2.8))
        self.assertTrue(sc.maybe_spelled_english('סושיאל מדיה', 1.5))

    def test_only_shared_words_is_hebrew(self):
        self.assertFalse(sc.maybe_spelled_english('סטטוס פרויקט', 1.5))
        self.assertFalse(sc.maybe_spelled_english('דאטה מדיה', 1.5))
        self.assertFalse(sc.maybe_spelled_english('מדיה', 0.8))

    def test_long_or_latin_dictations_are_not_asked(self):
        self.assertFalse(sc.maybe_spelled_english('פוש טו גיט', 6.0))
        self.assertFalse(sc.maybe_spelled_english('Push to Git', 1.5))
        self.assertFalse(sc.maybe_spelled_english(' '.join(['פוש'] * 12), 3.0))


class SpelledEnglishTests(unittest.TestCase):
    def test_english_comes_back(self):
        llm = FakeLlm({'spoken': 'english', 'english': 'Push to Git'})
        self.assertEqual(sc.spelled_english('פוש טו גיט', MODEL, llm, ready_warmer()), 'Push to Git')
        self.assertIs(llm.calls[0][2]['fallbacks'], False)
        self.assertEqual(llm.calls[0][2]['options'], sc.OLLAMA_OPTIONS)

    def test_hebrew_stays(self):
        self.assertEqual(sc.spelled_english('דיסקורד', MODEL, FakeLlm({'spoken': 'hebrew'}), ready_warmer()), '')

    def test_an_answer_with_hebrew_letters_is_thrown_away(self):
        llm = FakeLlm({'spoken': 'english', 'english': 'Push לגיט'})
        self.assertEqual(sc.spelled_english('פוש לגיט', MODEL, llm, ready_warmer()), '')

    def test_an_answer_far_longer_is_thrown_away(self):
        llm = FakeLlm({'spoken': 'english', 'english': 'Push all of the changes to the Git server right now please'})
        self.assertEqual(sc.spelled_english('פוש טו גיט', MODEL, llm, ready_warmer()), '')

    def test_a_model_still_loading_costs_nothing(self):
        llm = FakeLlm({'spoken': 'english', 'english': 'Push to Git'})
        self.assertEqual(sc.spelled_english('פוש טו גיט', MODEL, llm, sc.Warmer(lambda s, o: None)), '')
        self.assertEqual(llm.calls, [])

    def test_no_answer_in_time_keeps_the_text(self):
        llm = FakeLlm(error='timed out')
        self.assertEqual(sc.spelled_english('פוש טו גיט', MODEL, llm, ready_warmer()), '')


# The step in the dictation pipeline (state_manager._spelled_english).
class PipelineStepTests(unittest.TestCase):
    def setUp(self):
        import logging
        from unittest import mock
        from koli import llm
        from koli.state_manager import StateManager
        self.sm = StateManager.__new__(StateManager)
        self.sm.logger = logging.getLogger('test')
        self.sm._warmer = ready_warmer()
        self.sm.whisper_engine = type('E', (), {'last_info': {'language': 'he'}})()
        self.answer = {'spoken': 'english', 'english': 'Push to Git'}
        fake = lambda feature, messages, **kw: FakeResult(json.dumps(self.answer))
        for name, value in (('model_for', lambda feature: MODEL), ('complete', fake), ('timeout_for', lambda f: 2.0),
                            ('can_warm', lambda spec: True)):
            patcher = mock.patch.object(llm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_tagged_short_dictation_is_written_back(self):
        text, info = self.sm._spelled_english('פוש טו גיט', {'tagged': 'en', 'audio_seconds': 1.4, 'language': 'he'})
        self.assertEqual(text, 'Push to Git')
        self.assertEqual(info['language'], 'en')
        self.assertEqual(self.sm.whisper_engine.last_info['language'], 'en')

    def test_without_the_tag_nothing_is_asked(self):
        text, info = self.sm._spelled_english('פוש טו גיט', {'audio_seconds': 1.4, 'language': 'he'})
        self.assertEqual(text, 'פוש טו גיט')

    def test_hebrew_stays(self):
        self.answer = {'spoken': 'hebrew'}
        text, info = self.sm._spelled_english('דיסקורד', {'tagged': 'en', 'audio_seconds': 1.0, 'language': 'he'})
        self.assertEqual((text, info['language']), ('דיסקורד', 'he'))


if __name__ == '__main__':
    unittest.main()
