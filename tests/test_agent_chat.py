# tests/test_agent_chat.py
# The conversation with the agent: what opens it, what it shows, when it closes,
# and that "open download folder" runs "open downloads" (2026-11-06).

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from koli.agent.chat import ChatSession  # noqa: E402


class FakeTimer:
    made = []

    def __init__(self, seconds, fn):
        self.seconds, self.fn, self.cancelled, self.daemon = seconds, fn, False, False
        FakeTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.fn()


def session(seconds=20):
    events = []
    FakeTimer.made = []
    return ChatSession(publish=events.append, silence_seconds=lambda: seconds, timer=FakeTimer), events


def live_timer():
    return next(t for t in reversed(FakeTimer.made) if not t.cancelled)


class SessionTests(unittest.TestCase):
    def test_it_opens_once_and_starts_empty(self):
        chat, events = session()
        chat.open('test')
        chat.you('music')
        chat.open('again')
        self.assertEqual([e['event'] for e in events], ['open', 'turn'])
        chat.close()
        chat.open('new one')
        self.assertEqual(chat.turns, [], 'a new conversation starts empty')

    def test_turns_are_shown_while_open_only(self):
        chat, events = session()
        chat.you('nobody hears this')
        self.assertEqual(events, [])
        chat.open()
        chat.you('open downloads')
        chat.koli('Done: open downloads', 'done')
        self.assertEqual([(t['who'], t['text'], t['kind']) for t in chat.turns],
                         [('you', 'open downloads', ''), ('koli', 'Done: open downloads', 'done')])

    def test_quiet_closes_it(self):
        chat, events = session(seconds=30)
        chat.open()
        self.assertEqual(live_timer().seconds, 30)
        live_timer().fire()
        self.assertFalse(chat.is_open())
        self.assertEqual(events[-1]['event'], 'close')
        self.assertEqual(events[-1]['why'], 'quiet')

    def test_each_turn_restarts_the_quiet(self):
        chat, _ = session()
        chat.open()
        first = live_timer()
        chat.you('next song')
        self.assertTrue(first.cancelled)
        self.assertIsNot(live_timer(), first)

    def test_the_quiet_waits_while_the_ai_works_and_asks(self):
        chat, events = session()
        chat.open()
        chat.on_agent({'phase': 'thinking', 'text': 'Thinking…'})
        self.assertEqual(chat.state, 'working')
        self.assertTrue(all(t.cancelled for t in FakeTimer.made), 'no clock while it works')
        chat.on_agent({'phase': 'ask', 'text': "Only today's pictures?", 'needs': 'voice'})
        self.assertTrue(all(t.cancelled for t in FakeTimer.made), 'nor while it waits for your answer')
        chat.on_agent({'phase': 'done', 'text': 'Moved 3 pictures', 'lines': ['Move a.jpg']})
        chat.listening()
        self.assertTrue(chat.is_open())
        self.assertEqual(chat.turns[-1]['lines'], ['Move a.jpg'])
        live_timer().fire()
        self.assertFalse(chat.is_open())

    # The speed a request ran at rides on its finished turn for the page's small label.
    def test_a_finished_turn_carries_the_speed(self):
        chat, _ = session()
        chat.open()
        chat.on_agent({'phase': 'done', 'text': 'Done', 'speed': 'plan'})
        self.assertEqual(chat.turns[-1]['speed'], 'plan')

    def test_an_old_timer_never_closes_a_new_conversation(self):
        chat, _ = session()
        chat.open()
        old = live_timer()
        chat.close()
        chat.open()
        old.cancelled = False
        old.fire()
        self.assertTrue(chat.is_open())

    def test_agent_events_outside_a_conversation_stay_in_the_bubble(self):
        chat, events = session()
        chat.on_agent({'phase': 'done', 'text': 'x'})
        self.assertEqual(events, [])

    def test_a_silence_setting_that_makes_no_sense_uses_the_default(self):
        chat, _ = session(seconds='soon')
        chat.open()
        self.assertEqual(live_timer().seconds, 20)
        chat2, _ = session(seconds=1)
        chat2.open()
        self.assertEqual(live_timer().seconds, 5, 'never shorter than 5 s')


