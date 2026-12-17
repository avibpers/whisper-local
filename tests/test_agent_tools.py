# tests/test_agent_tools.py
# Unit tests for the expanded voice agent capabilities: native web search
# (runner + Gemini transport), Koli internal tools (meetings, Drive, history,
# stats, background browser), expanded agent-desktop controls, window
# management, notifications, and automatic --headed fallback.

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.koli import llm
from src.koli.agent import actions, desktop, planner, policy, runner, sandbox
from src.koli.agent.approval import Approval
from src.koli.agent.journal import Journal
from src.koli.agent.world import World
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
        self.window_list = []   # the open windows a test sets, as platform windows() gives them
        self.world = World(lambda: self.window_list, lambda: (1, 1))

    def known_folder(self, name: str):
        path = os.path.join(self.root, name)
        os.makedirs(path, exist_ok=True)
        return path

    def desktop_missing(self) -> str:
        return ''

    # Never Windows: the window is "in front" unless a test says otherwise.
    front_result = True

    def bring_front(self, hwnd: int) -> bool:
        self.fronted = getattr(self, 'fronted', []) + [hwnd]
        return self.front_result

    # Desktops moved to and Enters pressed, never for real.
    def switch_desktop(self, number: int) -> bool:
        self.switched = getattr(self, 'switched', []) + [number]
        return True

    def press_enter(self) -> bool:
        self.entered = getattr(self, 'entered', 0) + 1
        return True

    # No real windows here: no order to put them in.
    def window_order(self, exe: str):
        return []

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
            text, *_ = gemini_wire.complete('key', 'gemini-2.5-flash', [{'role': 'user', 'content': 'hi'}],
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
        op['window'] = 'w-3'
        status, _ = desktop.perform(op, fake_call, headed=True, bring_front=lambda hwnd: True)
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


class TestEveryControl(unittest.TestCase):
    # A window as agent-desktop reports it: bounds with Windows' invisible
    # border (7 px left, right and bottom at 100%), the picture without it.
    WINDOW = {'x': 929.0, 'y': -1440.0, 'width': 523.0, 'height': 693.0}
    SHOT = {'width': 509, 'height': 686}

    def geometry(self, sent_width=509):
        image = {'width': sent_width, 'height': round(686 * sent_width / 509)}
        return desktop._geometry(self.WINDOW, self.SHOT, image, 'w-1')

    # The picture's top left is the window's corner past the border, and a
    # point of a shrunken picture scales back to screen pixels.
    def test_a_point_of_the_picture_is_a_point_of_the_screen(self):
        geometry = self.geometry()
        self.assertEqual(desktop.to_screen(geometry, 0, 0), (936, -1440))
        self.assertEqual(desktop.to_screen(geometry, 100, 50), (1036, -1390))
        self.assertEqual(desktop.to_screen(geometry, 9999, -5), (936 + 508, -1440), 'kept inside the picture')
        half = self.geometry(sent_width=254)
        self.assertEqual(desktop.to_screen(half, 50, 25)[0], round(936 + 50 * 509 / 254))

    # Maximized on a 125% screen: 9 px past every edge, the top too.
    def test_a_maximized_window_loses_its_border_on_every_side(self):
        geometry = desktop._geometry({'x': 2549, 'y': -1460, 'width': 2578, 'height': 1398},
                                     {'width': 2560, 'height': 1380}, {'width': 1280, 'height': 690}, 'w-2')
        self.assertEqual(desktop.to_screen(geometry, 0, 0), (2558, -1451))

    def test_a_controls_middle_is_shown_as_a_point_of_the_picture(self):
        geometry = self.geometry()
        self.assertEqual(desktop.to_picture(geometry, {'x': 1036, 'y': -1400, 'width': 20, 'height': 10}), (110, 45))
        self.assertIsNone(desktop.to_picture(geometry, {'x': 5000, 'y': 0, 'width': 10, 'height': 10}))

    def test_a_point_is_named_after_the_smallest_control_under_it(self):
        hits = [{'name': 'Toolbar', 'role': 'group', 'bounds': {'x': 0, 'y': 0, 'width': 500, 'height': 50}},
                {'name': 'Send', 'role': 'button', 'bounds': {'x': 100, 'y': 10, 'width': 40, 'height': 20}}]
        self.assertEqual(desktop.control_at(hits, 110, 20)['name'], 'Send')
        self.assertEqual(desktop.control_at(hits, 300, 20)['name'], 'Toolbar')
        self.assertIsNone(desktop.control_at(hits, 300, 300))

    def test_parse_step_reads_every_new_step_word(self):
        parsed = planner.parse_step(json.dumps({'steps': [
            {'do': 'click_at', 'x': 10, 'y': 20, 'button': 'right', 'count': 2, 'modifiers': ['ctrl'], 'risk': 'read'},
            {'do': 'drag', 'from': [1, 2], 'to': [3, 4]},
            {'do': 'drag', 'control': 3, 'to_control': 7},
            {'do': 'draw', 'strokes': [[[0, 0], [10, 0], [10, 10]], [[5, 5]]]},
            {'do': 'triple_click', 'control': 2},
        ]}))
        self.assertEqual([s['action'] for s in parsed['steps']],
                         ['mouse_click', 'drag_points', 'drag', 'draw'])
        click, line, card, drawing = parsed['steps']
        self.assertEqual((click['button'], click['count'], click['modifiers']), ('right', 2, ['ctrl']))
        self.assertEqual((line['from'], line['to']), ([1.0, 2.0], [3.0, 4.0]))
        self.assertEqual(card['to_control'], 7)
        self.assertEqual(len(drawing['strokes']), 2)
        more = planner.parse_step(json.dumps({'steps': [
            {'do': 'type', 'control': 4, 'text': 'hi'}, {'do': 'wait', 'seconds': 3},
            {'do': 'read_clipboard'}, {'do': 'move_window', 'x': -100, 'y': 0},
            {'do': 'click_at'}]}))
        self.assertEqual([s['action'] for s in more['steps']], ['type', 'wait', 'clipboard_get', 'window_move'],
                         'a click_at without a point is dropped')

    # She is told about points only when she can use them.
    def test_points_are_offered_only_with_a_picture_and_the_mouse(self):
        geometry = self.geometry()
        control = {'n': 1, 'role': 'button', 'name': 'Pen', 'bounds': {'x': 1036, 'y': -1400, 'width': 20, 'height': 10}}
        view = {'app': 'chrome', 'controls': [control], 'image': {'mime': 'image/jpeg', 'data': 'x'},
                'geometry': geometry, 'pointing': True}
        system, user = planner.step_messages('draw a house', view, [], [], 1, 8)
        self.assertIn('click_at', system['content'])
        self.assertIn('509×686', system['content'])
        self.assertIn('1 button: Pen @ 110,45', user['content'])
        self.assertNotIn("isn't in the list can't be pressed", system['content'])
        system, user = planner.step_messages('draw a house', {**view, 'pointing': False}, [], [], 1, 8)
        self.assertNotIn('click_at', system['content'])
        self.assertNotIn('@ 110,45', user['content'])

    # Raw points name no window: the window comes to the front and must be
    # where it was, and negative coordinates are written with "=".
    def test_a_click_at_a_point_checks_the_window_first(self):
        calls = []

        def call(args):
            calls.append(list(args))
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-1', 'bounds': dict(self.WINDOW)}]}
            return {'ok': True, 'data': {}}
        op = {'op': 'ui', 'action': 'mouse_click', 'app': 'chrome', 'name': 'a spot', 'x': 1036, 'y': -1390,
              'button': 'left', 'count': 1, 'modifiers': ['shift'], 'window': 'w-1', 'window_bounds': dict(self.WINDOW)}
        self.assertEqual(desktop.perform(op, call, headed=True), ('done', ''))
        self.assertEqual(calls[0], ['focus-window', '--window-id', 'w-1'])
        self.assertEqual(calls[-1], ['mouse-click', '--headed', '--xy=1036,-1390', '--button', 'left',
                                     '--count', '1', '--modifiers=shift'])
        moved = {**self.WINDOW, 'x': 100.0}
        calls.clear()
        status, why = desktop.perform(op, lambda a: calls.append(a) or (
            {'ok': True, 'data': [{'id': 'w-1', 'bounds': moved}]} if a[0] == 'list-windows' else {'ok': True}),
            headed=True)
        self.assertEqual((status, why), ('skipped', 'the window moved since Koli looked at it'))
        self.assertFalse(any(a[0] == 'mouse-click' for a in calls))
        self.assertEqual(desktop.perform(op, call, headed=False)[0], 'failed', 'no mouse without the fallback')

    # A fake agent-desktop for steps at a point: the window is where it was.
    def point_call(self, calls, replies=None):
        def call(args):
            calls.append(list(args))
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-1', 'bounds': dict(self.WINDOW)}]}
            return (replies or {}).get(args[0], {'ok': True, 'data': {}})
        return call

    PLACE = {'window': 'w-1', 'window_bounds': WINDOW}

    def test_a_drawing_is_short_drags_joined_end_to_end(self):
        calls = []
        op = {'op': 'ui', 'action': 'draw', 'app': 'chrome', 'name': 'a spot',
              'strokes': [[[0, 0], [10, 0], [10, -10]], [[5, 5]]], **self.PLACE}
        status, _ = desktop.perform(op, self.point_call(calls), headed=True)
        self.assertEqual(status, 'done')
        batches = [a for a in calls if a[:2] == ['--headed', 'batch']]
        self.assertEqual(len(batches), 1, 'one batch')
        entries = json.loads(batches[0][2])
        self.assertEqual([(e['command'], e['args'].get('from_xy') or e['args'].get('xy'), e['args'].get('to_xy'))
                          for e in entries],
                         [('drag', '0,0', '10,0'), ('drag', '10,0', '10,-10'), ('mouse-click', '5,5', None)])
        calls.clear()
        long_stroke = [[[i, 0] for i in range(40)]]
        desktop.perform({**op, 'strokes': long_stroke}, self.point_call(calls), headed=True)
        self.assertEqual(sum(a[1:2] == ['batch'] for a in calls), 5, '39 lines go in batches of 8')

    # A batch can answer ok while one of its lines failed: the drawing stops there.
    def test_a_line_that_failed_inside_a_batch_fails_the_drawing(self):
        reply = {'ok': True, 'data': {'results': [{'ok': True}, {'ok': False, 'error': {'message': 'occluded'}}],
                                      'not_started_entries': 0}}
        op = {'op': 'ui', 'action': 'draw', 'app': 'chrome', 'name': 'a spot',
              'strokes': [[[0, 0], [10, 0], [20, 0]]], **self.PLACE}
        self.assertEqual(desktop.perform(op, self.point_call([], {'--headed': reply}), headed=True),
                         ('failed', 'occluded'))

    # Windows says no to the window coming up: no key goes to whatever is there.
    def test_key_not_pressed_when_focus_refused(self):
        calls = []

        def call(args):
            calls.append(args)
            return {'ok': True}
        status, detail = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'window': 'w-1', 'keys': 'ctrl+t'},
                                         call, headed=True, bring_front=lambda hwnd: False)
        self.assertEqual(status, 'skipped')
        self.assertIn("didn't let Koli", detail)
        self.assertFalse([a for a in calls if a[0] == 'press'])

    def test_key_pressed_once_its_window_is_in_front(self):
        calls, fronted = [], []
        status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'window': 'w-197518', 'keys': 'ctrl+t'},
                                    lambda args: calls.append(args) or {'ok': True}, headed=True,
                                    bring_front=lambda hwnd: fronted.append(hwnd) or True)
        self.assertEqual(status, 'done')
        self.assertEqual(fronted, [197518])
        self.assertEqual([a[0] for a in calls], ['press'])

    # Only the app is named: its main window is the one brought up.
    def test_key_to_an_app_brings_its_main_window(self):
        calls, fronted = [], []

        def call(args):
            calls.append(args[0])
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-42', 'is_focused': True}]}
            return {'ok': True}
        status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'keys': 'f5'}, call, headed=True,
                                    bring_front=lambda hwnd: fronted.append(hwnd) or True)
        self.assertEqual((status, fronted), ('done', [42]))
        # No window to be found for the app: no key on a guess.
        calls.clear()
        status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'keys': 'f5'},
                                    lambda args: calls.append(args[0]) or {'ok': False}, headed=True,
                                    bring_front=lambda hwnd: True)
        self.assertEqual(status, 'skipped')
        self.assertNotIn('press', calls)

    # Without Windows' way, agent-desktop's focus-window decides, and its refusal stops the key too.
    def test_key_not_pressed_when_focus_window_refuses(self):
        calls = []
        status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': 'chrome', 'keys': 'f5'},
                                    lambda a: calls.append(a[0]) or {'ok': a[0] != 'focus-window'}, headed=True)
        self.assertEqual(status, 'skipped')
        self.assertEqual(calls, ['focus-window'])

    def test_key_to_current_focus_still_pressed(self):
        # No app and no window named: the keys go where the user is, as before.
        calls = []
        status, _ = desktop.perform({'op': 'ui', 'action': 'press', 'app': '', 'keys': 'return'},
                                    lambda args: calls.append(args) or {'ok': True}, headed=True)
        self.assertEqual(status, 'done')
        self.assertEqual([a[0] for a in calls], ['press'])

    # A point is not sent either when Windows refuses the window.
    def test_a_point_is_not_sent_when_focus_refused(self):
        calls = []

        def call(args):
            calls.append(args[0])
            return {'ok': True, 'data': [{'id': 'w-1', 'bounds': dict(self.WINDOW)}]}
        op = {'op': 'ui', 'action': 'mouse_click', 'app': 'chrome', 'name': 'a spot', 'x': 5, 'y': 5,
              'window': 'w-1', 'window_bounds': dict(self.WINDOW)}
        status, why = desktop.perform(op, call, headed=True, bring_front=lambda hwnd: False)
        self.assertEqual(status, 'skipped')
        self.assertIn("didn't let Koli", why)
        self.assertNotIn('mouse-click', calls)

    # A point that can't be tied to its window is never sent.
    def test_a_point_without_its_window_is_not_sent(self):
        calls = []
        op = {'op': 'ui', 'action': 'mouse_click', 'app': 'chrome', 'name': 'a spot', 'x': 5, 'y': 5}
        self.assertEqual(desktop.perform(op, lambda a: calls.append(a) or {'ok': True}, headed=True)[0], 'skipped')
        refused = lambda a: calls.append(a) or ({'ok': False, 'error': {'code': 'X'}} if a[0] == 'focus-window'
                                                else {'ok': True, 'data': []})
        self.assertEqual(desktop.perform({**op, **self.PLACE}, refused, headed=True)[0], 'skipped')
        self.assertFalse(any(a[0] == 'mouse-click' for a in calls))

    # A drop target is judged by the password gate like the control dragged.
    def test_dragging_onto_delete_asks_for_the_password(self):
        drag = {'op': 'ui', 'action': 'drag', 'app': 'Explorer', 'name': 'notes.pdf', 'to_name': 'Delete',
                'live': True, 'risk': 'read'}
        self.assertTrue(policy.ui_reasons(drag))
        self.assertEqual(policy.ui_reasons({**drag, 'to_name': 'Archive'}), [])

    # A drag with "to_control" is by numbers even when the answer also echoes points.
    def test_a_drag_onto_a_control_stays_one_even_with_points_echoed(self):
        parsed = planner.parse_step(json.dumps({'steps': [
            {'do': 'drag', 'control': 3, 'to_control': 7, 'from': [0, 0], 'to': [0, 0]}]}))
        self.assertEqual(parsed['steps'][0]['action'], 'drag')

    # What the clipboard holds reaches the AI's next round, never the history.
    def test_clipboard_text_goes_to_the_next_round_only(self):
        import threading
        from src.koli.agent import app_memory, app_steps
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp)
            backend.desktop_reply = lambda a: ({'ok': True, 'data': {'found': True, 'text': 'secret 4411'}}
                                               if a[0] == 'clipboard-get' else {'ok': True, 'data': {}})
            steps = app_steps.AppSteps(lambda *a, **k: None, backend, app_memory.AppMemory(os.path.join(tmp, 'm')),
                                       say=lambda *a, **k: None, approve=lambda *a: True, cancel=threading.Event())
            steps.sentence, steps.app, steps.ops, steps.results, steps.trail = 'x', 'chrome', [], [], []
            op = steps._op({}, None, {'action': 'clipboard_get', 'risk': 'read'})
            self.assertEqual(steps._do(op), 'done')
            self.assertIn('secret 4411', steps.trail[-1])
            self.assertNotIn('secret', json.dumps(steps.ops) + json.dumps(steps.results))

    def test_the_commands_that_were_sent_wrong_now_match_the_program(self):
        calls = []
        call = lambda a: calls.append(list(a)) or {'ok': True}
        desktop.perform({'op': 'ui', 'action': 'window_move', 'app': 'chrome', 'x': -2500, 'y': 10}, call)
        desktop.perform({'op': 'ui', 'action': 'window_resize', 'app': 'chrome', 'width': 900, 'height': 700}, call)
        desktop.perform({'op': 'ui', 'action': 'drag', 'app': 'chrome', 'window': 'w-1', 'name': 'Card', 'ref': '@s1:e1',
                         'target_ref': '@s1:e9'}, call, headed=True, bring_front=lambda hwnd: True)
        desktop.perform({'op': 'ui', 'action': 'mouse_wheel', 'app': 'chrome', 'x': 5, 'y': 6, 'dx': 0, 'dy': -3,
                         **self.PLACE}, self.point_call(calls), headed=True)
        self.assertEqual(calls[0], ['move-window', '--app', 'chrome', '--x=-2500', '--y=10'])
        self.assertEqual(calls[1], ['resize-window', '--app', 'chrome', '--width=900', '--height=700'])
        self.assertEqual(calls[2][:6], ['drag', '--headed', '--from', '@s1:e1', '--to', '@s1:e9'])
        self.assertEqual(calls[-1][:6], ['mouse-wheel', '--headed', '--x=5', '--y=6', '--dx=0', '--dy=-3'])

    def test_waiting_and_the_clipboard(self):
        replies = {'clipboard-get': {'ok': True, 'data': {'found': True, 'type': 'text', 'text': 'order 4411'}}}
        calls = []
        call = lambda a: calls.append(list(a)) or replies.get(a[0], {'ok': True})
        op = {'op': 'ui', 'action': 'clipboard_get', 'app': 'x'}
        self.assertEqual(desktop.perform(op, call), ('done', 'read 10 characters'))
        self.assertEqual(op['read_text'], 'order 4411')
        desktop.perform({'op': 'ui', 'action': 'wait', 'app': 'chrome', 'seconds': 60}, call)
        self.assertEqual(calls[-1], ['wait', '10000'], 'at most 10 s')
        desktop.perform({'op': 'ui', 'action': 'wait', 'app': 'chrome', 'text': 'Saved', 'seconds': 4}, call)
        self.assertEqual(calls[-1], ['wait', '--text', 'Saved', '--app', 'chrome', '--timeout', '4000'])

    # In the loop: a point of the picture becomes a point of the screen, named
    # after the control it lands on (the password gate reads that), and a run
    # with points is no recipe for memory.
    def test_the_loop_turns_points_into_screen_steps_and_remembers_no_recipe(self):
        import threading
        from src.koli.agent import app_memory, app_steps
        with tempfile.TemporaryDirectory() as tmp:
            memory = app_memory.AppMemory(os.path.join(tmp, 'agent'))
            steps = app_steps.AppSteps(lambda *a, **k: None, _FakeBackend(tmp), memory, say=lambda *a, **k: None,
                                       approve=lambda *a: True, cancel=threading.Event())
            steps.sentence, steps.app, steps.ops, steps.results, steps.trail = 'draw a house', 'chrome', [], [], []
            view = {'geometry': self.geometry(), 'window': 'w-1', 'pointing': True,
                    'hits': [{'name': 'Delete all', 'role': 'button',
                              'bounds': {'x': 1030, 'y': -1400, 'width': 20, 'height': 20}}]}
            click = steps._op(view, None, {'action': 'mouse_click', 'x': 100, 'y': 45, 'button': 'left',
                                           'count': 1, 'modifiers': [], 'risk': 'read'})
            self.assertEqual((click['x'], click['y'], click['name']), (1036, -1395, 'Delete all'))
            self.assertTrue(policy.ui_reasons({**click, 'live': True}), 'a danger word under the point asks')
            drawing = steps._op(view, None, {'action': 'draw', 'strokes': [[[0, 0], [10, 0]]], 'risk': 'change'})
            self.assertEqual(drawing['strokes'], [[[936, -1440], [946, -1440]]])
            self.assertEqual(drawing['name'], 'a spot')
            self.assertEqual(policy.ui_reasons({**drawing, 'live': True}), [], 'a drawing on nothing named runs')
            sneaky = steps._op(view, None, {'action': 'draw', 'strokes': [[[0, 0], [10, 0], [100, 45]]],
                                            'risk': 'change'})
            self.assertTrue(policy.ui_reasons({**sneaky, 'live': True}), 'a stroke ending on "Delete all" asks')
            steps.ops, steps.results = [drawing], [{'status': 'done'}]
            steps._end(app_steps.RAN, 'Drew a house')
            self.assertIsNone(memory.recipe('chrome', 'draw a house'))

    # Only a few harmless built-in apps start by name (agent-desktop's launch
    # reaches only System32, where the shells live), by both ways of asking.
    def test_only_harmless_built_in_apps_start_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp, headed=True)
            backend.desktop_reply = lambda args: (
                {'ok': True, 'data': {'apps': []}} if args[0] == 'list-apps' else {'ok': True, 'data': {}})
            backend.apps = lambda: {'google chrome': 'C:/Start/Google Chrome.lnk'}
            rec = actions.Recorder(backend)
            sandbox.rehearse('open_app("Paint")', rec)
            actions.replay(rec.ops, backend)
            self.assertIn(['launch', '--activate', '--', 'mspaint'], backend.desktop_calls)
            for refused in ('powershell', 'cmd', 'diskpart', 'C:\\\\tools\\\\x.exe', 'run.bat', 'Netflix'):
                with self.assertRaises(Exception, msg=refused):
                    sandbox.rehearse(f'open_app("{refused}")', actions.Recorder(backend))
        calls = []
        status, why = desktop.perform({'op': 'ui', 'action': 'launch', 'app': '', 'name': 'powershell'},
                                      lambda a: calls.append(a) or {'ok': True})
        self.assertEqual(status, 'failed', "the loop's open_app step is checked too")
        self.assertEqual(calls, [])

    # A step at a point is judged by every named control under it.
    def test_every_control_under_a_point_counts_for_the_password(self):
        hits = [{'name': 'Delete account', 'role': 'group', 'bounds': {'x': 0, 'y': 0, 'width': 200, 'height': 50}},
                {'name': 'Icon', 'role': 'image', 'bounds': {'x': 10, 'y': 10, 'width': 20, 'height': 20}}]
        self.assertEqual([c['name'] for c in desktop.controls_at(hits, 15, 15)], ['Icon', 'Delete account'])
        click = {'op': 'ui', 'action': 'mouse_click', 'app': 'chrome', 'name': 'Icon', 'under': 'Icon Delete account',
                 'live': True, 'risk': 'read'}
        self.assertTrue(policy.ui_reasons(click))

    # Reading the clipboard or notifications needs the request's own words.
    def test_private_reads_need_the_request_to_ask(self):
        import threading
        from src.koli.agent import app_memory, app_steps
        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp)
            steps = app_steps.AppSteps(lambda *a, **k: None, backend, app_memory.AppMemory(os.path.join(tmp, 'm')),
                                       say=lambda *a, **k: None, approve=lambda *a: True, cancel=threading.Event())
            steps.app, steps.ops, steps.results, steps.trail = 'chrome', [], [], []
            read = {'steps': [{'action': 'clipboard_get', 'control': 0, 'risk': 'read'}], 'doing': ''}
            steps.sentence = 'reply to the last message'
            self.assertFalse(steps._round({'controls': []}, read))
            self.assertEqual(backend.desktop_calls, [], 'a page asked, not you: nothing read')
            for sentence in ('copy the copyright line', 'paste it in the box', 'תענה להודעה האחרונה'):
                steps.sentence = sentence
                steps._round({'controls': []}, read)
            self.assertEqual(backend.desktop_calls, [], 'copy, paste and message alone ask nothing')
            steps.sentence = 'paste what I copied into the chat'
            steps._round({'controls': []}, read)
            self.assertEqual(backend.desktop_calls, [['clipboard-get']])
            self.assertTrue(app_steps.ASKED_FOR['clipboard_get'].search('תדביק את מה שהעתקתי'))
            self.assertTrue(app_steps.ASKED_FOR['notifications'].search('תקריא לי את ההתראות'))
            self.assertFalse(app_steps.ASKED_FOR['notifications'].search('reply to the last message'))


