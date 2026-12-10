# tests/test_agent_tools.py
# Unit tests for the expanded voice agent capabilities: native web search
# (runner + Gemini transport), Koli internal tools (meetings, Drive, history,
# stats, background browser), expanded agent-desktop controls, window
# management, notifications, and automatic --headed fallback.

import os
import tempfile
import unittest
from unittest.mock import patch

from src.koli import llm
from src.koli.agent import actions, desktop, planner, runner, sandbox
from src.koli.agent.approval import Approval
from src.koli.agent.journal import Journal
from src.koli.llm.transports import gemini as gemini_wire


class _FakeBackend(actions.Backend):
    def __init__(self, root: str, headed: bool = True):
        super().__init__(desktop_enabled=lambda: True, pictures_enabled=lambda: False,
                         headed_enabled=lambda: headed)
        self.root = root
        self.desktop_calls = []
        self.desktop_reply = lambda args: {'ok': True, 'data': {}}
        self.clipboard = ''
        self.recycled = []

    def known_folder(self, name: str):
        path = os.path.join(self.root, name)
        os.makedirs(path, exist_ok=True)
        return path

    def desktop_missing(self) -> str:
        return ''

    def desktop(self, args):
        self.desktop_calls.append(list(args))
        return self.desktop_reply(args)

    def set_clipboard(self, text: str) -> bool:
        self.clipboard = text
        return True

    def to_recycle_bin(self, paths):
        self.recycled.extend(paths)
        return True

    def ask_meetings(self, question: str) -> str:
        return f"Meeting answer for: {question}"

    def search_meetings(self, query: str, limit: int = 5) -> str:
        return f"- Weekly sync (2026-12-01): discussed {query}"

    def drive_search(self, query: str = '', folder: str = '', limit: int = 20):
        return [{'id': 'file-123', 'name': 'Budget.pdf', 'webViewLink': 'https://drive.google.com/file/d/file-123',
                 'size': 2048, 'modifiedTime': '2026-12-01T10:00:00Z', 'mimeType': 'application/pdf'}]

    def drive_upload(self, local_path: str, folder: str = ''):
        return {'id': 'up-1', 'name': os.path.basename(local_path), 'webViewLink': 'https://drive.google.com/up-1'}

    def drive_download(self, file_id: str, target_dir: str) -> str:
        out = os.path.join(target_dir, 'Budget.pdf')
        with open(out, 'w', encoding='utf-8') as f:
            f.write('pdf')
        return out

    def drive_share(self, file_id: str) -> str:
        return f"https://drive.google.com/share/{file_id}"

    def dictation_history(self, text: str = '', period: str = 'all', limit: int = 10) -> str:
        return f"[2026-12-08 11:00] dictated {text or 'hello'}"

    def dictation_stats(self, days: int = 14) -> str:
        return f"Today: 5 dictations, 120 words (days={days})."

    def read_web(self, url: str) -> str:
        return f"Page text from {url}"

    def web_search(self, query: str) -> str:
        return f"Phone: 08-1234567 ({query})"


class TestWebSearch(unittest.TestCase):
    def test_gemini_transport_adds_google_search_and_omits_json_mime(self):
        captured = {}

        def fake_post(url, body, headers, timeout):
            captured['body'] = body
            return {'candidates': [{'content': {'parts': [{'text': '{"understood": true, "answer": "08-1234567"}'}]}}]}

        with patch.object(gemini_wire.http, 'post_json', side_effect=fake_post):
            text, _, _ = gemini_wire.complete('key', 'gemini-2.5-flash', [{'role': 'user', 'content': 'hi'}],
                                              json_mode=True, web=True)
        self.assertIn('08-1234567', text)
        self.assertEqual(captured['body'].get('tools'), [{'google_search': {}}])
        self.assertNotIn('generationConfig', captured['body'])

    def test_runner_passes_web_true_when_enabled(self):
        seen_web = []

        def fake_complete(feature, messages, json=False, web=False):
            seen_web.append(web)
            return llm.Result(text='{"understood": true, "answer": "08-1234567", "script": ""}')

        with tempfile.TemporaryDirectory() as tmp:
            r = runner.AgentRunner(
                complete=fake_complete, publish=lambda p: None,
                approval=Approval(listen=lambda s: None, transcribe=lambda a: ''),
                backend=_FakeBackend(tmp), journal=Journal(os.path.join(tmp, 'h.jsonl')),
                web_search=lambda: True,
            )
            outcome = r.handle("what is Haim clinic's phone number?")
        self.assertEqual(outcome, runner.RAN)
        self.assertEqual(seen_web, [True])


class TestKoliInternalTools(unittest.TestCase):
    def test_meetings_history_stats_and_web_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp)
            rec = actions.Recorder(backend)
            script = (
                'a = ask_meetings("what did we decide?")\n'
                'b = search_meetings("budget")\n'
                'c = dictation_history("hello", period="today")\n'
                'd = dictation_stats(7)\n'
                'e = read_web("https://example.com")\n'
                'f = web_search("clinic phone")\n'
                'say(f"{a} | {b} | {c} | {d} | {e} | {f}")\n'
            )
            sandbox.rehearse(script, rec)
            self.assertEqual(len(rec.said), 1)
            self.assertIn('Meeting answer for: what did we decide?', rec.said[0])
            self.assertIn('Weekly sync', rec.said[0])
            self.assertIn('dictated hello', rec.said[0])
            self.assertIn('days=7', rec.said[0])
            self.assertIn('https://example.com', rec.said[0])
            self.assertIn('08-1234567', rec.said[0])

    def test_drive_search_upload_download_share(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp)
            dl_dir = backend.known_folder('downloads')
            sample = os.path.join(dl_dir, 'notes.txt')
            with open(sample, 'w', encoding='utf-8') as f:
                f.write('hi')

            rec = actions.Recorder(backend)
            script = (
                'files = drive_search("Budget")\n'
                'first = files[0]\n'
                'say(f"{first.name}: {first.url}")\n'
                'drive_download(first, "downloads")\n'
                'drive_share(first)\n'
                'local = find_files("downloads", name_contains="notes")[0]\n'
                'drive_upload(local, folder="Koli/Notes")\n'
            )
            sandbox.rehearse(script, rec)
            self.assertEqual(len(rec.ops), 3)
            self.assertIn('Budget.pdf: https://drive.google.com/file/d/file-123', rec.said[0])

            results = actions.replay(rec.ops, backend)
            self.assertEqual([r['status'] for r in results], ['done', 'done', 'done'])
            self.assertTrue(os.path.exists(os.path.join(dl_dir, 'Budget.pdf')))
            self.assertEqual(backend.clipboard, 'https://drive.google.com/share/file-123')
            self.assertEqual(results[0]['undo']['op'], 'recycle')