class StopTests(unittest.TestCase):
    def test_saying_only_stop_ends_it(self):
        from koli.agent.chat import is_stop
        for said in ('Abort, abort, stop the task', 'stop', 'cancel that', "that's all", "that's all, thanks",
                     'never mind', 'please stop now', 'עצור', 'די', 'תפסיק את זה'):
            self.assertTrue(is_stop(said), said)

    def test_a_command_with_stop_in_it_is_still_a_command(self):
        from koli.agent.chat import is_stop
        for said in ('Stop the music', 'stop playing music', 'open downloads', 'thank you', 'close the browser tab',
                     'wait for the page to load', 'hold on to the file', 'cancel my meeting', 'stop the timer',
                     'רגע אחד תפתחי את כרום', 'תעצרי את המוזיקה'):
            self.assertFalse(is_stop(said), said)

    # "Viaset, stop doing that" waited behind a drawing for 113 s (2026-12-17).
    def test_a_stop_phrase_in_any_words_stops(self):
        from koli.agent.chat import is_stop
        for said in ('stop doing that', 'Stop it.', 'stop that please', "stop what you're doing", 'hold on',
                     'wait', 'Wait a second!', 'enough', "that's enough", 'never mind', 'forget it',
                     'עצור', 'תעצרי', 'די', 'מספיק', 'חכי', 'בטל', 'די כבר'):
            self.assertTrue(is_stop(said), said)

    # The wake word left on the message (not stripped) doesn't hide the stop.
    def test_the_wake_word_around_a_stop_is_ignored(self):
        from koli.agent.chat import is_stop
        self.assertFalse(is_stop('Viaset, stop doing that'))
        self.assertTrue(is_stop('Viaset, stop doing that', ignore=['Viaset']))
        self.assertFalse(is_stop('Viaset, stop the music', ignore=['Viaset']))

    def test_the_music_goes_down_while_it_is_open(self):
        changes = []
        chat = ChatSession(publish=lambda p: None, timer=FakeTimer, on_change=changes.append)
        chat.open()
        chat.open()
        chat.close()
        chat.close()
        self.assertEqual(changes, [True, False])

    def test_a_failing_music_step_never_stops_the_conversation(self):
        def broken(is_open):
            raise RuntimeError('no audio device')
        chat = ChatSession(publish=lambda p: None, timer=FakeTimer, on_change=broken)
        chat.open()
        self.assertTrue(chat.is_open())


class MatchTests(unittest.TestCase):
    def _manager(self, *triggers):
        from koli.voice_commands import VoiceCommandManager
        manager = VoiceCommandManager.__new__(VoiceCommandManager)
        manager.logger = mock.Mock()
        manager.enabled = True
        manager.open_apps_by_name = False
        manager.commands = [{'trigger': t, 'hotkey': 'x'} for t in triggers]
        manager._reload_if_changed = lambda: None
        return manager

    def test_a_plural_or_a_missing_s_still_runs_the_command(self):
        manager = self._manager('open downloads')
        for said in ('open download folder', 'Open download folder.', 'open downloads', 'please open downloads now'):
            self.assertEqual((manager.match_command(said) or {}).get('trigger'), 'open downloads', said)

    def test_words_must_still_come_in_a_row(self):
        manager = self._manager('open downloads')
        for said in ('open the downloads folder', 'download and open', 'opened downloads'):
            self.assertIsNone(manager.match_command(said), said)

    def test_short_words_and_double_s_are_left_alone(self):
        from koli.voice_commands import phrase_in
        self.assertFalse(phrase_in('bus', 'bu stop'))
        self.assertFalse(phrase_in('press enter', 'pres enter'))
        self.assertTrue(phrase_in('next song', 'next songs'))