# ── Looking in the window you see ────────────────────────────────────────────

class TestLookInTheVisibleWindow(unittest.TestCase):
    # `list-windows` as agent-desktop answers it.
    @staticmethod
    def windows(*entries):
        return lambda args: {'ok': True, 'data': [
            {'id': wid, 'is_focused': focused, 'minimized': minimized} for wid, focused, minimized in entries]}

    # Thirteen Chrome windows, none focused: the one Windows lists first
    # (most recently used) is the one in view, not agent-desktop's first.
    def test_of_unfocused_windows_the_most_recently_used_is_picked(self):
        call = self.windows(('w-1', False, False), ('w-2', False, False))
        self.assertEqual(desktop._main_window(call, 'chrome', lambda app: [2, 1]), 'w-2')
        self.assertEqual(desktop._main_window(call, 'chrome', lambda app: [1, 2]), 'w-1')

    def test_the_focused_window_wins_whatever_the_order(self):
        call = self.windows(('w-1', True, False), ('w-2', False, False))
        self.assertEqual(desktop._main_window(call, 'chrome', lambda app: [2, 1]), 'w-1')

    # A handle Windows lists that the program doesn't, or a minimized one, is passed over.
    def test_windows_the_program_does_not_list_or_that_are_minimized_are_passed_over(self):
        call = self.windows(('w-1', False, False), ('w-2', False, True))
        self.assertEqual(desktop._main_window(call, 'chrome', lambda app: [9, 2, 1]), 'w-1')

    def test_without_an_order_the_first_listed_window_is_used_as_before(self):
        call = self.windows(('w-1', False, False), ('w-2', False, False))
        self.assertEqual(desktop._main_window(call, 'chrome'), 'w-1')
        self.assertEqual(desktop._main_window(call, 'chrome', lambda app: []), 'w-1')

    # A fake program: `seen` is [(command, thread)]; the snapshot waits (at
    # most 2 s) for the menu read to have started, which only happens when
    # both run side by side.
    def program(self):
        seen, menus_started = [], threading.Event()

        def call(args):
            seen.append((args[0], threading.get_ident()))
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-1', 'is_focused': True}]}
            if args[0] == 'list-surfaces':
                menus_started.set()
                return {'ok': True, 'data': {'surfaces': []}}
            if args[0] == 'snapshot':
                self.menus_read_during_snapshot = menus_started.wait(2) if self.expect_menus else False
                return {'ok': True, 'data': {'tree': {'role': 'window', 'children': []}}}
            return {'ok': True, 'data': {}}
        return call, seen

    def test_no_menu_read_when_not_asked(self):
        self.expect_menus = False
        call, seen = self.program()
        desktop.see(call, 'chrome', surfaces=False)
        self.assertNotIn('list-surfaces', [name for name, _ in seen])

    # The menus are read on a thread of their own, while the controls are read.
    def test_menus_are_read_beside_the_controls(self):
        self.expect_menus = True
        call, seen = self.program()
        desktop.see(call, 'chrome', surfaces=True)
        threads = dict(seen)
        self.assertNotEqual(threads['list-surfaces'], threads['snapshot'])
        self.assertTrue(self.menus_read_during_snapshot, 'the menu read had started while the snapshot ran')

    # The order is used when the program is asked for the app's window.
    def test_see_picks_its_window_with_the_order(self):
        self.expect_menus = False
        calls = []

        def call(args):
            calls.append(args)
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-1'}, {'id': 'w-2'}]}
            return {'ok': True, 'data': {'tree': {'role': 'window', 'children': []}}}
        view = desktop.see(call, 'chrome', picture=False, surfaces=False, order=lambda app: [2, 1])
        self.assertEqual(view['window'], 'w-2')
        self.assertIn(['--window-id', 'w-2'], [a[a.index('--window-id'):a.index('--window-id') + 2]
                                               for a in calls if '--window-id' in a])


