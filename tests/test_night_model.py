# tests/test_night_model.py
# The night models leave the graphics card for real: each one is told to free
# its memory (not just dropped for Python to collect), and a switch of the
# dictation model clears every night model in the process.

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from koli.learning import night  # noqa: E402
from koli.learning.night import NightModel, unload_all  # noqa: E402


# Stands in for faster_whisper.WhisperModel: `.model` is the CTranslate2 model.
class FakeWhisperModel:
    def __init__(self):
        self.model = self
        self.freed = False

    def unload_model(self):
        self.freed = True


def loaded_night(*keys):
    model = NightModel(lambda: None)
    fakes = {key: FakeWhisperModel() for key in keys}
    model._models.update(fakes)
    return model, fakes


class NightModelUnloadTests(unittest.TestCase):
    # 2026-11-30: a night model kept 3 GB on a 12 GB card after its run ended.
    def test_unload_frees_each_model_on_the_card(self):
        model, fakes = loaded_night('large', 'hebrew-large-v3')
        still_referenced = list(fakes.values())     # as an error's traceback would
        model.unload()
        self.assertTrue(all(fake.freed for fake in still_referenced))
        self.assertEqual(model._models, {})

    def test_unload_cancels_the_idle_timer(self):
        model, _ = loaded_night('large')
        model._schedule_unload()
        timer = model._timer
        model.unload()
        self.assertIsNone(model._timer)
        self.assertFalse(timer.is_alive() and not timer.finished.is_set())

    def test_a_model_switch_clears_every_night_model(self):
        first, first_fakes = loaded_night('large')
        second, second_fakes = loaded_night('hebrew-large-v3')
        unload_all()
        self.assertTrue(first_fakes['large'].freed)
        self.assertTrue(second_fakes['hebrew-large-v3'].freed)

    def test_one_failing_unload_does_not_stop_the_others(self):
        class Broken:
            def unload(self):
                raise RuntimeError('boom')
        broken = Broken()
        night._ALL.add(broken)
        model, fakes = loaded_night('large')
        unload_all()
        self.assertTrue(fakes['large'].freed)
        night._ALL.discard(broken)


if __name__ == '__main__':
    unittest.main()