class PipelineTests(unittest.TestCase):
    def _sm(self, agent_enabled=True):
        from koli.state_manager import StateManager
        sm = StateManager.__new__(StateManager)
        sm.logger = mock.Mock()
        sm.config_manager = mock.Mock()
        sm.config_manager.get_logging_config.return_value = {}
        sm.config_manager.get_path.side_effect = lambda path, default=None: default
        manager = MatchTests._manager(self, 'open downloads', 'music')
        manager.execute_command = mock.Mock()
        sm.voice_command_manager = manager
        sm.agent = mock.Mock(busy=False)
        sm.agent.handle.side_effect = lambda text, fresh=True: sm.agent_chat.on_agent(
            {'phase': 'done', 'text': f'Did: {text}'})
        sm._agent_enabled = lambda: agent_enabled
        self.events = []
        sm.agent_chat = ChatSession(publish=self.events.append, timer=FakeTimer)
        return sm

    def test_a_fixed_command_in_the_conversation_says_it_ran(self):
        sm = self._sm()
        sm.agent_chat.open()
        self.assertTrue(sm._handle_command_transcription('open download folder', source='personal'))
        self.assertEqual(sm.agent_chat.turns[-1]['text'], 'Done: open downloads')

    def test_anything_else_goes_to_the_ai_and_the_conversation_listens_after(self):
        sm = self._sm()
        sm.agent_chat.open()
        sm._handle_command_transcription('make a folder called Invoices', source='personal')
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        sm.agent.handle.assert_called_once_with('make a folder called Invoices', fresh=False)
        self.assertEqual(sm.agent_chat.turns[-1]['text'], 'Did: make a folder called Invoices')
        self.assertEqual(sm.agent_chat.state, 'listening')

    def test_the_ai_taking_a_first_command_opens_the_conversation(self):
        sm = self._sm()
        sm._handle_command_transcription('make a folder called Invoices', source='personal')
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertTrue(sm.agent_chat.is_open())
        self.assertEqual([t['who'] for t in sm.agent_chat.turns], ['you', 'koli'])

    def test_a_miss_with_the_ai_off_says_so(self):
        sm = self._sm(agent_enabled=False)
        sm.agent_chat.open()
        self.assertFalse(sm._handle_command_transcription('do something clever', source='personal'))
        self.assertIn('AI actions are off', sm.agent_chat.turns[-1]['text'])

    def test_stop_in_the_conversation_ends_it_and_stops_the_ai(self):
        sm = self._sm()
        sm.agent.busy = True
        sm.agent_chat.open()
        self.assertTrue(sm._handle_command_transcription('Abort, abort, stop the task', source='personal'))
        sm.agent.handle.assert_not_called()
        sm.agent.cancel.assert_called_once()
        self.assertFalse(sm.agent_chat.is_open())
        self.assertEqual(sm.agent_chat.turns[-1]['text'], 'Stopped.')

    def test_stop_outside_the_conversation_is_an_ordinary_command(self):
        sm = self._sm()
        sm._handle_command_transcription('stop', source='personal')
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        sm.agent.handle.assert_called_once_with('stop', fresh=False)

    def test_the_music_control_lowers_to_your_level_and_never_pauses(self):
        sm = self._sm()
        sm.config_manager.config = {'audio': {'lower_volume': {'enabled': True, 'level': 10}, 'pause_media_on_record': True}}
        control = mock.Mock()
        sm.__dict__['_chat_media'] = control
        sm._chat_music(True)
        control.on_recording_start.assert_called_once_with({'lower_volume': {'enabled': True, 'level': 10}})
        sm._chat_music(False)
        control.on_recording_end.assert_called_once()

    def test_closing_stops_what_the_ai_is_doing(self):
        sm = self._sm()
        sm.agent.busy = True
        sm.agent_chat.open()
        sm.close_agent_chat()
        sm.agent.cancel.assert_called_once()
        self.assertFalse(sm.agent_chat.is_open())

    def test_said_after_anything_else_opens_it_and_shows_what_you_said(self):
        from tests.test_wake_word import WakeCommandStateManagerTests
        case = WakeCommandStateManagerTests()
        sm = case._sm(heard='open download folder', commands=[{'trigger': 'open downloads', 'run': 'x'}])
        sm._wake_listener.personal.return_value = True
        sm.agent_chat = ChatSession(publish=lambda p: None, timer=FakeTimer)
        sm.run_wake_command(audio=[0.0], only_media=False, report_miss=False, chat=True)
        self.assertTrue(sm.agent_chat.is_open())
        self.assertEqual([t['text'] for t in sm.agent_chat.turns], ['open download folder', 'Done: open downloads'])


# ── Talking while she works (agent/inbox.py) ─────────────────────────────────