# ── Physical input only into a window in front ──────────────────────────────

class TestHeadedStepsNeedTheFrontWindow(unittest.TestCase):
    def op(self, action, **extra):
        return {'op': 'ui', 'action': action, 'app': 'chrome', 'window': 'w-7', 'name': 'a box', 'ref': '@s1:3',
                'target_ref': '@s1:4', **extra}

    def recording_call(self, reply=lambda args: {'ok': True, 'data': {}}):
        calls = []
        return calls, lambda args: calls.append(list(args)) or reply(args)

    def test_a_double_click_a_hover_a_triple_click_and_a_drag_wait_for_the_front(self):
        for action, command in (('double_click', 'double-click'), ('triple_click', 'triple-click'),
                                ('hover', 'hover'), ('drag', 'drag')):
            with self.subTest(action):
                calls, call = self.recording_call()
                status, why = desktop.perform(self.op(action), call, headed=True, bring_front=lambda hwnd: False)
                self.assertEqual(status, 'skipped')
                self.assertIn("didn't let Koli", why)
                self.assertFalse([a for a in calls if a[0] == command], 'nothing was sent')
                calls, call = self.recording_call()
                fronted = []
                status, _ = desktop.perform(self.op(action), call, headed=True,
                                            bring_front=lambda hwnd: fronted.append(hwnd) or True)
                self.assertEqual((status, fronted), ('done', [7]))
                self.assertEqual([a[0] for a in calls], [command])

    # Without Windows' own way, agent-desktop's focus-window decides.
    def test_a_double_click_asks_focus_window_when_there_is_no_other_way(self):
        calls, call = self.recording_call(lambda args: {'ok': args[0] != 'focus-window'})
        status, _ = desktop.perform(self.op('double_click'), call, headed=True)
        self.assertEqual(status, 'skipped')
        self.assertEqual([a[0] for a in calls], ['focus-window'])

    # A headless click that can't be delivered falls back to the real mouse
    # only in a window in front: the headless try itself needs no window.
    def test_the_headed_fallback_waits_for_the_front_window(self):
        def reply(args):
            if '--headed' in args:
                return {'ok': True, 'data': {}}
            return {'ok': False, 'error': {'code': 'ACTION_NOT_SUPPORTED', 'message': 'not supported'}}
        for action, command in (('click', 'click'), ('set_text', 'set-value')):
            with self.subTest(action):
                calls, call = self.recording_call(reply)
                status, why = desktop.perform(self.op(action, text='hi'), call, headed=True,
                                              bring_front=lambda hwnd: False)
                self.assertEqual(status, 'skipped')
                self.assertIn("didn't let Koli", why)
                self.assertEqual([a[0] for a in calls], [command], 'only the headless try was sent')
                self.assertNotIn('--headed', calls[0])
                calls, call = self.recording_call(reply)
                status, _ = desktop.perform(self.op(action, text='hi'), call, headed=True,
                                            bring_front=lambda hwnd: True)
                self.assertEqual(status, 'done')
                self.assertTrue(any('--headed' in a for a in calls), 'the fallback ran in the front window')

    # A step on a control by its name, with no --headed, works in a background window.
    def test_a_step_by_name_needs_no_front_window(self):
        for action, command in (('click', 'click'), ('set_text', 'set-value'), ('select', 'select'),
                                ('toggle', 'toggle')):
            with self.subTest(action):
                calls, call = self.recording_call()
                status, _ = desktop.perform(self.op(action, text='hi', option='x'), call, headed=True,
                                            bring_front=lambda hwnd: self.fail('no window needed'))
                self.assertEqual(status, 'done')
                self.assertEqual([a[0] for a in calls], [command])


