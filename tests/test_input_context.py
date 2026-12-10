# tests/test_input_context.py
# Tests smart leading-space detection before pasting and passing input-box
# context (read via UI Automation) to transcription prompts and Smart Correction.

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from koli import clipboard_manager, smart_correction  # noqa: E402
from koli.clipboard_manager import ClipboardManager, needs_leading_space  # noqa: E402


def _make_clipboard_manager(auto_paste=True, smart_space=True, trailing_space=False):
    with patch.object(ClipboardManager, '_test_clipboard_access'), \
         patch.object(ClipboardManager, '_print_status'):
        return ClipboardManager(
            auto_paste=auto_paste,
            delivery_method='paste',
            paste_hotkey='ctrl+v',
            paste_pre_paste_delay=0,
            paste_preserve_clipboard=False,
            paste_clipboard_restore_delay=0,
            type_also_copy_to_clipboard=False,
            type_auto_enter_delay=0,
            type_auto_enter_delay_per_100_chars=0,
            macos_key_simulation_delay=0,
            trailing_space=trailing_space,
            smart_space=smart_space,
        )


class SmartLeadingSpaceTests(unittest.TestCase):
    def test_needs_leading_space_cases(self):
        cases = [
            ('', 'hello', False),
            ('hello ', 'world', False),
            ('hello\n', 'world', False),
            ('hello\t', 'world', False),
            ('hello', ' world', False),
            ('hello', 'world', True),
            ('hello.', 'World', True),
            ('hello,', 'world', True),
            ('שלום', 'עולם', True),
            ('say "', 'hi', False),
            ('(', 'note', False),
            ('[', 'item', False),
            ('foo/', 'bar', False),
            ('hello', ', wait', False),
            ('hello', '. Next', False),
            ('hello', '!', False),
            ('hello', ')', False),
            ('hello', '', False),
        ]
        for before, next_text, expected in cases:
            with self.subTest(before=before, next_text=next_text):
                self.assertIs(needs_leading_space(before, next_text), expected)

    def test_deliver_prepends_space_when_continuing_text(self):
        cm = _make_clipboard_manager(auto_paste=True, smart_space=True)
        delivered = []
        cm.execute_delivery = lambda text: delivered.append(text) or True
        with patch.object(clipboard_manager, '_read_before_cursor', return_value='I started typing'):
            self.assertTrue(cm.deliver_transcription('and then paused'))
        self.assertEqual(delivered, [' and then paused'])

    def test_deliver_skips_leading_space_when_already_spaced_or_disabled(self):
        cm = _make_clipboard_manager(auto_paste=True, smart_space=True)
        delivered = []
        cm.execute_delivery = lambda text: delivered.append(text) or True
        with patch.object(clipboard_manager, '_read_before_cursor', return_value='already spaced '):
            self.assertTrue(cm.deliver_transcription('next word'))
        self.assertEqual(delivered, ['next word'])

        cm.smart_space = False
        with patch.object(clipboard_manager, '_read_before_cursor', return_value='no space'):
            self.assertTrue(cm.deliver_transcription('glued'))
        self.assertEqual(delivered[-1], 'glued')

    def test_deliver_never_prepends_space_in_copy_only_mode(self):
        cm = _make_clipboard_manager(auto_paste=False, smart_space=True)
        copied = []
        cm.copy_with_notification = lambda text: copied.append(text) or True
        with patch.object(clipboard_manager, '_read_before_cursor', return_value='existing'):
            self.assertTrue(cm.deliver_transcription('hello'))
        self.assertEqual(copied, ['hello'])


class InputContextTests(unittest.TestCase):
    def test_smart_correction_messages_includes_input_context_for_online_and_local(self):
        online_msgs = smart_correction.messages(
            'and then we deploy',
            language='English',
            app='chrome.exe',
            title='Private Chat',
            before=['previous journal entry'],
            private=False,
            input_context='We finished the build',
        )
        sys_prompt = online_msgs[0]['content']
        self.assertIn('We finished the build', sys_prompt)
        # Window title and journal history remain local-only.
        self.assertNotIn('Private Chat', sys_prompt)
        self.assertNotIn('previous journal entry', sys_prompt)

        # Local model deduplicates when input_context matches the last journal entry.
        local_msgs = smart_correction.messages(
            'next',
            before=['same text'],
            private=True,
            input_context='same text',
        )
        self.assertEqual(local_msgs[0]['content'].count('same text'), 1)

    def test_apply_recording_context_uses_input_box_text(self):
        from koli.state_manager import StateManager

        sm = StateManager.__new__(StateManager)
        sm.logger = MagicMock()
        sm.app_rules = MagicMock()
        sm.app_rules.match_for_foreground.return_value = {}
        sm.profile_layer = None
        sm.config_manager = MagicMock()
        sm.config_manager.get_whisper_config.return_value = {
            'initial_prompt': '',
            'language': 'auto',
            'task': 'transcribe',
            'prompt_from_input': True,
            'prompt_from_selection': False,
        }
        sm.whisper_engine = MagicMock()

        with patch('koli.platform.input_watch.read_text_before_cursor', return_value='Talking about JumboMail\nnext line'):
            sm._apply_recording_context()

        self.assertEqual(sm._input_context, 'Talking about JumboMail\nnext line')
        self.assertEqual(sm.whisper_engine.initial_prompt, 'Talking about JumboMail next line')

    # UI Automation can cut an emoji in half; that half made OpenAI's request
    # and Whisper's tokenizer fail (2026-12-10), losing the dictation.
    def test_half_an_emoji_from_the_box_is_dropped(self):
        from koli.state_manager import StateManager
        from koli.utils import drop_lone_surrogates

        self.assertEqual(drop_lone_surrogates('\ud83d hi'), ' hi')
        self.assertEqual(drop_lone_surrogates('ok \U0001F600'), 'ok \U0001F600')
        self.assertEqual(drop_lone_surrogates('\ud83d\ude00'), '\U0001F600')

        sm = StateManager.__new__(StateManager)
        sm.logger = MagicMock()
        sm.app_rules = MagicMock()
        sm.app_rules.match_for_foreground.return_value = {}
        sm.profile_layer = None
        sm.config_manager = MagicMock()
        sm.config_manager.get_whisper_config.return_value = {
            'initial_prompt': '', 'language': 'auto', 'task': 'transcribe',
            'prompt_from_input': True, 'prompt_from_selection': False,
        }
        sm.whisper_engine = MagicMock()
        with patch('koli.platform.input_watch.read_text_before_cursor', return_value='\ude00 thanks'):
            sm._apply_recording_context()
        sm.whisper_engine.initial_prompt.encode('utf-8')   # raised before the fix
        self.assertEqual(sm.whisper_engine.initial_prompt, 'thanks')


if __name__ == '__main__':
    unittest.main()
