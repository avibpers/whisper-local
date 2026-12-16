# tests/test_auto_learn.py
# Unit tests for Phase 3 self-learning: Cloud AI clip skipping in Night Pass,
# candidate mining from night agreements & Smart Correction diffs, vocabulary
# protection, 30% holdout gating, 7-day trial promotion, automatic rollback,
# and distilled-clip retention priority.

import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from koli.learned_vocabulary import LearnedVocabulary  # noqa: E402
from koli.learning.auto_learn import (  # noqa: E402
    AutoLearner,
    gate_on_holdout,
    mic_health,
    mine_candidates,
)
from koli.learning.clips import ClipStore, is_cloud_clip  # noqa: E402
from koli.learning.night_pass import NightPass  # noqa: E402
from koli.learning.recorder import ClipRecorder  # noqa: E402
from koli.learning.retention import eviction_rank  # noqa: E402


def _make_clip(cid, ts='2026-12-01T10:00:00', split='train', lang='en',
               live='', final='', outcome='typed', model='large-v3-turbo',
               trust='none', night=None, ai=None, signals=None, mic='Mic A'):
    rec = {
        'id': cid, 'ts': ts, 'split': split, 'language': lang,
        'outcome': outcome, 'mic': mic,
        'live': {'text': live, 'info': {'model': model, 'language': lang}},
        'final_text': final or live,
        'signals': signals or {}, 'trust': trust, 'distilled_at': None,
        'audio': f'clips/2026-12/{cid}.flac', 'seconds': 2.0, 'bytes': 1000,
    }
    if night is not None:
        rec['night'] = night
    if ai is not None:
        rec['ai'] = ai
    return rec


class CloudSkipTests(unittest.TestCase):
    def test_cloud_clip_detection(self):
        self.assertTrue(is_cloud_clip(_make_clip('c1', model='openai/gpt-transcribe')))
        self.assertTrue(is_cloud_clip(_make_clip('c2', model='gemini/gemini-3.5-transcribe')))
        self.assertFalse(is_cloud_clip(_make_clip('c3', model='large-v3-turbo')))

    def test_recorder_marks_typed_cloud_clip_as_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ClipStore(Path(tmp))
            cm = SimpleNamespace(config={'learning': {'enabled': True}})
            rec = ClipRecorder(cm, store=store, get_window=lambda: {'exe': 'app.exe'}, run=lambda fn: fn())
            audio = np.zeros(16000, dtype=np.float32)
            rec.begin(audio, kind='hotkey', mode='dictate', mic='Mic A')
            rec.on_event('pipeline', {'stage': 'transcribed', 'raw': 'hello world',
                                      'info': {'model': 'openai/gpt-transcribe', 'language': 'en'}})
            rec.on_event('pipeline', {'stage': 'delivered', 'outcome': 'pasted', 'text': 'hello world'})
            saved = store.records()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]['trust'], 'cloud')

    def test_night_pass_skips_typed_cloud_clips_but_checks_dropped_cloud_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ClipStore(Path(tmp))
            audio = np.zeros(16000, dtype=np.float32)
            cm = SimpleNamespace(config={'learning': {'enabled': True, 'night_pass': True}})
            recorder = SimpleNamespace(store=store, cm=cm, enabled=lambda: True)

            store.add(_make_clip('cloud-ok', model='openai/gpt-transcribe', outcome='typed', trust='cloud'), audio)
            store.add(_make_clip('cloud-drop', model='openai/gpt-transcribe', outcome='dropped: silence'), audio)
            store.add(_make_clip('local-ok', model='large-v3-turbo', outcome='typed'), audio)

            fake_night = SimpleNamespace(is_missing=lambda k: False)
            np_pass = NightPass(recorder, fake_night)
            pending_ids = [r['id'] for r in np_pass.pending()]
            self.assertNotIn('cloud-ok', pending_ids)
            self.assertIn('cloud-drop', pending_ids)
            self.assertIn('local-ok', pending_ids)
            self.assertEqual(np_pass.status()['counts']['cloud_trusted'], 1)