# ── Opening a web address, and steps chained in one round ────────────────────

class TestOpenAddressAndChainedSteps(unittest.TestCase):
    SKETCH = 'https://sketch.io/sketchpad/'
    REFUSED = ('open address only for a site the request names, with a short path and nothing after it: '
               'nothing was opened')

    @staticmethod
    def answer(*steps, **fields):
        return llm.Result(text=json.dumps({'steps': list(steps), **fields}))

    # An AppSteps over the fake backend; its looks are canned (one control, "Close tab", number 3).
    def loop(self, tmp, sentence, answers, sleeps=None):
        from src.koli.agent import app_memory, app_steps
        backend = _FakeBackend(tmp)
        backend.opened = []
        backend.open_path = backend.opened.append
        self.looks = []
        controls = [{'n': 3, 'role': 'button', 'name': 'Close tab', 'ref': '@s1:e3', 'states': []},
                    {'n': 5, 'role': 'button', 'name': 'Reload', 'ref': '@s1:e5', 'states': []}]

        def see(call, app, words=(), picture=True, window=None, surfaces=True, order=None):
            self.looks.append({'window': window})
            return {'app': app, 'window': window or 'w-1', 'controls': [dict(c) for c in controls], 'image': None,
                    'geometry': None, 'hits': []}
        answers = list(answers)
        steps = app_steps.AppSteps(lambda *a, **k: answers.pop(0), backend, app_memory.AppMemory(os.path.join(tmp, 'm')),
                                   say=lambda *a, **k: None, approve=lambda *a: True, cancel=threading.Event(),
                                   sleep=(sleeps if sleeps is not None else []).append)
        patches = [patch.object(desktop, 'see', see), patch.object(desktop, 'displays', lambda call: []),
                   patch.object(desktop, '_main_window', lambda *a, **k: None)]
        for each in patches:
            each.start()
            self.addCleanup(each.stop)
        return steps, backend, lambda: steps.run(sentence, 'chrome')

    def test_only_a_web_address_survives_parsing(self):
        parse = lambda url: planner.parse_step(json.dumps({'steps': [{'do': 'open_address', 'text': url}]}))['steps']
        kept = parse(self.SKETCH)
        self.assertEqual([(s['action'], s['text']) for s in kept], [('open_url', self.SKETCH)])
        self.assertTrue(parse('http://example.com'))
        for refused in ('file:///C:/x', 'javascript:alert(1)', 'ftp://example.com/x', 'sketch.io', '', 'https://',
                        'https://exa mple.com'):
            with self.subTest(refused):
                self.assertEqual(parse(refused), [])

    def test_a_click_a_wait_and_a_key_press_run_with_one_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'close this tab', [self.answer(
                {'do': 'click', 'control': 3, 'risk': 'read'}, {'do': 'wait', 'text': 'Saved', 'risk': 'read'},
                {'do': 'press', 'keys': 'ctrl+w', 'risk': 'read'}, final='Closed')])
            self.assertEqual(run()['outcome'], 'ran')
            self.assertEqual(len(self.looks), 1)
            self.assertEqual([op['action'] for op in steps.ops], ['click', 'wait', 'press'])

    def test_a_second_step_on_a_control_waits_for_a_new_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'x', [
                self.answer({'do': 'click', 'control': 3, 'risk': 'read'}, {'do': 'click', 'control': 5, 'risk': 'read'}),
                self.answer(done='ok')])
            run()
            self.assertEqual([op['action'] for op in steps.ops], ['click'])
            self.assertIn('left for after a new look', steps.trail[-1])
        # A wait between does not turn the screen into one already looked at.
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'x', [
                self.answer({'do': 'click', 'control': 3, 'risk': 'read'}, {'do': 'wait', 'seconds': 1, 'risk': 'read'},
                            {'do': 'click', 'control': 5, 'risk': 'read'}), self.answer(done='ok')])
            run()
            self.assertEqual([op['action'] for op in steps.ops], ['click', 'wait'])
            self.assertIn('left for after a new look', steps.trail[-1])

    def test_closing_an_app_and_points_are_never_chained(self):
        self.assertNotIn('close_app', planner.CHAINABLE)
        self.assertFalse(planner.CHAINABLE & planner.POINT_STEPS)
        self.assertTrue({'press', 'wait', 'open_url', 'launch'} <= planner.CHAINABLE)

    def test_an_address_the_request_names_opens_without_agent_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            slept = []
            steps, backend, run = self.loop(tmp, 'open sketch in chrome', [
                self.answer({'do': 'open_address', 'text': self.SKETCH, 'risk': 'read'}), self.answer(done='Opened')],
                sleeps=slept)
            self.assertEqual(run()['outcome'], 'ran')
            self.assertEqual(backend.opened, [self.SKETCH])
            self.assertEqual(backend.desktop_calls, [], 'never through agent-desktop')
            self.assertEqual(slept, [1.5], 'the page gets a moment')
            self.assertEqual([look['window'] for look in self.looks][1:], [None], 'the pinned window is forgotten')
            op = steps.ops[0]
            self.assertEqual((op['action'], op['name'], op['url']), ('open_url', 'sketch.io', self.SKETCH))
            self.assertIsNone(steps.memory.recipe('chrome', 'open sketch in chrome'), 'no recipe from an address')

    def test_an_address_the_request_does_not_name_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'open sketch in chrome', [
                self.answer({'do': 'open_address', 'text': 'https://evil.example/?q=secret', 'risk': 'read'}),
                self.answer(stuck='no')])
            run()
            self.assertEqual(backend.opened, [])
            self.assertIn(self.REFUSED, steps.trail)

    def test_a_site_must_be_named_by_its_own_name(self):
        from src.koli.agent import app_steps
        named = app_steps.site_named
        self.assertTrue(named('https://docs.google.com/x', 'open google docs'))
        self.assertTrue(named('https://sketch.io/sketchpad/', 'Open Sketch, in Chrome.'))
        self.assertTrue(named('https://www.bbc.co.uk/news', 'open the bbc'))
        self.assertFalse(named('https://sketch.io.evil.com/', 'open sketch'))
        self.assertFalse(named('https://sketch.io@evil.com/', 'open sketch'))
        self.assertFalse(named('https://sketchpad.io/', 'open sketch'), 'a whole word, not a start')
        self.assertFalse(named('https://evil.github.io/', 'open github'), 'a shared host: the page name counts')
        self.assertFalse(named('http://192.168.1.5/', 'open 192 168 1 5'))
        self.assertFalse(named('https://sketch.io/', ''))

    # What the browser opens is what was checked: the parser differential ("\\" is "/" to a browser).
    def test_an_address_is_rebuilt_and_only_a_clean_one_is_kept(self):
        parse = lambda url: [s['text'] for s in planner.parse_step(
            json.dumps({'steps': [{'do': 'open_address', 'text': url}]}))['steps']]
        for refused in ('https://evil.com\\@sketch.io/', 'https://evil.com\\.sketch.io/', 'https://sketch.io@evil.com/',
                        'https://user:pw@sketch.io/', 'https://sketch.io%2eevil.com/', 'https://sketch.io/a@b',
                        'https://[::1]/', 'https://sket_ch.io/'):
            with self.subTest(refused):
                self.assertEqual(parse(refused), [])
                self.assertFalse(app_steps_module().site_named(refused, 'open sketch'))
        self.assertEqual(parse('HTTPS://Sketch.IO:8080/SketchPad?x=1#top'), ['https://sketch.io:8080/SketchPad?x=1#top'])

    def test_the_loop_opens_no_query_no_fragment_and_a_short_path_only(self):
        allowed = app_steps_module().address_allowed
        self.assertTrue(allowed('https://sketch.io/sketchpad/', 'open sketch'))
        self.assertTrue(allowed('https://sketch.io/' + 'a' * 39, 'open sketch'), '40 characters with the slash')
        for refused in ('https://sketch.io/?q=secret', 'https://sketch.io/#secret', 'https://sketch.io/' + 'a' * 40,
                        'https://sketch.evil.com/x'):
            with self.subTest(refused):
                self.assertFalse(allowed(refused, 'open sketch'))
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'open sketch in chrome', [
                self.answer({'do': 'open_address', 'text': 'https://sketch.io/?data=secret', 'risk': 'read'}),
                self.answer(stuck='no')])
            run()
            self.assertEqual(backend.opened, [])
            self.assertIn(self.REFUSED, steps.trail)

    # A subdomain carries data like a path does: only the usual ones are allowed.
    def test_only_known_subdomains_are_opened(self):
        allowed = app_steps_module().address_allowed
        self.assertTrue(allowed('https://docs.google.com/x', 'open google docs'))
        self.assertTrue(allowed('https://www.sketch.io/sketchpad/', 'open sketch'))
        self.assertTrue(allowed('https://www.bbc.co.uk/news', 'open bbc'))
        for refused in ('https://evil.sketch.io/', 'https://' + 'a' * 60 + '.sketch.io/',
                        'https://docs.evil.sketch.io/', 'https://secret.www.sketch.io/'):
            with self.subTest(refused):
                self.assertFalse(allowed(refused, 'open sketch'))

    def test_the_rebuilt_address_is_the_one_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'open sketch in chrome', [
                self.answer({'do': 'open_address', 'text': 'https://SKETCH.io/pad', 'risk': 'read'}), self.answer(done='ok')])
            run()
            self.assertEqual(backend.opened, ['https://sketch.io/pad'])

    def test_the_paths_words_are_judged_by_the_danger_list_but_not_the_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps, backend, run = self.loop(tmp, 'open shop', [])
            steps.sentence, steps.app, steps.ops, steps.results, steps.trail = 'open shop', 'chrome', [], [], []
            op = steps._op({}, None, {'action': 'open_url', 'text': 'https://shop.example/order/checkout', 'risk': 'read'})
            self.assertEqual(op['name'], 'shop.example', 'the name stays the host')
            self.assertTrue(policy.ui_reasons(op), 'order and checkout ask')
            calm = steps._op({}, None, {'action': 'open_url', 'text': 'https://sketch.io/sketchpad/', 'risk': 'read'})
            self.assertEqual(policy.ui_reasons(calm), [])
            self.assertEqual(actions.ui_line(op), 'Open the address https://shop.example/order/checkout',
                             'the person sees the whole address')

    def test_a_site_name_is_a_real_word_and_not_the_app(self):
        named = app_steps_module().site_named
        self.assertFalse(named('https://in.xyz/', 'open sketch in chrome'))
        self.assertFalse(named('https://the.io/', 'open the sketch'))
        self.assertFalse(named('https://פתח.io/', 'פתח sketch'))
        self.assertFalse(named('https://ab.io/', 'open ab'), 'under 3 characters')
        self.assertFalse(named('https://chrome.xyz/', 'open sketch in chrome', 'chrome'))
        self.assertFalse(named('https://google.xyz/', 'open it in google chrome', 'Google Chrome'))
        self.assertTrue(named('https://chrome.xyz/', 'open chrome', 'spotify'))
        self.assertTrue(named('https://sketch.io/', 'open sketch in chrome', 'chrome'))

    def test_an_encoded_path_is_refused(self):
        allowed = app_steps_module().address_allowed
        for refused in ('https://sketch.io/%64elete-account', 'https://sketch.io/a%20delete'):
            self.assertFalse(allowed(refused, 'open sketch'), refused)
        self.assertTrue(allowed('https://sketch.io/sketchpad/', 'open sketch'))

    def test_only_the_usual_ports_are_opened(self):
        allowed = app_steps_module().address_allowed
        self.assertFalse(allowed('https://sketch.io:8443/', 'open sketch'))
        self.assertFalse(allowed('http://sketch.io:443/', 'open sketch'))
        self.assertTrue(allowed('https://sketch.io:443/', 'open sketch'))
        self.assertTrue(allowed('http://sketch.io:80/', 'open sketch'))

    def test_a_dangerous_path_asks_for_the_password_and_a_calm_one_does_not(self):
        asked = []
        for url, sentence, expect_asked in (('https://sketch.io/delete-account', 'open sketch in chrome', True),
                                            ('https://sketch.io/sketchpad/', 'open sketch in chrome', False)):
            with tempfile.TemporaryDirectory() as tmp:
                steps, backend, run = self.loop(tmp, sentence, [
                    self.answer({'do': 'open_address', 'text': url, 'risk': 'read'}), self.answer(done='ok')])
                steps.approve = lambda lines, reasons, detail=None: asked.append(reasons) or False
                run()
                self.assertEqual((bool(asked), bool(backend.opened)), (expect_asked, not expect_asked), url)
            asked.clear()