class FakeRunner:
    """A request that runs until it is cancelled (once `may_stop` is set) or
    `finish` is set; counts how many run at once."""

    def __init__(self, changes=False, obeys_cancel=True):
        self._cancel = threading.Event()
        self.may_stop = threading.Event()
        self.may_stop.set()
        self.finish = threading.Event()
        self.begin = threading.Event()        # handle waits for it before anything
        self.begin.set()
        self.changes = changes
        self.obeys_cancel = obeys_cancel
        self.started, self.inside, self.most_inside, self.cancels = [], 0, 0, 0
        self._lock = threading.Lock()
        self.busy = False

    def cancel(self):
        self.cancels += 1
        self._cancel.set()

    def clear_cancel(self):
        self._cancel.clear()

    def changed_anything(self):
        return self.changes

    def handle(self, request, fresh=True):
        from koli.agent.runner import CANCELLED, RAN
        self.begin.wait(2)
        if fresh:
            self._cancel.clear()
        with self._lock:
            self.started.append(request)
            self.inside += 1
            self.most_inside = max(self.most_inside, self.inside)
        try:
            while not self.finish.is_set():
                if self.obeys_cancel and self._cancel.is_set() and self.may_stop.is_set():
                    return CANCELLED
                time.sleep(0.002)
            return RAN
        finally:
            with self._lock:
                self.inside -= 1


def wait_for(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.002)
    return False


class InboxTests(unittest.TestCase):
    def make(self, **runner_args):
        from koli.agent.inbox import AgentInbox
        FakeTimer.made = []
        self.runner = FakeRunner(**runner_args)
        self.chat = ChatSession(publish=lambda payload: None, timer=FakeTimer)
        self.chat.open()
        self.inbox = AgentInbox(runner=lambda: self.runner, chat=lambda: self.chat, timer=FakeTimer)
        self.addCleanup(lambda: (self.runner.finish.set(), self.inbox.wait_idle(2)))
        return self.inbox

    def koli_turns(self):
        return [t['text'] for t in self.chat.turns if t['who'] == 'koli']

    def test_messages_join_by_rule(self):
        from koli.agent.inbox import join_messages
        self.assertEqual(join_messages(['open sketch in chrome', 'no, in edge']), 'open sketch in chrome. no, in edge')
        self.assertEqual(join_messages(['what time is it?', ' in Paris ', '']), 'what time is it? in Paris')

    # "open sketch in chrome", then "no, in edge": nothing was done yet, so
    # the second corrects the first in one request.
    def test_a_second_message_stops_the_run_and_joins_it_when_nothing_was_done(self):
        inbox = self.make()
        inbox.submit('open sketch in chrome')
        self.assertTrue(wait_for(lambda: self.runner.started))
        inbox.submit('no, in edge')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'open sketch in chrome. no, in edge')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.most_inside, 1, 'never two requests at once')
        # Her own words, not yours repeated back (2026-12-17: "her message just repeats my words").
        self.assertIn("I'm doing it again with your change.", self.koli_turns())
        self.assertFalse(any('no, in edge' in t for t in self.koli_turns()))
        self.assertFalse(inbox.busy())
        self.assertEqual(self.chat.state, 'listening', 'listening again once nothing waits')

    def test_after_a_change_the_new_message_is_its_own_request(self):
        inbox = self.make(changes=True)
        inbox.submit('write hello in notepad')
        self.assertTrue(wait_for(lambda: self.runner.started))
        inbox.submit('and save it')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'and save it')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertTrue(any('already done' in t for t in self.koli_turns()))

    # The run ended on its own before the stop landed: it isn't run again.
    def test_a_run_that_finished_anyway_is_never_joined(self):
        inbox = self.make(obeys_cancel=False)
        inbox.submit('what time is it')
        self.assertTrue(wait_for(lambda: self.runner.started))
        inbox.submit('open downloads')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['what time is it', 'open downloads'])

    # Two messages while the first is still stopping: one request, in order.
    def test_messages_said_while_it_stops_are_joined_in_order(self):
        inbox = self.make()
        self.runner.may_stop.clear()
        inbox.submit('open sketch')
        self.assertTrue(wait_for(lambda: self.runner.started))
        inbox.submit('in edge')
        inbox.submit('and make it full screen')
        self.assertEqual(self.runner.cancels, 1, 'asked to stop once')
        # Still running after the wait: the chat says so, nothing else starts.
        live_timer().fire()
        self.assertEqual(self.chat.status, 'Still stopping the last request…')
        self.assertEqual(len(self.runner.started), 1)
        self.runner.may_stop.set()
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'open sketch. in edge. and make it full screen')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.most_inside, 1)

    # A message the moment a request is taken, before it has begun: the
    # Cancel isn't wiped by the request's start.
    def test_a_message_before_the_run_begins_still_stops_it(self):
        inbox = self.make()
        self.runner.begin.clear()
        inbox.submit('open sketch')
        self.assertTrue(wait_for(lambda: inbox._current == 'open sketch'))
        inbox.submit('in edge')
        self.runner.begin.set()
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'open sketch. in edge')

    def test_stop_cancels_and_drops_what_waits(self):
        inbox = self.make()
        self.runner.may_stop.clear()
        inbox.submit('open sketch')
        self.assertTrue(wait_for(lambda: self.runner.started))
        inbox.submit('in edge')
        self.assertTrue(inbox.stop())
        self.runner.may_stop.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['open sketch'])