class MineAndGateTests(unittest.TestCase):
    def test_mines_recurring_night_diff_and_protects_known_vocab(self):
        recs = []
        # 3 independent train clips where Whisper wrote "cooper net" for "Kubernetes"
        for i in range(3):
            recs.append(_make_clip(
                f't{i}', split='train', lang='en',
                live='deploy to cooper net now',
                trust='agreement',
                night={'verdict': 'differs', 'language': 'en', 'text': 'deploy to Kubernetes now'},
            ))
        # 4 clips where vocabulary-free teacher misheard user's known word "Perspective" as "prospective"
        for i in range(4):
            recs.append(_make_clip(
                f'p{i}', split='train', lang='en',
                live='open Perspective dashboard',
                trust='agreement',
                night={'verdict': 'differs', 'language': 'en', 'text': 'open prospective dashboard'},
            ))
        # 1 holdout clip where "cooper net" -> "Kubernetes" fixes it, and 1 unrelated clip
        recs.append(_make_clip(
            'h1', split='holdout', lang='en',
            live='restart cooper net pod',
            trust='agreement',
            night={'verdict': 'differs', 'language': 'en', 'text': 'restart Kubernetes pod'},
        ))
        recs.append(_make_clip(
            'h2', split='holdout', lang='en',
            live='hello friend',
            trust='agreement',
            night={'verdict': 'same', 'language': 'en', 'text': 'hello friend'},
        ))

        cands, mined = mine_candidates(recs, hotwords=['Perspective'])
        terms = {(c['kind'], c['term'].lower()) for c in cands}
        self.assertIn(('favored', 'kubernetes'), terms)
        self.assertIn(('correction', 'kubernetes'), terms)
        self.assertNotIn(('favored', 'prospective'), terms)
        self.assertEqual(len(mined), 7)

        passed, _ = gate_on_holdout(cands, recs)
        passed_terms = {(c['kind'], c['term'].lower()) for c in passed}
        self.assertIn(('correction', 'kubernetes'), passed_terms)
        self.assertIn(('favored', 'kubernetes'), passed_terms)

    def test_holdout_rejects_regressing_correction(self):
        # Train clips suggest "built" -> "build" (skipped as inflection anyway,
        # so use a non-inflection pair "fraud" -> "prod" where holdout has real "fraud").
        recs = [
            _make_clip(f't{i}', split='train', lang='en', live='push to fraud server',
                       trust='agreement', night={'verdict': 'differs', 'language': 'en', 'text': 'push to prod server'})
            for i in range(3)
        ] + [
            _make_clip('h1', split='holdout', lang='en', live='push to fraud server',
                       trust='agreement', night={'verdict': 'differs', 'language': 'en', 'text': 'push to prod server'}),
            _make_clip('h2', split='holdout', lang='en', live='detect credit fraud quickly',
                       trust='agreement', night={'verdict': 'same', 'language': 'en', 'text': 'detect credit fraud quickly'}),
        ]
        cands, _ = mine_candidates(recs)
        corr_cands = [c for c in cands if c['kind'] == 'correction']
        passed, failed = gate_on_holdout(corr_cands, recs)
        self.assertEqual(passed, [])
        self.assertTrue(any(f['gate_reason'] == 'regressed holdout' for f in failed))

    def test_mines_cloud_ai_smart_correction_compounds(self):
        recs = [
            _make_clip(f't{i}', split='train', lang='he', model='openai/gpt-transcribe', trust='cloud',
                       live="שלח דרך ג'מבו מייל בבקשה", final="שלח דרך ג'מבומייל בבקשה",
                       ai={'kind': 'correct', 'changes': [{'from': "ג'מבו מייל", 'to': "ג'מבומייל"}]})
            for i in range(3)
        ] + [
            _make_clip('h1', split='holdout', lang='he', model='openai/gpt-transcribe', trust='cloud',
                       live="בדוק את ג'מבו מייל עכשיו", final="בדוק את ג'מבומייל עכשיו")
        ]
        cands, _ = mine_candidates(recs)
        passed, _ = gate_on_holdout(cands, recs)
        passed_corr = [c for c in passed if c['kind'] == 'correction' and c['term'] == "ג'מבומייל"]
        self.assertEqual(len(passed_corr), 1)
        self.assertEqual(passed_corr[0]['holdout_fixed'], 1)