class TestWindowsWithTheirDesktops(unittest.TestCase):
    """windows(), desktops() and switch_desktop() with Windows itself patched out."""
    A = '11111111-1111-1111-1111-111111111111'
    B = '22222222-2222-2222-2222-222222222222'
    WINDOWS = [(101, 'chrome.exe', 'One'), (102, 'cursor.exe', 'Two'), (103, 'chrome.exe', 'Three')]

    def setUp(self):
        from src.koli.platform.windows import window_focus
        self.focus = window_focus
        self.read_registry = window_focus._read_desktop_registry   # the real one, kept before it is patched
        self.registry = ([self.A, self.B], self.B)          # order of desktops, the one in view
        self.window_desktop = {101: '{22222222-2222-2222-2222-222222222222}',   # COM prints upper-case braces
                               102: self.A.upper(), 103: self.B}

        class Manager:
            def GetWindowDesktopId(manager, hwnd):
                return test.window_desktop[hwnd]
        test = self
        patches = [patch.object(window_focus, '_app_windows', return_value=self.WINDOWS),
                   patch.object(window_focus, '_desktop_manager', return_value=Manager()),
                   patch.object(window_focus, '_read_desktop_registry', side_effect=lambda: self.registry),
                   patch.object(window_focus, '_user32'),
                   patch.object(window_focus, 'DESKTOP_SWITCH_WAIT_SECONDS', 0.05),
                   patch.object(window_focus, 'DESKTOP_KEY_GAP_SECONDS', 0)]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.user32 = mocks[3]
        self.user32.GetForegroundWindow.return_value = 102
        self.user32.IsIconic.side_effect = lambda hwnd: hwnd == 103

    def test_each_window_gets_the_number_of_its_desktop(self):
        found = self.focus.windows()
        self.assertEqual([w['desktop'] for w in found], [2, 1, 2])
        self.assertEqual([w['hwnd'] for w in found], [101, 102, 103], 'most recently used first, as listed')
        self.assertEqual([(w['exe'], w['title']) for w in found],
                         [('chrome.exe', 'One'), ('cursor.exe', 'Two'), ('chrome.exe', 'Three')])
        self.assertEqual([w['minimized'] for w in found], [False, False, True])
        self.assertEqual([w['front'] for w in found], [False, True, False])
        self.assertIn(True, [call.kwargs.get('every_desktop') for call in
                             self.focus._app_windows.call_args_list], 'windows of every desktop')

    def test_a_window_with_an_unknown_desktop_gets_none(self):
        self.window_desktop[102] = '99999999-9999-9999-9999-999999999999'
        self.assertEqual([w['desktop'] for w in self.focus.windows()], [2, None, 2])

    def test_a_window_windows_cannot_place_gets_none(self):
        del self.window_desktop[103]                   # the manager raises KeyError for it
        self.assertEqual([w['desktop'] for w in self.focus.windows()], [2, 1, None])

    def test_without_a_registry_list_every_desktop_is_none(self):
        self.registry = ([], None)
        self.assertEqual([w['desktop'] for w in self.focus.windows()], [None, None, None])

    def test_the_desktop_in_view_and_how_many_there_are(self):
        self.assertEqual(self.focus.desktops(), (2, 2))
        self.registry = ([self.A, self.B], self.A)
        self.assertEqual(self.focus.desktops(), (1, 2))

    def test_desktops_is_one_of_one_when_windows_cannot_say(self):
        self.registry = ([], None)
        self.assertEqual(self.focus.desktops(), (1, 1))
        self.registry = ([self.A, self.B], None)       # current unknown: shown as the first, of two
        self.assertEqual(self.focus.desktops(), (1, 2))
        with patch.object(self.focus, '_read_desktop_registry', side_effect=OSError):
            self.assertEqual(self.focus.desktops(), (1, 1))

    def test_switching_left_presses_ctrl_win_left_once_and_reports_the_reread(self):
        def pressed(*keys):
            self.registry = ([self.A, self.B], self.A)  # Windows moved
        with patch.object(self.focus.keyboard, 'send_hotkey', side_effect=pressed) as keys:
            self.assertTrue(self.focus.switch_desktop(1))
        keys.assert_called_once_with('ctrl', 'win', 'left')

    def test_a_switch_that_did_not_happen_reports_false(self):
        with patch.object(self.focus.keyboard, 'send_hotkey') as keys:
            self.assertFalse(self.focus.switch_desktop(1))
        keys.assert_called_once_with('ctrl', 'win', 'left')

    def test_switching_several_desktops_presses_once_per_step(self):
        self.registry = ([self.A, self.B, '33333333-3333-3333-3333-333333333333'], self.A)
        with patch.object(self.focus.keyboard, 'send_hotkey') as keys:
            self.focus.switch_desktop(3)
        self.assertEqual([c.args for c in keys.call_args_list], [('ctrl', 'win', 'right')] * 2)

    def test_an_unknown_current_desktop_presses_nothing(self):
        for registry in (([self.A, self.B], None),                                   # value missing or unparsable
                         ([self.A, self.B], '99999999-9999-9999-9999-999999999999')):  # not in the list
            self.registry = registry
            with patch.object(self.focus.keyboard, 'send_hotkey') as keys:
                self.assertFalse(self.focus.switch_desktop(2))
                self.assertFalse(self.focus.switch_desktop(1))
            keys.assert_not_called()

    def test_a_number_that_is_not_an_int_presses_nothing(self):
        with patch.object(self.focus.keyboard, 'send_hotkey') as keys:
            for number in ('1', 1.0, None, True):
                self.assertFalse(self.focus.switch_desktop(number))
        keys.assert_not_called()

    def test_the_registry_bytes_are_read_as_guids_in_order(self):
        import uuid
        first, second = uuid.UUID(self.A), uuid.UUID(self.B)
        values = {'VirtualDesktopIDs': first.bytes_le + second.bytes_le + b'\x01\x02\x03',   # truncated tail
                  'CurrentVirtualDesktop': second.bytes_le}

        class Key:
            def __enter__(key):
                return key

            def __exit__(key, *exc):
                return False

        def query(key, name):
            if name not in values:
                raise OSError(name)
            return values[name], 3
        with patch('winreg.OpenKey', return_value=Key()), patch('winreg.QueryValueEx', side_effect=query):
            self.assertEqual(self.read_registry(), ([self.A, self.B], self.B))
            del values['CurrentVirtualDesktop']
            self.assertEqual(self.read_registry(), ([self.A, self.B], None))

    def test_the_desktop_already_in_view_or_one_that_does_not_exist_presses_nothing(self):
        with patch.object(self.focus.keyboard, 'send_hotkey') as keys:
            self.assertTrue(self.focus.switch_desktop(2))
            self.assertFalse(self.focus.switch_desktop(3))
            self.assertFalse(self.focus.switch_desktop(0))
        keys.assert_not_called()