class DecidingRunner(FakeRunner):
    """A FakeRunner with the small model on: `verdict` is what decide()
    answers (a dict, or None for no clear answer); `decide_gate` holds the
    decision until set. `steps` counts the loop's rounds outside a pause."""

    def __init__(self, verdict=None, can_undo=True, **kwargs):
        super().__init__(**kwargs)
        self.verdict, self.can_undo = verdict, can_undo
        self.decide_gate = threading.Event()
        self.decide_gate.set()
        self._go = threading.Event()
        self._go.set()
        self.decided, self.undone, self.steps = [], 0, 0
        self.steps_while_paused = 0

    def can_decide(self):
        return True

    def pause(self):
        self._go.clear()

    def resume(self):
        self._go.set()

    def decide(self, message):
        self.decide_gate.wait(2)
        self.decided.append(message)
        return self.verdict

    def can_undo_request(self):
        return self.can_undo

    def undo_request(self):
        self.undone += 1
        return self.can_undo

    def handle(self, request, fresh=True):
        from koli.agent.runner import CANCELLED, RAN
        self.begin.wait(2)
        with self._lock:
            self.started.append(request)
            self.inside += 1
        try:
            while not self.finish.is_set():
                if self._cancel.is_set():
                    return CANCELLED
                if self._go.is_set():
                    self.steps += 1
                else:
                    self._go.wait(0.002)
                time.sleep(0.002)
            return RAN
        finally:
            with self._lock:
                self.inside -= 1