class TrialLifecycleTests(unittest.TestCase):
    def _seed_store(self, tmp):
        store = ClipStore(Path(tmp))
        audio = np.zeros(8000, dtype=np.float32)
        for i in range(3):
            store.add(_make_clip(
                f'train-{i}', ts=f'2026-12-01T10:0{i}:00', split='train', lang='en',
                live='deploy to cooper net', trust='agreement',
                night={'verdict': 'differs', 'language': 'en', 'text': 'deploy to Kubernetes'},
            ), audio)
        store.add(_make_clip(
            'holdout-1', ts='2026-12-01T10:10:00', split='holdout', lang='en',
            live='restart cooper net', trust='agreement',
            night={'verdict': 'differs', 'language': 'en', 'text': 'restart Kubernetes'},
        ), audio)
        return store

    def test_trial_applies_distills_and_promotes_after_7_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._seed_store(tmp)
            vocab = LearnedVocabulary(Path(tmp) / 'learned.json')
            cm = SimpleNamespace(config={'learning': {'enabled': True}, 'whisper': {}, 'postprocess': {}})
            recorder = SimpleNamespace(store=store, cm=cm, enabled=lambda: True)
            now = [datetime.datetime(2026, 12, 2, 12, 0, 0)]
            reloaded = []
            learner = AutoLearner(recorder, lambda: vocab, on_vocab_changed=lambda: reloaded.append(1),
                                  clock=lambda: now[0])

            res = learner.run_once()
            self.assertGreaterEqual(res['applied'], 1)
            self.assertEqual(len(reloaded), 1)
            self.assertTrue(any(i['term'] == 'Kubernetes' for i in vocab.items()))
            # Train clips were marked distilled_at -> eviction rank 0
            distilled = [r for r in store.records() if r.get('distilled_at')]
            self.assertEqual(len(distilled), 3)
            self.assertEqual(eviction_rank(distilled[0]), 0)

            # Simulate 25 clean dictations during the 7-day trial -> should promote
            audio = np.zeros(8000, dtype=np.float32)
            for i in range(25):
                ts = (now[0] + datetime.timedelta(hours=i + 1)).isoformat(timespec='seconds')
                store.add(_make_clip(f'ok-{i}', ts=ts, live='good text'), audio)
            now[0] = now[0] + datetime.timedelta(days=8)
            learner.check_trials()
            st = learner.status()
            self.assertIsNone(st['active_trial'])
            self.assertEqual(st['recent_trials'][0]['status'], 'promoted')
            self.assertTrue(any(i['term'] == 'Kubernetes' for i in vocab.items()))

    def test_trial_auto_rolls_back_when_fix_rate_rises(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._seed_store(tmp)
            vocab = LearnedVocabulary(Path(tmp) / 'learned.json')
            cm = SimpleNamespace(config={'learning': {'enabled': True}, 'whisper': {}, 'postprocess': {}})
            recorder = SimpleNamespace(store=store, cm=cm, enabled=lambda: True)
            now = [datetime.datetime(2026, 12, 2, 12, 0, 0)]
            learner = AutoLearner(recorder, lambda: vocab, clock=lambda: now[0])

            res = learner.run_once()
            self.assertGreaterEqual(res['applied'], 1)

            # Simulate 25 dictations where 10 are repeats (40% fix rate vs 0% baseline)
            audio = np.zeros(8000, dtype=np.float32)
            for i in range(25):
                ts = (now[0] + datetime.timedelta(minutes=i + 1)).isoformat(timespec='seconds')
                sig = {'repeats': f'prev-{i}'} if i < 10 else {}
                store.add(_make_clip(f'bad-{i}', ts=ts, live='bad text', signals=sig), audio)
            now[0] = now[0] + datetime.timedelta(hours=2)
            learner.check_trials()
            st = learner.status()
            self.assertIsNone(st['active_trial'])
            self.assertEqual(st['recent_trials'][0]['status'], 'rolled_back')
            self.assertEqual(vocab.items(), [])
            self.assertGreaterEqual(st['rejected_count'], 1)
            # Re-running must NOT re-add the rejected items
            res2 = learner.run_once()
            self.assertEqual(res2['applied'], 0)

    def test_mic_health_flags_high_false_drop_mic(self):
        now = datetime.datetime(2026, 12, 16, 12, 0, 0)
        recs = [_make_clip(f'm{i}', ts='2026-12-15T10:00:00', mic='Flaky Mic',
                           signals={'after_drop': 'x'} if i < 3 else {}) for i in range(25)]
        health = mic_health(recs, now)
        self.assertEqual(len(health), 1)
        self.assertTrue(health[0]['warn'])


if __name__ == '__main__':
    unittest.main()