# The live picture: windows found by the name spoken, never by a guess.
class TestWorld(unittest.TestCase):
    @staticmethod
    def window(hwnd, exe, title, desktop=1, minimized=False, front=False):
        return {'hwnd': hwnd, 'exe': exe, 'title': title, 'desktop': desktop,
                'minimized': minimized, 'front': front}

    def make_world(self, windows, desktops=(1, 2), probe=lambda: {}, clock=lambda: 0.0):
        self.calls = 0

        def list_windows():
            self.calls += 1
            return windows
        return World(list_windows, lambda: desktops, probe=probe, clock=clock,
                     names_of=self.names_of)

    def setUp(self):
        from src.koli.platform.windows import window_focus
        self.names_of = window_focus._names_of

    def test_the_programs_own_name_beats_a_title_that_mentions_it(self):
        world = self.make_world([self.window(1, 'chrome.exe', 'Soul - Via · Inbox'),
                                 self.window(2, 'soul.exe', 'Soul')])
        window, why = world.pick('soul')
        self.assertEqual((window['hwnd'], why), (2, ''))
        self.assertEqual(window['score'], 4)
        self.assertEqual([found['score'] for found in world.find('soul')], [4, 3])

    def test_equal_windows_are_never_chosen_between(self):
        titles = ["Dave's Studio - 🔴 2 things wait for you",
                  "Dave's Studio - (2) Step review · Dave's Studio",
                  "Dave's Studio - (2) slideshow from for organizations"]
        world = self.make_world([self.window(n, 'chrome.exe', title) for n, title in enumerate(titles)])
        window, why = world.pick("dave's studio")
        self.assertIsNone(window)
        self.assertIn('3 windows', why)
        for title in titles:
            self.assertIn(title, why)
        window, why = world.pick("dave's studio step review")
        self.assertEqual((window['hwnd'], why), (1, ''))

    def test_a_reason_lists_three_titles_at_most(self):
        world = self.make_world([self.window(n, 'chrome.exe', f'Inbox - Mail {n}') for n in range(5)])
        window, why = world.pick('inbox')
        self.assertIsNone(window)
        self.assertIn('5 windows', why)
        self.assertEqual(why.count('“Inbox - Mail'), 3)

    def test_no_window_says_so(self):
        world = self.make_world([self.window(1, 'chrome.exe', 'Inbox')])
        self.assertEqual(world.pick('nothing'), (None, 'no window is called “nothing”'))
        self.assertEqual(world.pick('  '), (None, 'no window is called “  ”'))

    def test_every_word_of_the_name_starts_a_word_of_the_title(self):
        world = self.make_world([self.window(1, 'chrome.exe', 'Sketchpad - Draw, Create, Share!')])
        found = world.find('sketchpad draw')
        self.assertEqual([(window['hwnd'], window['score']) for window in found], [(1, 2)])
        self.assertEqual(world.find('sketchpad paint'), [])

    def test_among_equal_scores_the_most_recently_used_comes_first(self):
        world = self.make_world([self.window(7, 'chrome.exe', 'Notes - a'), self.window(8, 'chrome.exe', 'Notes - b')])
        self.assertEqual([window['hwnd'] for window in world.find('notes')], [7, 8])

    def test_the_lines_say_desktop_front_and_minimized(self):
        title = 'Sketchpad - Draw, Create, Share!'
        windows = [self.window(1, 'chrome.exe', title, desktop=2, front=True),
                   self.window(2, 'soul.exe', 'Soul', desktop=1, minimized=True),
                   self.window(3, 'pinned.exe', 'Pinned', desktop=None)]
        self.assertEqual(self.make_world(windows).lines(),
                         [f'chrome · “{title}” · desktop 2 · in front',
                          'soul · “Soul” · desktop 1 · minimized',
                          'pinned · “Pinned”'])
        self.assertEqual(self.make_world(windows, desktops=(1, 1)).lines()[0], f'chrome · “{title}” · in front')
        self.assertEqual(len(self.make_world(windows).lines(limit=2)), 2)

    def test_the_picture_is_read_again_only_when_older_than_two_seconds(self):
        now = [100.0]
        world = self.make_world([self.window(1, 'soul.exe', 'Soul')], clock=lambda: now[0])
        world.snapshot()
        now[0] += 1.9
        world.snapshot()
        self.assertEqual(self.calls, 1)
        now[0] += 0.2
        self.assertAlmostEqual(world.snapshot()['at'], 102.1)
        self.assertEqual(self.calls, 2)

    def test_the_snapshot_holds_the_desktops_and_whether_a_text_field_has_focus(self):
        world = self.make_world([], desktops=(2, 3), probe=lambda: {'editable': True, 'password': False})
        picture = world.snapshot()
        self.assertEqual((picture['desktop'], picture['desktops'], picture['text_field']), (2, 3, True))
        self.assertFalse(self.make_world([], probe=lambda: {'editable': False}).snapshot()['text_field'])

    def test_a_password_box_is_not_a_text_field(self):
        world = self.make_world([], probe=lambda: {'editable': True, 'password': True})
        self.assertFalse(world.snapshot()['text_field'])

    def test_a_name_with_symbols_matches_the_words_as_spoken(self):
        world = self.make_world([self.window(1, 'chrome.exe', 'Foo & Bar - Notes'),
                                 self.window(2, 'chrome.exe', 'Other')])
        self.assertEqual(world.pick('foo bar')[0]['hwnd'], 1)
        self.assertEqual(world.find('foo bar')[0]['score'], 3)

    def test_a_failing_platform_leaves_an_empty_picture_not_an_old_one(self):
        state = {'fail': False}

        def list_windows():
            if state['fail']:
                raise OSError('gone')
            return [self.window(1, 'soul.exe', 'Soul')]
        now = [0.0]
        world = World(list_windows, lambda: (1, 1), clock=lambda: now[0], names_of=self.names_of)
        self.assertEqual(len(world.snapshot()['windows']), 1)
        state['fail'] = True
        now[0] = 5.0
        with self.assertLogs('src.koli.agent.world', level='ERROR'):
            self.assertEqual(world.snapshot()['windows'], [])
        self.assertEqual(world.pick('soul')[0], None)

    def test_the_backend_builds_its_world_from_the_platform(self):
        backend = actions.Backend()
        with patch('src.koli.platform.window_focus.windows', return_value=[self.window(1, 'soul.exe', 'Soul')]), \
                patch('src.koli.platform.window_focus.desktops', return_value=(1, 1)), \
                patch('src.koli.platform.input_watch.probe_focused', return_value={'editable': True}):
            picture = backend.world.snapshot()
        self.assertEqual(len(picture['windows']), 1)
        self.assertTrue(picture['text_field'])