class DecisionTests(unittest.TestCase):
    """A message while she works: she pauses, the small model decides, she says
    what she'll do in her own words (2026-12-17)."""

    def make(self, decision=None, reply='', task='', **runner_args):
        from koli.agent.inbox import AgentInbox
        FakeTimer.made = []
        verdict = {'decision': decision, 'task': task, 'reply': reply} if decision else None
        self.runner = DecidingRunner(verdict=verdict, **runner_args)
        self.chat = ChatSession(publish=lambda payload: None, timer=FakeTimer)
        self.chat.open()
        self.inbox = AgentInbox(runner=lambda: self.runner, chat=lambda: self.chat, timer=FakeTimer)
        self.addCleanup(lambda: (self.runner.finish.set(), self.inbox.wait_idle(2)))
        return self.inbox

    def koli_turns(self):
        return [t['text'] for t in self.chat.turns if t['who'] == 'koli']

    def start(self, inbox, first='draw a house in sketch'):
        inbox.submit(first)
        self.assertTrue(wait_for(lambda: self.runner.started))

    # The decision is waited on with her paused: nothing of hers goes on.
    def test_she_pauses_while_it_is_decided(self):
        inbox = self.make('continue_then', reply='After the house I will open Spotify.')
        self.start(inbox)
        self.runner.decide_gate.clear()
        inbox.submit('then open spotify')
        self.assertTrue(wait_for(lambda: not self.runner._go.is_set()))
        time.sleep(0.02)
        steps = self.runner.steps
        time.sleep(0.05)
        self.assertEqual(self.runner.steps, steps, 'no step while the decision is made')
        self.assertEqual(self.chat.status, 'One moment…')
        self.runner.decide_gate.set()
        self.assertTrue(wait_for(lambda: self.runner.steps > steps), 'she goes on after it')

    def test_another_task_runs_after_this_one(self):
        inbox = self.make('continue_then', reply='After the house I will open Spotify.')
        self.start(inbox)
        inbox.submit('then open spotify')
        self.assertTrue(wait_for(lambda: 'After the house I will open Spotify.' in self.koli_turns()))
        self.assertEqual(self.runner.cancels, 0, 'the house is finished first')
        self.assertTrue(wait_for(lambda: self.chat.status == 'Working…'), 'not "One moment…" while she goes on')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['draw a house in sketch', 'then open spotify'])

    def test_replace_stops_and_runs_the_new_one_alone(self):
        inbox = self.make('replace', reply='Okay, a cat instead.')
        self.start(inbox)
        inbox.submit('forget it, draw a cat')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'forget it, draw a cat', 'never joined with the house')
        self.assertIn('Okay, a cat instead.', self.koli_turns())

    def test_a_change_joins_the_request(self):
        inbox = self.make('change', reply='Okay, I will add flowers to the house.')
        self.start(inbox)
        inbox.submit('and add flowers')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'draw a house in sketch. and add flowers')
        self.runner.finish.set()
        self.assertTrue(self.inbox.wait_idle(2))
        self.assertEqual(self.koli_turns(), ['Okay, I will add flowers to the house.'], 'one reply, hers')

    def test_undo_then_undoes_before_the_new_request(self):
        inbox = self.make('undo_then', task='draw a cat')
        self.start(inbox)
        inbox.submit('undo that and draw a cat')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.undone, 1, 'undone before the new request')
        self.assertEqual(self.runner.started[1], 'draw a cat', 'the writer never sees "undo that" again')
        self.assertIn("Okay, I'll undo what I did, then do that.", self.koli_turns())

    # A task the model wrote itself, not a run of your words, never becomes a request.
    def test_a_task_not_in_your_words_is_dropped(self):
        inbox = self.make('undo_then', task='delete every file')
        self.start(inbox)
        inbox.submit('undo that and draw a cat')
        self.assertTrue(wait_for(lambda: self.runner.undone == 1))
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(len(self.runner.started), 1, 'only the undo ran')

    def test_what_cant_be_undone_is_said(self):
        inbox = self.make('undo_then', reply='Okay, taking it back.', can_undo=False)
        self.start(inbox)
        inbox.submit('undo that')
        self.assertTrue(wait_for(lambda: self.runner.cancels == 1))
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual((self.runner.undone, len(self.runner.started)), (0, 1))
        self.assertIn("I can't undo what I did here; I stopped it.", self.koli_turns())

    def test_a_question_is_answered_and_she_goes_on(self):
        inbox = self.make('answer', reply='The walls are drawn; the roof is next.')
        self.start(inbox)
        inbox.submit("why don't you answer me?")
        self.assertTrue(wait_for(lambda: 'The walls are drawn; the roof is next.' in self.koli_turns()))
        self.assertTrue(self.runner._go.is_set(), 'resumed')
        self.runner.finish.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual((self.runner.cancels, self.runner.started), (0, ['draw a house in sketch']))

    def test_stop_stops_and_nothing_runs_after(self):
        inbox = self.make('stop', reply='Stopped.')
        self.start(inbox)
        inbox.submit('ok enough of that now')
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['draw a house in sketch'])
        self.assertIn('Stopped.', self.koli_turns())

    # No clear answer (model off, slow, unreadable): the fixed rule, and a line of hers.
    def test_without_a_decision_the_fixed_rule(self):
        from koli.agent.inbox import REPLIES
        inbox = self.make(None)
        self.start(inbox)
        with self.assertLogs('koli.agent.inbox', level='INFO') as logs:
            inbox.submit('no, in edge')
            self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'draw a house in sketch. no, in edge')
        self.assertIn(REPLIES['fallback'], self.koli_turns())
        self.assertTrue(any('new message while she works → fallback' in line for line in logs.output))

    def test_each_decision_is_one_log_line(self):
        inbox = self.make('replace', reply='Okay.')
        self.start(inbox)
        with self.assertLogs('koli.agent.inbox', level='INFO') as logs:
            inbox.submit('draw a cat instead')
            self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(sum('new message while she works → replace (reflex' in line for line in logs.output), 1)

    # "Stop" during the decision drops the message being decided on.
    def test_a_stop_while_deciding_drops_the_message(self):
        inbox = self.make('continue_then')
        self.start(inbox)
        self.runner.decide_gate.clear()
        inbox.submit('then open spotify')
        self.assertTrue(wait_for(lambda: self.runner.decided == [] and not self.runner._go.is_set()))
        self.assertTrue(inbox.stop())
        self.runner.decide_gate.set()
        self.assertTrue(inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['draw a house in sketch'])