class TestDesktopExpansionAndHeadedFallback(unittest.TestCase):
    def test_set_text_falls_back_to_headed_type_when_setvalue_unsupported(self):
        calls = []

        def fake_call(args):
            calls.append(list(args))
            if args[0] == 'set-value':
                return {'ok': False, 'error': {
                    'code': 'ACTION_NOT_SUPPORTED',
                    'message': 'Target is not actionable: visible (bounds are zero-sized), supported_action (SetValue is not available)',
                }}
            return {'ok': True, 'data': {}}

        op = {'op': 'ui', 'action': 'set_text', 'app': 'chrome', 'name': 'Address bar',
              'role': 'textfield', 'ref': '@s1:e8', 'text': 'hello'}
        status, _ = desktop.perform(op, fake_call, headed=True)
        self.assertEqual(status, 'done')
        self.assertEqual(calls, [
            ['set-value', '--', '@s1:e8', 'hello'],
            ['type', '--headed', '--', '@s1:e8', 'hello'],
        ])

    def test_set_text_does_not_fallback_when_headed_disabled(self):
        def fake_call(args):
            return {'ok': False, 'error': {'code': 'ACTION_NOT_SUPPORTED', 'message': 'SetValue is not available'}}

        op = {'op': 'ui', 'action': 'set_text', 'app': 'chrome', 'name': 'Address bar',
              'role': 'textfield', 'ref': '@s1:e8', 'text': 'hello'}
        status, _ = desktop.perform(op, fake_call, headed=False)
        self.assertEqual(status, 'failed')

    def test_press_requires_headed_and_focuses_window(self):
        calls = []
        op = {'op': 'ui', 'action': 'press', 'app': 'chrome', 'name': 'return', 'keys': 'return'}
        status_off, msg = desktop.perform(op, lambda a: {'ok': True}, headed=False)
        self.assertEqual(status_off, 'failed')
        self.assertIn('turned off', msg)

        status_on, _ = desktop.perform(op, lambda a: (calls.append(list(a)) or {'ok': True}), headed=True)
        self.assertEqual(status_on, 'done')
        self.assertEqual(calls, [['focus-window', '--app', 'chrome'], ['press', '--headed', 'return']])

    def test_window_scroll_and_notification_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp, headed=True)
            backend.desktop_reply = lambda args: (
                {'ok': True, 'data': {'apps': [{'name': 'chrome.exe'}]}} if args[0] == 'list-apps'
                else {'ok': True, 'data': {'notifications': [{'app': 'Slack', 'body': 'New message'}]}}
                if args[0] == 'list-notifications'
                else {'ok': True, 'data': {}}
            )
            rec = actions.Recorder(backend)
            script = (
                'notes = notifications()\n'
                'say(notes)\n'
                'window_maximize("chrome")\n'
                'dismiss_notification(0)\n'
                'open_surface("action-center")\n'
            )
            sandbox.rehearse(script, rec)
            self.assertIn('Slack: New message', rec.said[0])
            results = actions.replay(rec.ops, backend)
            self.assertEqual([r['status'] for r in results], ['done', 'done', 'done'])
            self.assertIn(['maximize', '--app', 'chrome'], backend.desktop_calls)
            self.assertIn(['dismiss-notification', '0'], backend.desktop_calls)
            self.assertIn(['open-system-surface', 'action-center'], backend.desktop_calls)

    def test_parse_step_accepts_press_scroll_and_window_verbs(self):
        parsed = planner.parse_step(
            '{"steps": ['
            '{"do": "press", "keys": "return", "risk": "read"},'
            '{"do": "scroll", "control": 4, "direction": "down", "amount": 5, "risk": "read"},'
            '{"do": "minimize", "risk": "read"}'
            '], "final": "", "done": "", "stuck": "", "not_here": false, "doing": "Scrolling"}'
        )
        self.assertIsNotNone(parsed)
        self.assertEqual([s['action'] for s in parsed['steps']], ['press', 'scroll', 'window_minimize'])
        self.assertEqual(parsed['steps'][0]['keys'], 'return')
        self.assertEqual(parsed['steps'][1]['direction'], 'down')
        self.assertEqual(parsed['steps'][1]['amount'], 5)

    def test_step_messages_includes_conversation_so_far(self):
        recent = [{'you': 'what is the clinic phone?', 'koli': '08-931-1200'}]
        msgs = planner.step_messages(
            'dial this number in 3CX', {'app': '3CXSoftphone', 'controls': [], 'image': None},
            [], [], 1, 8, recent=recent,
        )
        self.assertIn('conversation_so_far', msgs[1]['content'])
        self.assertIn('08-931-1200', msgs[1]['content'])


if __name__ == '__main__':
    unittest.main()