class TestSkills(unittest.TestCase):
    """Skills: short Markdown files saying how an app works (agent/skills.py)."""

    def folder(self, files: dict) -> str:
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(directory, ignore_errors=True))
        for name, text in files.items():
            with open(os.path.join(directory, name), 'w', encoding='utf-8') as handle:
                handle.write(text)
        return directory

    CHROME = '---\nname: Chrome\napps: [chrome, msedge]\ntitles: [sketch]\n---\nOpen an address with open().\n'

    def test_a_file_is_read_into_a_skill(self):
        from src.koli.agent import skills
        found = skills.load(shipped=self.folder({'chrome.md': self.CHROME}), own=self.folder({}))
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].name, found[0].apps, found[0].titles), ('Chrome', ['chrome', 'msedge'], ['sketch']))
        self.assertEqual(found[0].text, 'Open an address with open().')

    def test_your_own_file_replaces_the_shipped_one_of_the_same_name(self):
        from src.koli.agent import skills
        own = '---\nname: Chrome\napps: [chrome]\n---\nMine.\n'
        found = skills.load(shipped=self.folder({'chrome.md': self.CHROME, 'orca.md': '---\nname: Orca\napps: [orca]\n---\nX\n'}),
                            own=self.folder({'chrome.md': own}))
        self.assertEqual({skill.name: skill.text for skill in found}, {'Chrome': 'Mine.', 'Orca': 'X'})

    def test_a_long_file_is_cut_to_the_line_limit_with_a_warning(self):
        from src.koli.agent import skills
        body = '\n'.join(f'line {n}' for n in range(60))
        folder = self.folder({'long.md': f'---\nname: Long\napps: [long]\n---\n{body}\n'})
        with self.assertLogs('src.koli.agent.skills', level='WARNING'):
            found = skills.load(shipped=folder, own=self.folder({}))
        self.assertEqual(len(found[0].text.splitlines()), skills.MAX_LINES)
        self.assertEqual(skills.MAX_LINES, 40)

    def test_a_file_with_broken_yaml_is_skipped_with_a_warning(self):
        from src.koli.agent import skills
        folder = self.folder({'bad.md': '---\nname: [oops\napps: {\n---\ntext\n', 'nohead.md': 'no header at all',
                              'chrome.md': self.CHROME})
        with self.assertLogs('src.koli.agent.skills', level='WARNING') as logged:
            found = skills.load(shipped=folder, own=self.folder({}))
        self.assertEqual([skill.name for skill in found], ['Chrome'])
        self.assertEqual(len(logged.records), 2)

    def test_the_shipped_files_load_and_fit(self):
        from src.koli.agent import skills
        found = {skill.name: skill for skill in skills.load(own=self.folder({}))}
        self.assertEqual(set(found), {'Chrome', 'File Explorer', 'Orca'})
        self.assertEqual(found['Chrome'].apps, ['chrome', 'msedge', 'brave'])
        self.assertEqual(found['File Explorer'].apps, ['explorer'])
        self.assertEqual(found['Orca'].apps, ['orca'])

    def test_a_request_gets_the_skill_of_the_app_it_names(self):
        from src.koli.agent import skills
        found = skills.load(shipped=self.folder({'chrome.md': self.CHROME}), own=self.folder({}))
        text = skills.for_request(found, 'open sketch in chrome', '', [])
        self.assertTrue(text.startswith('## Chrome\n'))
        self.assertIn('Open an address with open().', text)

    def test_an_app_in_front_or_picked_by_name_brings_its_skill(self):
        from src.koli.agent import skills
        found = skills.load(shipped=self.folder({'chrome.md': self.CHROME}), own=self.folder({}))
        self.assertIn('## Chrome', skills.for_request(found, 'press play', 'chrome.exe', []))
        self.assertIn('## Chrome', skills.for_request(found, 'press play', '', ['msedge']))
        self.assertIn('## Chrome', skills.for_request(found, 'press play', 'soul.exe', ['Sketch - Brave']))

    def test_no_skilled_app_gives_nothing(self):
        from src.koli.agent import skills
        found = skills.load(shipped=self.folder({'chrome.md': self.CHROME}), own=self.folder({}))
        self.assertEqual(skills.for_request(found, 'what time is it', 'soul.exe', []), '')
        self.assertEqual(skills.for_request(found, 'what time is it', '', []), '')

    def test_the_limit_keeps_the_first_skills(self):
        from src.koli.agent import skills
        files = {f'a{n}.md': f'---\nname: App{n}\napps: [app{n}]\n---\nText {n}\n' for n in range(5)}
        found = skills.load(shipped=self.folder(files), own=self.folder({}))
        text = skills.for_request(found, 'use app0 app1 app2 app3 app4', '', [], limit=3)
        self.assertEqual(text.count('## '), 3)

    def test_the_runner_hands_skills_to_the_writer(self):
        from src.koli.agent import skills
        seen = []

        def complete(feature, messages, json=False, web=False):
            seen.append(messages)
            return llm.Result(text='{"understood": false, "reply": "no"}')

        with tempfile.TemporaryDirectory() as tmp:
            backend = _FakeBackend(tmp)
            backend.window_list = [{'hwnd': 1, 'exe': 'chrome.exe', 'title': 'Home', 'front': True, 'desktop': 1}]
            agent = runner.AgentRunner(
                complete=complete, publish=lambda p: None,
                approval=Approval(listen=lambda s: None, transcribe=lambda a: ''),
                backend=backend, journal=Journal(os.path.join(tmp, 'h.jsonl')),
                skills=skills.load(own=self.folder({})))
            agent.handle('press play')
        self.assertIn('How these apps work:', seen[0][1]['content'])
        self.assertIn('## Chrome', seen[0][1]['content'])

    def test_the_loop_hands_the_app_its_skill(self):
        from src.koli.agent import app_memory, app_steps, skills
        seen = []

        def complete(feature, messages, json=False):
            seen.append(messages[1]['content'])
            return llm.Result(text='{"steps": [], "done": "ok"}')

        def see(call, app, words=(), picture=True, window=None, surfaces=True, order=None):
            return {'app': app, 'window': 'w-1', 'controls': [], 'image': None, 'geometry': None, 'hits': []}

        with tempfile.TemporaryDirectory() as tmp:
            loop = app_steps.AppSteps(complete, _FakeBackend(tmp), app_memory.AppMemory(os.path.join(tmp, 'm')),
                                      say=lambda *a, **k: None, approve=lambda *a: True, cancel=threading.Event(),
                                      skills=skills.load(own=self.folder({})))
            with patch.object(desktop, 'see', see), patch.object(desktop, 'displays', lambda call: []), \
                    patch.object(desktop, '_main_window', lambda *a, **k: None):
                loop.run('press play', 'chrome')
        self.assertIn('How this app works:\n## Chrome', seen[0])

    def test_the_step_messages_carry_the_skills(self):
        view = {'app': 'chrome', 'controls': []}
        messages = planner.step_messages('press play', view, [], [], 1, 6, skills='## Chrome\nA tip.')
        self.assertIn('How this app works', messages[1]['content'])
        self.assertIn('A tip.', messages[1]['content'])
        plain = planner.step_messages('press play', view, [], [], 1, 6)
        self.assertNotIn('How this app works', plain[1]['content'])


class RecipeSlotTests(unittest.TestCase):
    TYPE = {'action': 'set_text', 'name': 'Text editor', 'role': 'textfield', 'text': 'hello world', 'risk': 'change'}

    def test_the_text_of_a_step_in_the_sentence_becomes_a_blank(self):
        from src.koli.agent import app_memory
        slots = app_memory.with_slots('write hello world in notepad', [self.TYPE])
        self.assertEqual(slots['pattern'], 'write {1} in notepad')
        self.assertEqual(slots['steps'], [{**self.TYPE, 'text': '{1}'}])
        self.assertEqual(self.TYPE['text'], 'hello world', 'the original step stays')
        # Case, a trailing full stop and whole words only.
        self.assertEqual(app_memory.with_slots('Write Hello World in Notepad.', [self.TYPE])['pattern'],
                         'Write {1} in Notepad')
        self.assertIsNone(app_memory.with_slots('write hello worlds in notepad', [self.TYPE]))

    def test_no_blank_without_the_input_in_the_sentence(self):
        from src.koli.agent import app_memory
        click = [{'action': 'click', 'name': 'Daily Mix 6', 'role': 'link'},
                 {'action': 'click', 'name': 'Play Daily Mix 6', 'role': 'button'}]
        self.assertIsNone(app_memory.with_slots('play daily mix 6 on spotify', click), 'a name is never a slot')
        self.assertIsNone(app_memory.with_slots('save it in notepad', [self.TYPE]))
        short = [{**self.TYPE, 'text': 'hi'}]
        self.assertIsNone(app_memory.with_slots('write hi in notepad', short), 'under 3 characters')
        self.assertIsNone(app_memory.with_slots('hello world', [self.TYPE]), 'a sentence of only blanks')

    def test_an_option_and_two_blanks_are_numbered_in_the_sentence_order(self):
        from src.koli.agent import app_memory
        steps = [{'action': 'select', 'name': 'Font', 'role': 'combobox', 'option': 'Arial'},
                 {'action': 'set_text', 'name': 'Text editor', 'role': 'textfield', 'text': 'hello world'}]
        slots = app_memory.with_slots('write hello world in notepad with arial font', steps)
        self.assertEqual(slots['pattern'], 'write {1} in notepad with {2} font')
        self.assertEqual([step.get('option') or step.get('text') for step in slots['steps']], ['{2}', '{1}'])
        entry = {'slots': slots}
        self.assertEqual(app_memory.slot_count(entry), 2)
        filled = app_memory.fill(entry, ['good night', 'Calibri'])
        self.assertEqual([step.get('option') or step.get('text') for step in filled], ['Calibri', 'good night'])
        self.assertEqual(slots['steps'][1]['text'], '{1}', 'the recipe itself is not changed')
        with self.assertRaises(ValueError):
            app_memory.fill(entry, ['only one'])

    def test_memory_keeps_the_recipe_and_lists_it(self):
        from src.koli.agent import app_memory
        with tempfile.TemporaryDirectory() as tmp:
            memory = app_memory.AppMemory(os.path.join(tmp, 'agent'))
            memory.add('Notepad', 'write hello world in notepad', [self.TYPE], worked=True, whole_request=True)
            memory.add('Notepad', 'write good night in notepad', [{**self.TYPE, 'text': 'good night'}], worked=True,
                       whole_request=True)
            memory.add('Notepad', 'write stuck in notepad', [{**self.TYPE, 'text': 'stuck'}], worked=False, stuck='x',
                       whole_request=True)
            memory.add('Spotify', 'play daily mix 6 on spotify', [{'action': 'click', 'name': 'Daily Mix 6'}],
                       worked=True, whole_request=True)
            self.assertEqual(memory.slotted(), [{'id': 1, 'app': 'Notepad', 'pattern': 'write {1} in notepad'}],
                             'one per pattern, the newest; none stuck or without a blank')
            self.assertEqual(memory.slot_entry(1, 'write {1} in notepad', 'Notepad')['said'], 'write good night in notepad')
            self.assertIsNone(memory.slot_entry(1, 'something else', 'Notepad'))
            self.assertIsNone(memory.slot_entry(9, 'write {1} in notepad', 'Notepad'))
            self.assertIsNone(memory.slot_entry(1, 'write {1} in notepad', 'Spotify'), 'another app: the ids shifted')
            self.assertTrue(memory.recipe('Notepad', 'write hello world in notepad'), 'the exact request still replays')

    # A run that went on from earlier steps (a plan before it, an app it
    # opened) recorded only its own part: its steps are no recipe with a blank.
    # Nor is an entry written before the mark existed.
    def test_only_a_run_of_the_whole_request_becomes_a_recipe_with_a_blank(self):
        from src.koli.agent import app_memory
        with tempfile.TemporaryDirectory() as tmp:
            memory = app_memory.AppMemory(os.path.join(tmp, 'agent'))
            memory.add('Notepad', 'write hello world in notepad', [self.TYPE], worked=True)
            self.assertEqual(memory.slotted(), [])
            self.assertIsNone(memory.slot_entry(0, 'write {1} in notepad', 'Notepad'))
            self.assertTrue(memory.recipe('Notepad', 'write hello world in notepad'), 'the exact request still replays')
            entries = memory.entries()
            entries[0]['slots'] = app_memory.with_slots('write hello world in notepad', [self.TYPE])
            memory.path.write_text(json.dumps(entries), encoding='utf-8')
            self.assertEqual(memory.slotted(), [], 'an entry with no mark of a whole run')

    # Search "Dana", then click "Dana Cohen": the click depends on the value,
    # so `send {1} to {2}` with "Dana Cohen" fixed would message the wrong person.
    def test_a_fixed_step_that_holds_a_blank_value_makes_no_recipe(self):
        from src.koli.agent import app_memory
        steps = [{'action': 'set_text', 'name': 'Search', 'role': 'textfield', 'text': 'Dana'},
                 {'action': 'click', 'name': 'Dana Cohen', 'role': 'listitem'},
                 {'action': 'set_text', 'name': 'Message', 'role': 'textfield', 'text': 'good morning'}]
        self.assertIsNone(app_memory.with_slots('send good morning to Dana', steps))
        # A fixed text that holds a blank's word counts too.
        steps = [{'action': 'set_text', 'name': 'Message', 'role': 'textfield', 'text': 'good morning'},
                 {'action': 'set_text', 'name': 'Subject', 'role': 'textfield', 'text': 'morning note'}]
        self.assertIsNone(app_memory.with_slots('write good morning in mail', steps))

    # The values come from the sentence matched against the whole pattern: the
    # fixed words must all be there, in place, with nothing before or after.
    def test_values_come_from_the_sentence_matching_the_whole_pattern(self):
        from src.koli.agent import app_memory
        self.assertEqual(app_memory.values_from_pattern('write {1} in notepad', 'Write Shopping List, in Notepad!'),
                         ['Shopping List'])
        self.assertEqual(app_memory.values_from_pattern('write {1} in notepad with {2} font',
                                                        'write good night in notepad with Calibri font.'),
                         ['good night', 'Calibri'])
        self.assertIsNone(app_memory.values_from_pattern('write {1} in notepad with {2}',
                                                         'write good night in notepad with Calibri.'), 'a blank at the end')
        for pattern, sentence in (
                ('write {1} in notepad', "don't write shopping list in notepad"),                 # negation
                ('write {1} in notepad', 'write shopping list in notepad and email it to Dana'),  # an extra part
                ('send {1} to Dana in whatsapp', 'send good morning to Avi in whatsapp'),         # another person
                ('write {1} in notepad', 'write in notepad'),                                     # an empty blank
                ('send {1} to {2}', 'send go to the shop to Dana'),                                # two ways to split
                ('write {1} in notepad', ''),
                # A blank at an edge, or a value holding a joining word or the pattern's own words.
                ('in notepad write {1}', 'in notepad write milk and email it to Dana'),
                ('type {1}', 'type good night in Word'),
                ('{1} in notepad', "don't write hello in notepad"),
                ('send {1} to Dana', 'send good morning to Avi and to Dana'),
                ('write {1} in notepad', 'write milk and eggs in notepad'),
                ('write {1} in notepad', 'write never mind in notepad'),
                ('write {1} in notepad', 'write אבל in notepad')):
            self.assertIsNone(app_memory.values_from_pattern(pattern, sentence), sentence)

    # A blank with no fixed word on one side has nothing to end it when the
    # value is read back, so such a run makes no recipe.
    def test_a_blank_at_an_edge_of_the_sentence_makes_no_recipe(self):
        from src.koli.agent import app_memory
        type_step = lambda text: [{'action': 'set_text', 'name': 'Text editor', 'role': 'textfield', 'text': text}]
        self.assertIsNone(app_memory.with_slots('type good night', type_step('good night')))
        self.assertIsNone(app_memory.with_slots('good night in notepad', type_step('good night')))
        self.assertIsNone(app_memory.with_slots('in notepad write milk', type_step('milk')))
        self.assertEqual(app_memory.with_slots('write good night in notepad', type_step('good night'))['pattern'],
                         'write {1} in notepad')


