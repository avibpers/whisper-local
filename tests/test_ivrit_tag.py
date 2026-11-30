# tests/test_ivrit_tag.py
# An ivrit.ai main model alone detects Hebrew for everything, and told "Hebrew"
# it translates English speech. It is told "English" instead, with no
# detection, and the dictation is labelled by the letters it came out in.

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from koli.whisper_engine import WhisperEngine  # noqa: E402


class FakeRegistry:
    SOURCES = {'hebrew-large-v3': 'ivrit-ai/whisper-large-v3-ct2',
               'large-v3-turbo': 'mobiuslabsgmbh/faster-whisper-large-v3-turbo'}

    def get_source(self, key):
        return self.SOURCES.get(key, key)


def engine(model_key='hebrew-large-v3', language=None, allowed=('he', 'en'), second=None):
    e = WhisperEngine.__new__(WhisperEngine)
    e.model_key, e.model, e.registry = model_key, object(), FakeRegistry()
    e.language, e.allowed_languages = language, list(allowed)
    e.language_model, e.language_model_lang, e.language_model_key = second, ('he' if second else None), None
    e.initial_prompt = None
    e._detect_language = lambda audio, allowed: (_ for _ in ()).throw(AssertionError('detected'))
    return e


AUDIO = np.zeros(16000, dtype=np.float32)


class IvritTagTests(unittest.TestCase):
    # 2026-11-30: 120 of 120 English dictations were detected as Hebrew.
    def test_ivrit_alone_is_told_english_without_detecting(self):
        e = engine()
        self.assertEqual(e._route(AUDIO)[2], 'en')
        self.assertEqual(e._tagged, 'en')

    def test_a_language_you_set_still_wins(self):
        self.assertEqual(engine(language='he')._route(AUDIO)[2], 'he')
        self.assertEqual(engine()._route(AUDIO, language='he')[2], 'he')

    def test_one_language_in_the_list_wins(self):
        self.assertEqual(engine(allowed=('he',))._route(AUDIO)[2], 'he')

    def test_other_models_still_detect(self):
        e = engine(model_key='large-v3-turbo')
        e._detect_language = lambda audio, allowed: ('en', 0.9)
        e._raw_language_probability, e._raw_top_language = 0.9, 'en'
        self.assertEqual(e._route(AUDIO)[2], 'en')
        self.assertIsNone(e._tagged)

    def test_with_a_second_model_the_main_one_detects(self):
        e = engine(second=object())
        e._detect_language = lambda audio, allowed: ('en', 0.9)
        e._raw_language_probability, e._raw_top_language = 0.9, 'en'
        self.assertIsNone(engine(second=object()).__dict__.get('_tagged'))
        self.assertEqual(e._route(AUDIO)[2], 'en')
        self.assertIsNone(e._tagged)

    def test_the_label_follows_the_letters(self):
        self.assertEqual(WhisperEngine._written_language('אוקיי, אני יודע מה אני הולך לעשות', 'en'), 'he')
        self.assertEqual(WhisperEngine._written_language('Okay, I know what I am going to do', 'en'), 'en')
        self.assertEqual(WhisperEngine._written_language('אוקיי, I know what I am going to do', 'en'), 'en')
        self.assertEqual(WhisperEngine._written_language('', 'en'), 'en')

    # Told the chat's Hebrew, the redo would translate the English back.
    def test_no_short_clip_redo_after_a_tagged_decode(self):
        e = engine()
        e._route(AUDIO)
        self.assertIsNone(e._redo_language('en', 'he', None, 2.0, 'Push to Git', 'transcribe'))


if __name__ == '__main__':
    unittest.main()