class DecisionPromptTests(unittest.TestCase):
    def test_the_answer_is_read_and_an_echo_is_never_her_reply(self):
        from koli.agent.reflex import parse_decision
        self.assertEqual(parse_decision('{"decision": "change", "task": "", "reply": "Okay, blue it is."}', 'make it blue'),
                         {'decision': 'change', 'task': '', 'reply': 'Okay, blue it is.'})
        self.assertEqual(parse_decision('{"decision": "undo_then", "task": "draw a cat"}')['task'], 'draw a cat')
        self.assertEqual(parse_decision('{"decision": "replace", "task": "x"}')['task'], '', 'a task only after an undo')
        self.assertEqual(parse_decision('{"decision": "change", "reply": "Make it blue!"}', 'make it blue')['reply'], '')
        self.assertIsNone(parse_decision('{"decision": "dance"}'))
        self.assertIsNone(parse_decision('not json'))

    def test_the_prompt_holds_the_task_what_was_done_and_the_message_as_data(self):
        from koli.agent.reflex import decide_messages
        body = decide_messages('draw a house', ['Drew 8 lines in sketch'], 'and add flowers')[1]['content']
        self.assertIn('"draw a house"', body)
        self.assertIn('Drew 8 lines in sketch', body)
        self.assertIn('"and add flowers"', body)


