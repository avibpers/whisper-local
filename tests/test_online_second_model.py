# tests/test_online_second_model.py
# Unit tests for using an online provider model ("openai/...", "gemini/...")
# as the second language-specific model (whisper.language_model.model):
# accepted by language_model_choice, skipped during GPU model loading, routed
# on detected language, recorded in usage, and falls back to local on failure.

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from src.koli.main import language_model_choice
from src.koli.model_registry import ModelRegistry
from src.koli.whisper_engine import WhisperEngine


def _make_engine(second=('he', 'openai/gpt-4o-transcribe')):
    engine = WhisperEngine.__new__(WhisperEngine)
    engine.model_key = 'large-v3-turbo'
    engine.allowed_languages = ['he', 'en']
    engine.language_model = None
    engine.language_model_online = None
    engine.language_model_lang, engine.language_model_key = second
    engine.device = 'cuda'
    engine.device_index = 0
    engine.compute_type = 'float16'
    engine.language = None
    engine.beam_size = 5
    engine.initial_prompt = None
    engine.hotwords = 'Koli'
    engine.task = 'transcribe'
    engine.vad_filter = False
    engine.vad_manager = None
    engine.log_transcriptions = False
    engine.logger = MagicMock()
    engine.last_info = None
    engine._stop = None
    engine._model_generation = 0
    engine._reload_lock = MagicMock()
    engine.model = MagicMock()
    engine.model.model = SimpleNamespace(is_multilingual=True)
    return engine


class TestOnlineSecondModel(unittest.TestCase):
    def test_language_model_choice_accepts_online_provider_spec(self):
        reg = ModelRegistry()
        cfg = {'model': 'large-v3-turbo',
               'language_model': {'language': 'he', 'model': 'openai/gpt-4o-transcribe'}}
        self.assertEqual(language_model_choice(cfg, reg), ('he', 'openai/gpt-4o-transcribe'))

    def test_load_language_model_does_not_load_gpu_weights_for_online_spec(self):
        engine = _make_engine(('he', 'gemini/gemini-2.5-flash'))
        with patch('src.koli.whisper_engine.ENGINE_THREAD') as mock_thread:
            engine._load_language_model()
        mock_thread.run.assert_not_called()
        self.assertIsNone(engine.language_model)
        self.assertEqual(engine.language_model_online, 'gemini/gemini-2.5-flash')

    def test_route_sends_matching_language_to_online_second_model(self):
        engine = _make_engine(('he', 'openai/gpt-4o-transcribe'))
        engine._load_language_model()
        engine._detect_on_speech = MagicMock(return_value=('he', 0.92, [('he', 0.92), ('en', 0.05)]))

        model, key, lang, prompt, prob = engine._route(np.zeros(16000, dtype=np.float32))
        self.assertEqual(model, 'openai/gpt-4o-transcribe')
        self.assertEqual(key, 'openai/gpt-4o-transcribe')
        self.assertEqual(lang, 'he')
        self.assertIsNone(prompt)

    def test_transcribe_audio_calls_online_transport_and_falls_back_on_error(self):
        engine = _make_engine(('he', 'openai/gpt-4o-transcribe'))
        engine._load_language_model()
        engine._detect_on_speech = MagicMock(return_value=('he', 0.95, [('he', 0.95), ('en', 0.02)]))
        engine._run_decode = lambda fn, sec: fn()

        fake_provider = MagicMock()
        fake_provider.key.return_value = 'sk-test'
        fake_info = {'language': 'he', 'tokens_in': 10, 'tokens_out': 5, 'audio_tokens': 20,
                     'billed_seconds': 1.0, 'segments': [{'text': 'שלום', 'start': 0.0, 'end': 1.0}]}
        fake_transport = MagicMock(return_value=('שלום', fake_info))

        with patch('src.koli.online_stt.engine.TRANSPORTS', {'openai': fake_transport}), \
             patch('src.koli.llm.providers.PROVIDERS', {'openai': fake_provider}), \
             patch('src.koli.usage.budget.over', return_value=False), \
             patch('src.koli.usage.ledger.record', return_value={'cost': 0.0005}):
            text = engine.transcribe_audio(np.zeros(16000, dtype=np.float32))

        self.assertEqual(text, 'שלום')
        self.assertEqual(engine.last_info['backend'], 'online')
        self.assertEqual(engine.last_info['model'], 'openai/gpt-4o-transcribe')
        self.assertEqual(engine.last_info['language'], 'he')

        # Now simulate a provider outage: should fall back cleanly to local self.model.
        seg = SimpleNamespace(text='שלום מקומי', start=0.0, end=1.0, no_speech_prob=0.01,
                              avg_logprob=-0.2, compression_ratio=1.0)
        engine.model.transcribe.return_value = ([seg], SimpleNamespace(language='he', language_probability=0.95))
        with patch('src.koli.online_stt.engine.TRANSPORTS', {'openai': MagicMock(side_effect=RuntimeError('down'))}), \
             patch('src.koli.llm.providers.PROVIDERS', {'openai': fake_provider}), \
             patch('src.koli.usage.budget.over', return_value=False):
            fallback_text = engine.transcribe_audio(np.zeros(16000, dtype=np.float32))

        self.assertEqual(fallback_text, 'שלום מקומי')
        self.assertEqual(engine.last_info['backend'], 'faster_whisper')


    def test_an_answer_outside_your_languages_goes_to_the_local_model(self):
        engine = _make_engine(('he', 'openai/gpt-4o-transcribe'))
        engine._load_language_model()
        engine._detect_on_speech = MagicMock(return_value=('he', 0.95, [('he', 0.95), ('en', 0.02)]))
        engine._run_decode = lambda fn, sec: fn()
        fake_provider = MagicMock()
        fake_provider.key.return_value = 'sk-test'
        hindi = {'language': 'he', 'tokens_in': 1, 'tokens_out': 1, 'audio_tokens': 1,
                 'billed_seconds': 1.0, 'segments': []}
        seg = SimpleNamespace(text='הורה', start=0.0, end=1.0, no_speech_prob=0.01,
                              avg_logprob=-0.2, compression_ratio=1.0)
        engine.model.transcribe.return_value = ([seg], SimpleNamespace(language='he', language_probability=0.95))
        with patch('src.koli.online_stt.engine.TRANSPORTS', {'openai': MagicMock(return_value=('हो रहा है।', hindi))}), \
             patch('src.koli.llm.providers.PROVIDERS', {'openai': fake_provider}), \
             patch('src.koli.usage.budget.over', return_value=False), \
             patch('src.koli.usage.ledger.record', return_value={'cost': 0.0005}):
            text = engine.transcribe_audio(np.zeros(16000, dtype=np.float32))
        self.assertEqual(text, 'הורה')
        self.assertEqual(engine.last_info['backend'], 'faster_whisper')

if __name__ == '__main__':
    unittest.main()
