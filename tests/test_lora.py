# tests/test_lora.py
# Unit tests for Phase 5 self-learning (LoRA voice model):
# dataset filtering (hotkey speaker == 'you' only, duration bounds, cloud &
# night-pass trusted labels, train/holdout split), WER evaluation, and
# LoraManager activate/revert/delete lifecycle.

import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from koli.learning import lora_data  # noqa: E402
from koli.learning.clips import ClipStore  # noqa: E402
from koli.learning.lora import LoraManager  # noqa: E402


def _clip(cid, speaker='you', split='train', lang='en', seconds=3.0,
          live='hello world', final='', outcome='typed', model='large-v3-turbo',
          trust='none', night=None):
    rec = {
        'id': cid, 'ts': '2026-12-10T10:00:00', 'speaker': speaker, 'split': split,
        'language': lang, 'seconds': seconds, 'outcome': outcome,
        'live': {'text': live, 'info': {'model': model, 'language': lang}},
        'final_text': final or live, 'trust': trust,
    }
    if night is not None:
        rec['night'] = night
    return rec


class LoraDataTests(unittest.TestCase):
    def test_only_trusted_hotkey_clips_within_duration_are_usable(self):
        # Auto-dictation (speaker=unverified) is excluded from LoRA pool
        self.assertEqual(lora_data.trusted_label(_clip('a', speaker='unverified', trust='cloud', model='openai/gpt-transcribe', audio=True) if False else {**_clip('a', speaker='unverified', trust='cloud', model='openai/gpt-transcribe'), 'audio': 'x.flac'}), ('', ''))
        # Too short (<0.5s) or too long (>29s) excluded
        self.assertEqual(lora_data.trusted_label({**_clip('b', seconds=0.3, trust='cloud', model='openai/gpt-transcribe'), 'audio': 'x.flac'}), ('', ''))
        self.assertEqual(lora_data.trusted_label({**_clip('c', seconds=31.0, trust='cloud', model='openai/gpt-transcribe'), 'audio': 'x.flac'}), ('', ''))
        # Cloud AI hotkey clip is trusted directly
        self.assertEqual(
            lora_data.trusted_label({**_clip('d', model='openai/gpt-transcribe', trust='cloud', final='deploy Koli'), 'audio': 'x.flac'}),
            ('deploy Koli', 'en'),
        )
        # Local clip with Night Pass agreement is trusted
        self.assertEqual(
            lora_data.trusted_label({**_clip('e', trust='agreement', night={'verdict': 'differs', 'language': 'he', 'text': 'שלום עולם'}), 'audio': 'x.flac'}),
            ('שלום עולם', 'he'),
        )
        # Local clip with disagree is excluded
        self.assertEqual(
            lora_data.trusted_label({**_clip('f', trust='none', night={'verdict': 'disagree', 'language': 'en', 'text': ''}), 'audio': 'x.flac'}),
            ('', ''),
        )

    def test_export_dataset_separates_train_and_holdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ClipStore(Path(tmp))
            audio = np.zeros(16000 * 2, dtype=np.float32)
            store.add(_clip('t1', split='train', lang='en', model='openai/gpt-transcribe', trust='cloud', final='one two'), audio)
            store.add(_clip('t2', split='train', lang='he', trust='agreement', night={'verdict': 'same', 'language': 'he', 'text': 'שלום'}), audio)
            store.add(_clip('h1', split='holdout', lang='en', model='openai/gpt-transcribe', trust='cloud', final='three four'), audio)
            store.add(_clip('skip', speaker='unverified', split='train', model='openai/gpt-transcribe', trust='cloud'), audio)

            stats = lora_data.dataset_stats(store)
            self.assertEqual(stats['train'], 2)
            self.assertEqual(stats['holdout'], 1)
            self.assertFalse(stats['ready'])

            out = lora_data.export_dataset(store, Path(tmp) / 'ds')
            self.assertEqual(out['train_count'], 2)
            self.assertEqual(out['holdout_count'], 1)
            self.assertTrue(Path(out['train_path']).exists())
            self.assertTrue(Path(out['holdout_path']).exists())

    def test_compute_wer_overall_and_per_language(self):
        res = lora_data.compute_wer([
            ('deploy to kubernetes now', 'deploy to cooper now', 'en'),   # 1 sub / 4 words
            ('שלום עולם', 'שלום עולם', 'he'),                            # 0 / 2 words
        ])
        self.assertEqual(res['errors'], 1)
        self.assertEqual(res['words'], 6)
        self.assertAlmostEqual(res['wer'], round(1 / 6, 4))
        self.assertEqual(res['by_language']['en'], 0.25)
        self.assertEqual(res['by_language']['he'], 0.0)


class LoraManagerTests(unittest.TestCase):
    def test_activate_revert_and_delete_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ClipStore(Path(tmp))
            cm = SimpleNamespace(config={'whisper': {'model': 'large-v3-turbo', 'languages': ['en', 'he']}})
            recorder = SimpleNamespace(store=store, cm=cm, enabled=lambda: True)
            switched = []
            mgr = LoraManager(recorder, on_switch_model=switched.append,
                              clock=lambda: datetime.datetime(2026, 12, 16, 18, 0, 0))

            # Seed a fake converted CT2 model run
            model_dir = Path(tmp) / 'models' / 'voice-test'
            model_dir.mkdir(parents=True)
            (model_dir / 'model.bin').write_bytes(b'fake')
            state = mgr._load()
            state['runs'].append({'id': 'voice-test', 'model_dir': str(model_dir), 'status': 'passed'})
            mgr._save(state)

            mgr.activate('voice-test')
            self.assertEqual(switched[-1], str(model_dir))
            self.assertEqual(mgr.status()['active_run'], 'voice-test')
            self.assertEqual(mgr.status()['previous_model'], 'large-v3-turbo')

            # Cannot delete active model
            with self.assertRaises(ValueError):
                mgr.delete_run('voice-test')

            # Revert restores previous model, then delete succeeds
            prev = mgr.revert()
            self.assertEqual(prev, 'large-v3-turbo')
            self.assertEqual(switched[-1], 'large-v3-turbo')
            self.assertTrue(mgr.delete_run('voice-test'))
            self.assertFalse(model_dir.exists())


if __name__ == '__main__':
    unittest.main()