class TalkWhileSheWorksTests(unittest.TestCase):
    def _sm(self):
        from koli.agent.inbox import AgentInbox
        sm = PipelineTests._sm(self)
        self.runner = FakeRunner()
        sm.agent = self.runner
        sm.agent_inbox = AgentInbox(runner=lambda: sm.agent, chat=lambda: sm.agent_chat, timer=FakeTimer)
        self.addCleanup(lambda: (self.runner.finish.set(), sm.agent_inbox.wait_idle(2)))
        return sm

    def test_a_new_request_stops_and_changes_the_running_one(self):
        sm = self._sm()
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        sm._handle_command_transcription('no, in edge', source='personal')
        self.assertTrue(wait_for(lambda: len(self.runner.started) == 2))
        self.assertEqual(self.runner.started[1], 'open sketch in chrome. no, in edge')

    def test_stop_only_cancels(self):
        sm = self._sm()
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        self.assertTrue(sm._handle_command_transcription('stop', source='personal'))
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['open sketch in chrome'])
        self.assertEqual(self.runner.cancels, 1)
        self.assertFalse(sm.agent_chat.is_open())

    # Any stop phrase, with the wake word on it, stops at once and drops what waits.
    def test_stop_doing_that_stops_her_and_drops_what_waits(self):
        sm = self._sm()
        sm._wake_listener = mock.Mock()
        sm._wake_listener.spellings.return_value = ['Viaset']
        self.runner.may_stop.clear()
        sm._handle_command_transcription('draw a house in sketch', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        sm._handle_command_transcription('make it blue', source='personal')
        self.assertTrue(sm._handle_command_transcription('Viaset, stop doing that', source='personal'))
        self.runner.may_stop.set()
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertEqual(self.runner.started, ['draw a house in sketch'], 'nothing waiting started')
        self.assertFalse(sm.agent_chat.is_open())

    # Esc (the Cancel hotkey) stops her while she works, as the bubble's Cancel does.
    def test_esc_stops_her_while_she_works(self):
        sm = self._sm()
        self._esc_ready(sm)
        sm._handle_command_transcription('draw a house in sketch', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        with mock.patch('builtins.print'):
            self.assertTrue(sm.cancel_recording_hotkey_pressed())
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertEqual(self.runner.cancels, 1)

    def test_esc_with_nothing_running_stops_nothing(self):
        sm = self._sm()
        self._esc_ready(sm)
        self.assertFalse(sm.cancel_recording_hotkey_pressed())
        self.assertEqual(self.runner.cancels, 0)

    # Her own key press (agent-desktop's `press`, maybe of Esc) never stops her.
    def test_her_own_esc_does_not_stop_her(self):
        from koli.agent import desktop
        sm = self._sm()
        self._esc_ready(sm)
        sm._handle_command_transcription('close the dialog in sketch', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        desktop._keys_started()
        try:
            self.assertFalse(sm.cancel_recording_hotkey_pressed())
        finally:
            desktop._keys_ended()
        self.assertTrue(desktop.keys_sent_recently(), 'still hers just after the press')
        self.assertFalse(sm.cancel_recording_hotkey_pressed())
        self.assertEqual(self.runner.cancels, 0)
        with mock.patch.object(desktop, '_keys_ended_at', -1e9), mock.patch('builtins.print'):
            self.assertTrue(sm.cancel_recording_hotkey_pressed(), 'an Esc after her keys is yours')
        self.assertEqual(self.runner.cancels, 1)

    # Koli's own Esc (a fixed command pressing it while she works) isn't yours either.
    def test_koli_own_esc_does_not_stop_her(self):
        from koli.platform import keyboard
        sm = PipelineTests._sm(self)
        self._esc_ready(sm)
        sm.agent.busy = True
        with mock.patch.object(keyboard, 'sent_recently', return_value=True):
            self.assertFalse(sm.cancel_recording_hotkey_pressed())
        sm.agent.cancel.assert_not_called()

    # A saved AI command runs outside the inbox: Esc stops it through the agent.
    def test_esc_stops_a_saved_ai_command(self):
        sm = PipelineTests._sm(self)
        self._esc_ready(sm)
        sm.agent.busy = True
        with mock.patch('builtins.print'):
            self.assertTrue(sm.cancel_recording_hotkey_pressed())
        sm.agent.cancel.assert_called_once()

    # What Esc checks first (the bubble, a recording, a send waiting): all idle.
    @staticmethod
    def _esc_ready(sm):
        sm.bubble_has_focus = lambda: False
        sm.live = None
        sm.get_current_state = lambda: 'idle'
        sm._cancel_pending_send = lambda reason: False

    # The chat was closed during her run: what you say next opens it again,
    # in the working state, so her reply is seen (log 2026-12-17).
    def test_a_message_during_a_run_reopens_the_chat(self):
        sm = self._sm()
        sm._handle_command_transcription('draw a house in sketch', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        sm.agent_chat.close('closed')
        sm._handle_command_transcription('and add flowers', source='personal')
        self.assertTrue(sm.agent_chat.is_open())
        self.assertEqual(sm.agent_chat.state, 'working', 'the silence clock waits while she works')
        self.assertEqual(sm.agent_chat.turns[0]['text'], 'and add flowers')

    def test_a_fixed_command_runs_and_leaves_her_working(self):
        sm = self._sm()
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        self.assertTrue(sm._handle_command_transcription('music', source='personal'))
        sm.voice_command_manager.execute_command.assert_called_once()
        self.assertEqual(self.runner.cancels, 0)

    # A saved AI command needs the agent she is using: it waits for her
    # request to stop and runs alone, never joined, never alongside.
    def test_a_saved_ai_command_waits_its_turn(self):
        sm = self._sm()
        saved = {'trigger': 'photos home', 'script': "move(find_files('downloads'), 'pictures')"}
        sm.voice_command_manager.match_command = lambda text, only=None: saved if text == 'photos home' else None
        inside = []
        sm.voice_command_manager.execute_command = lambda command, *a, **k: inside.append(self.runner.inside)
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        self.assertTrue(sm._handle_command_transcription('photos home', source='personal'))
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertEqual(inside, [0], 'run once, with no request running')
        self.assertEqual(self.runner.started, ['open sketch in chrome'], 'the stopped request is not run again')

    def test_a_cough_never_stops_her(self):
        sm = self._sm()
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        with mock.patch('koli.dictation_cleanup.unsure_piece', return_value=True):
            sm._handle_command_transcription('uh', source='personal', info={'segments': [{'text': 'uh'}]})
        self.assertEqual(self.runner.cancels, 0)

    # The request no longer holds the wake listener, so dictation is what waits.
    def test_dictation_waits_while_she_works(self):
        sm = self._sm()
        sm._state_lock = threading.RLock()
        sm.is_processing = sm.is_model_loading = False
        sm.audio_recorder = mock.Mock()
        sm.audio_recorder.get_recording_status.return_value = False
        self.assertTrue(sm.can_start_recording())
        sm._handle_command_transcription('open sketch in chrome', source='personal')
        self.assertTrue(wait_for(lambda: self.runner.started))
        self.assertFalse(sm.can_start_recording())
        self.assertEqual(sm.get_current_state(), 'idle', 'the wake listener still hears you')
        self.runner.finish.set()
        self.assertTrue(sm.agent_inbox.wait_idle(2))
        self.assertTrue(sm.can_start_recording())


if __name__ == '__main__':
    unittest.main()