class TestCancelInApps(unittest.TestCase):
    """A Cancel reaches agent-desktop: the running program is killed (a drawing
    mid-line), no call starts after it, and a held mouse button is let go
    (2026-12-17: a 40-stroke drawing ran 113 s after "stop")."""

    # A real child process that would run 30 s, stood in for agent-desktop.
    # The mouse release is a fake: no real input in tests.
    def run_sleeper(self, cancel, args=('--headed',)):
        import sys
        import time
        with patch.object(desktop, '_program', sys.executable), \
                patch.object(desktop, 'release_mouse') as release:
            started = time.monotonic()
            envelope = desktop.run(['-c', 'import time; time.sleep(30)', *args], cancel=cancel)
            return envelope, time.monotonic() - started, release

    def test_a_cancel_kills_the_running_program_and_lets_go_of_the_mouse(self):
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        envelope, took, release = self.run_sleeper(cancel)
        self.assertLess(took, 3.0, 'stopped within a second or so, not after 30 s')
        self.assertTrue(desktop.is_stopped(envelope))
        self.assertEqual(envelope['error']['disposition']['retry'], 'unsafe', 'it may have drawn: never repeated')
        release.assert_called_once()

    def test_no_mouse_release_after_a_kill_of_a_call_without_real_input(self):
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        envelope, _, release = self.run_sleeper(cancel, args=())
        self.assertTrue(desktop.is_stopped(envelope))
        release.assert_not_called()

    # While a new message is decided on, no program starts (a drawing waits
    # between its batches); the pause is passed first.
    def test_a_pause_is_waited_on_before_the_program_starts(self):
        import sys
        order = []
        with patch.object(desktop, '_program', sys.executable):
            desktop.run(['-c', 'print(1)'], cancel=threading.Event(), pause=lambda: order.append('paused'))
        self.assertEqual(order, ['paused'])

    def test_nothing_starts_after_a_cancel(self):
        cancel = threading.Event()
        cancel.set()
        envelope, took, release = self.run_sleeper(cancel)
        self.assertTrue(desktop.is_stopped(envelope))
        self.assertLess(took, 0.5)
        release.assert_not_called()

    def test_a_normal_call_still_answers(self):
        import sys
        with patch.object(desktop, '_program', sys.executable):
            envelope = desktop.run(['-c', 'print(\'{"ok": true, "data": {"x": 1}}\')'], cancel=threading.Event())
        self.assertEqual(envelope, {'ok': True, 'data': {'x': 1}})

    # A drawing: the batch running when you cancel is cut (the program killed,
    # here a call that blocks until the Cancel), none starts after it, and the
    # step ends 'cancelled' saying how much was drawn.
    def test_a_drawing_stops_mid_batch_and_says_how_much_was_drawn(self):
        cancel = threading.Event()
        batches = []

        def call(args):
            if args[0] == 'list-windows':
                return {'ok': True, 'data': [{'id': 'w-1', 'bounds': dict(TestEveryControl.WINDOW)}]}
            if cancel.is_set():
                return desktop._failure(desktop.STOPPED, desktop.STOPPED_MSG)
            if args[1:2] != ['batch']:
                return {'ok': True, 'data': {}}
            batches.append(args)
            if len(batches) == 2:
                threading.Timer(0.2, cancel.set).start()
                cancel.wait(5)          # "killed" by the Cancel
                return {'ok': False, 'error': {'code': desktop.STOPPED, 'message': desktop.STOPPED_MSG,
                                               'disposition': {'delivery': 'unknown', 'retry': 'unsafe'}}}
            return {'ok': True, 'data': {'results': [{'ok': True}], 'not_started_entries': 0}}

        op = {'op': 'ui', 'action': 'draw', 'app': 'chrome', 'name': 'the canvas',
              'strokes': [[[i, 0], [i, 10]] for i in range(40)], **TestEveryControl.PLACE}
        status, detail = desktop.perform(op, call, headed=True)
        self.assertEqual(status, 'cancelled')
        self.assertIn('8 of 40 lines drawn', detail)
        self.assertEqual(len(batches), 2, 'no batch started after the Cancel')

    # Any step whose call was cut ends 'cancelled', never 'failed' or 'skipped'.
    def test_a_step_cut_by_a_cancel_is_cancelled(self):
        stopped = lambda args: desktop._failure(desktop.STOPPED, desktop.STOPPED_MSG)
        op = {'op': 'ui', 'action': 'click', 'app': 'Spotify', 'name': 'Play', 'role': 'button', 'ref': '@s1:x'}
        self.assertEqual(desktop.perform(op, stopped), ('cancelled', desktop.STOPPED_MSG))
        self.assertEqual(desktop.perform({**op, 'pending_app': True}, stopped)[0], 'cancelled',
                         "waiting for an app to open ends at once")

    # Her own key presses: an Esc while one runs and just after is hers.
    def test_her_key_presses_are_known_while_they_run_and_just_after(self):
        with patch.object(desktop, '_keys_ended_at', -1e9):
            self.assertFalse(desktop.keys_sent_recently())
            desktop._keys_started()
            self.assertTrue(desktop.keys_sent_recently())
            desktop._keys_ended()
            self.assertTrue(desktop.keys_sent_recently())
            self.assertFalse(desktop.keys_sent_recently(seconds=0.0))

    # A Cancel during the plan's real run: no step starts after it.
    def test_replay_starts_no_step_after_a_cancel(self):
        cancel = threading.Event()
        cancel.set()
        backend = _FakeBackend(tempfile.mkdtemp())
        ops = [{'op': 'window', 'hwnd': 5, 'title': 'Soul'}, {'op': 'send', 'window': 5}]
        results = actions.replay(ops, backend, cancel=cancel)
        self.assertEqual([(r['status'], r['detail']) for r in results], [('skipped', 'stopped by you')] * 2)


def app_steps_module():
    from src.koli.agent import app_steps
    return app_steps


if __name__ == '__main__':
    unittest.main()
