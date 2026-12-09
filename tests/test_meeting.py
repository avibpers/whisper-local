# tests/test_meeting.py
# Meeting mode: the store, the session state machine, detection, chunking,
# speaker clustering and the transcriber, all without audio hardware.
import datetime
import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

TZ = datetime.timezone(datetime.timedelta(hours=3))

_call_people_patch = mock.patch('koli.platform.call_people.read', lambda exe: {})


# A Discord meeting in a test must never read the real Discord window on this
# machine (a call there would rename the test's speakers).
def setUpModule():
    _call_people_patch.start()


def tearDownModule():
    _call_people_patch.stop()


def at(minute, second=0):
    return datetime.datetime(2026, 10, 11, 14, minute, second, tzinfo=TZ)


class StoreTests(unittest.TestCase):
    def setUp(self):
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MeetingStore(Path(self.tmp.name))

    def test_new_meeting_has_you_and_no_turns(self):
        from koli.meeting.store import new_id, new_meeting
        m = new_meeting(new_id(at(30, 12)), 'Discord', {'app': 'discord.exe', 'kind': 'native', 'title': '', 'code': ''}, at(30, 12))
        self.assertEqual(m['id'], '2026-10-11-143012')
        self.assertEqual(m['speakers'], [{'id': 'you', 'name': 'You', 'colour': 0}])
        self.assertEqual(m['turns'], [])
        self.assertEqual(m['started_at'], '2026-10-11T14:30:12+03:00')
        self.assertIsNone(m['ended_at'])

    def test_save_load_list_delete(self):
        from koli.meeting.store import new_meeting
        m = new_meeting('2026-10-11-143012', 'Discord', {'app': 'discord.exe', 'kind': 'native', 'title': '', 'code': ''}, at(30, 12))
        m['turns'].append({'start': 3.2, 'end': 7.9, 'stream': 'loopback', 'speaker': 's1', 'text': 'hello', 'lang': 'en'})
        m['speakers'].append({'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0, 0.0], 'count': 1})
        self.store.save(m)
        self.assertEqual(self.store.load(m['id'])['turns'][0]['text'], 'hello')
        heads = self.store.list()
        self.assertEqual(len(heads), 1)
        self.assertEqual(heads[0]['id'], m['id'])
        self.assertEqual(heads[0]['turns'], 1)
        self.assertEqual(heads[0]['speakers'], ['You', 'Speaker 1'])
        self.assertNotIn('centroid', str(heads[0]))
        self.assertTrue(self.store.delete(m['id']))
        self.assertEqual(self.store.list(), [])
        self.assertFalse(self.store.delete(m['id']))

    def test_list_is_newest_first_and_skips_broken_files(self):
        from koli.meeting.store import new_meeting
        for mid in ('2026-10-10-090000', '2026-10-11-090000'):
            self.store.save(new_meeting(mid, 'x', {'app': 'zoom.exe', 'kind': 'native', 'title': '', 'code': ''}, at(0)))
        (Path(self.tmp.name) / '2026-10-12-090000.json').write_text('{not json', encoding='utf-8')
        self.assertEqual([h['id'] for h in self.store.list()], ['2026-10-11-090000', '2026-10-10-090000'])

    def test_export_formats(self):
        from koli.meeting.store import export_text, new_meeting
        m = new_meeting('2026-10-11-143012', 'Team sync', {'app': 'discord.exe', 'kind': 'native', 'title': '', 'code': ''}, at(30, 12))
        m['speakers'].append({'id': 's1', 'name': 'Ilona', 'colour': 1})
        m['turns'] += [{'start': 3.0, 'end': 5.0, 'stream': 'loopback', 'speaker': 's1', 'text': 'Hi', 'lang': 'en'},
                       {'start': 6.0, 'end': 8.0, 'stream': 'mic', 'speaker': 'you', 'text': 'Hello', 'lang': 'en'}]
        txt = export_text(m, 'txt')
        self.assertIn('[00:03] Ilona: Hi', txt)
        self.assertIn('[00:06] You: Hello', txt)
        md = export_text(m, 'md')
        self.assertTrue(md.startswith('# Team sync'))
        self.assertIn('**Ilona**', md)
        with self.assertRaises(ValueError):
            export_text(m, 'pdf')

    # ── Screenshots (docs/design/meeting-screenshots.md) ─────────────────────

    def _manual(self, mid='2026-10-11-143012'):
        from koli.meeting.store import new_meeting
        return new_meeting(mid, 'Sync', {'app': '', 'kind': 'manual', 'title': '', 'code': ''}, at(30, 12))

    def test_new_meeting_has_empty_screenshots(self):
        self.assertEqual(self._manual()['screenshots'], [])

    def test_save_shot_names_by_offset_and_delete_removes_folder(self):
        from PIL import Image
        from koli.meeting.store import shot_name
        m = self._manual()
        self.store.save(m)
        self.assertEqual(shot_name(279.4), '0279.40.png')
        name = self.store.save_shot(m['id'], 279.4, Image.new('P', (4, 4)))
        self.assertEqual(name, '0279.40.png')
        self.assertEqual(self.store.save_shot(m['id'], 279.4, Image.new('RGB', (4, 4))), '0279.40-2.png')
        self.assertTrue(self.store.shot_path(m['id'], name).exists())
        with self.assertRaises(FileNotFoundError):
            self.store.shot_path(m['id'], '../x.png')
        self.store.delete(m['id'])
        self.assertFalse(self.store.shots_dir(m['id']).exists())

    def test_rows_by_time_places_a_screenshot_before_later_speech(self):
        from koli.meeting.store import rows_by_time
        m = self._manual()
        m['turns'] = [{'start': 120.0, 'end': 125.0, 'stream': 'loopback', 'speaker': 's1', 'text': 'late', 'lang': 'en'},
                      {'start': 90.0, 'end': 95.0, 'stream': 'mic', 'speaker': 'you', 'text': 'early', 'lang': 'en'}]
        m['screenshots'] = [{'at': 100.0, 'image': '0100.00.png', 'caption': 'docs', 'description': None}]
        kinds = [(r['kind'], r.get('text') or r.get('image')) for r in rows_by_time(m)]
        self.assertEqual(kinds, [('turn', 'early'), ('shot', '0100.00.png'), ('turn', 'late')])

    def test_export_prints_screenshot_lines(self):
        from koli.meeting.store import duration_s, export_text, header
        m = self._manual()
        m['turns'] = [{'start': 3.0, 'end': 7.0, 'stream': 'mic', 'speaker': 'you', 'text': 'hi', 'lang': 'en'}]
        m['screenshots'] = [{'at': 279.4, 'image': '0279.40.png', 'caption': 'S3 docs', 'description': None},
                            {'at': 300.0, 'image': '0300.00.png', 'caption': '', 'description': None}]
        txt = export_text(m, 'txt')
        self.assertIn('[04:39] Screenshot: S3 docs', txt)
        self.assertIn('[05:00] Screenshot: 0300.00.png', txt)
        md = export_text(m, 'md', shots_folder='sync-shots')
        self.assertIn('![S3 docs](sync-shots/0279.40.png)', md)
        self.assertEqual(header(m)['screenshots'], 2)
        self.assertEqual(duration_s(m), 300.0)

    def test_move_shots_renames_on_clash(self):
        from PIL import Image
        a, b = self._manual(), self._manual('2026-10-11-150000')
        self.store.save(a)
        self.store.save(b)
        self.store.save_shot(a['id'], 10.0, Image.new('RGB', (2, 2)))
        self.store.save_shot(b['id'], 10.0, Image.new('RGB', (2, 2)))
        entries = [{'at': 10.0, 'image': '0010.00.png', 'caption': '', 'description': None}]
        self.store.move_shots(b['id'], a['id'], entries)
        self.assertEqual(entries[0]['image'], '0010.00-2.png')
        self.assertTrue(self.store.shot_path(a['id'], '0010.00-2.png').exists())
        self.assertFalse(self.store.shots_dir(b['id']).exists())

    # ── The brief (the summary the AI writes; docs/design/meeting-brief.md) ──

    def test_brief_beside_the_meeting_is_not_a_meeting(self):
        m = self._manual()
        self.store.save(m)
        self.assertIsNone(self.store.load_brief(m['id']))
        self.store.save_brief(m['id'], {'version': 1, 'tldr': ['Short.'], 'topics': []})
        self.assertEqual(self.store.load_brief(m['id'])['tldr'], ['Short.'])
        self.assertEqual([h['id'] for h in self.store.list()], [m['id']])
        self.assertTrue(self.store.list()[0]['brief'])
        self.store.delete(m['id'])
        self.assertFalse(self.store.brief_path(m['id']).exists())

    def test_saving_a_brief_gives_the_meeting_its_title(self):
        m = self._manual()
        self.store.save(m)
        self.store.save_brief(m['id'], {'version': 1, 'title': 'Dev sync: integrations and SEO', 'tldr': []})
        self.assertEqual(self.store.load(m['id'])['title'], 'Dev sync: integrations and SEO')
        self.assertEqual(self.store.list()[0]['title'], 'Dev sync: integrations and SEO')
        self.store.save_brief(m['id'], {'version': 1, 'title': '', 'tldr': []})
        self.assertEqual(self.store.load(m['id'])['title'], 'Dev sync: integrations and SEO')

    def test_unreadable_brief_reads_as_none(self):
        m = self._manual()
        self.store.save(m)
        self.store.brief_path(m['id']).write_text('{broken', encoding='utf-8')
        self.assertIsNone(self.store.load_brief(m['id']))

    def test_throttled_saver_writes_once_until_flushed(self):
        from koli.meeting.store import ThrottledSaver, new_meeting
        m = new_meeting('2026-10-11-143012', 'x', {'app': 'zoom.exe', 'kind': 'native', 'title': '', 'code': ''}, at(0))
        saver = ThrottledSaver(self.store, interval=60.0)
        saver.mark(m)
        self.assertTrue(self.store.path(m['id']).exists())   # the first mark writes at once
        m['turns'].append({'start': 1.0, 'end': 2.0, 'stream': 'mic', 'speaker': 'you', 'text': 'a', 'lang': 'en'})
        saver.mark(m)
        self.assertEqual(self.store.load(m['id'])['turns'], [])   # the next one waits
        saver.flush()
        self.assertEqual(len(self.store.load(m['id'])['turns']), 1)


class FakeClock:
    def __init__(self, start):
        self.t = start
        self.timers = []   # (due, fn, alive)

    def now(self):
        return self.t

    def schedule(self, seconds, fn):
        entry = [self.t + datetime.timedelta(seconds=seconds), fn, True]
        self.timers.append(entry)
        return lambda: entry.__setitem__(2, False)

    def advance(self, seconds):
        self.t += datetime.timedelta(seconds=seconds)
        for entry in list(self.timers):
            if entry[2] and entry[0] <= self.t:
                entry[2] = False
                entry[1]()


def discord(mode='auto'):
    return {'key': 'discord.exe', 'app': 'discord.exe', 'kind': 'native', 'title': '', 'code': '', 'mode': mode}


def zoom(mode='auto'):
    return {'key': 'zoom.exe', 'app': 'zoom.exe', 'kind': 'native', 'title': '', 'code': '', 'mode': mode}


def meet(code='abc-defg-hij', mode='auto'):
    return {'key': f'chrome.exe|Meet - {code}', 'app': 'chrome.exe', 'kind': 'browser', 'title': f'Meet - {code}',
            'code': code, 'mode': mode}


def started_at(meeting):
    from koli.meeting.store import started_ts
    return started_ts(meeting)


class SessionTests(unittest.TestCase):
    def setUp(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MeetingStore(Path(self.tmp.name))
        self.clock = FakeClock(at(30))
        self.captures = []
        self.events = []
        self.settings = {'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0, 'meeting.language': 'auto',
                         'meeting.include_me': True}
        self.sm = SessionManager(self.store, start_capture=lambda m: self.captures.append(('start', m['id'])),
                                 stop_capture=lambda: self.captures.append(('stop',)),
                                 publish=lambda topic, payload: self.events.append((topic, payload)),
                                 settings=lambda path, default=None: self.settings.get(path, default),
                                 now=self.clock.now, schedule=self.clock.schedule)

    def live(self, source=None):
        source = source or discord()
        self.sm.on_sources([source])
        self.sm.on_speech(3.5)
        self.assertEqual(self.sm.state, 'live')
        return self.sm.current()

    # The source goes away for good: two detector ticks, long enough apart
    # to confirm it (END_CONFIRM_TICKS, END_CONFIRM_SECONDS).
    def gone(self, sources=()):
        self.sm.on_sources(list(sources))
        self.clock.advance(2)
        self.sm.on_sources(list(sources))

    def test_source_without_speech_does_not_start(self):
        self.sm.on_sources([discord()])
        self.sm.on_speech(1.0)
        self.assertEqual(self.sm.state, 'idle')
        self.assertEqual(self.captures, [])
        self.sm.on_sources([])          # the ping ended
        self.sm.on_sources([discord()])
        self.sm.on_speech(1.0)          # speech counts from this appearance only
        self.assertEqual(self.sm.state, 'idle')
        self.sm.on_speech(2.5)
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.captures, [('start', self.sm.current()['id'])])

    # Discord playing a sound outside a call: it doesn't hold the mic, so no
    # meeting, whatever the loopback hears.
    def test_native_render_only_is_not_offered(self):
        self.sm.on_sources([{**discord(), 'mic': False}])
        self.sm.on_speech(5)
        self.assertEqual(self.sm.state, 'idle')
        self.assertIsNone(self.sm._pending)

    # In a call, muting yourself may release the mic: the meeting goes on as
    # long as Discord is still there.
    def test_ongoing_meeting_keeps_native_source_without_mic(self):
        self.live({**discord(), 'mic': True})
        self.sm.on_sources([{**discord(), 'mic': False}])
        self.assertEqual(self.sm.state, 'live')

    # The auto start counts down long enough to read the bubble and press
    # Cancel before anything is recorded.
    def test_default_countdown_leaves_time_to_cancel(self):
        from ruamel.yaml import YAML
        defaults = YAML(typ='safe').load((ROOT / 'src' / 'koli' / 'config.defaults.yaml').read_text(encoding='utf-8'))
        self.assertEqual(defaults['meeting']['countdown_seconds'], 10)

    # A call you stopped (auto countdown) or said "Not now" to stays offered
    # as a standby: the bubble shows it with Start until the call goes away.
    def offer_and_decline(self, source):
        self.sm.on_sources([source])
        self.sm.on_speech(3.5)
        self.assertEqual(self.sm.state, 'offered')
        self.sm.offer_decline()
        self.assertEqual(self.sm.state, 'idle')

    def test_stopped_auto_start_leaves_a_standby(self):
        self.settings['meeting.countdown_seconds'] = 10
        self.offer_and_decline({**discord(), 'mic': True})
        standby = self.sm.state_payload()['standby']
        self.assertEqual((standby['key'], standby['label'], standby['app_name']), ('discord.exe', 'Discord', 'Discord'))
        self.assertEqual(self.events[-1][1]['standby']['key'], 'discord.exe')

    def test_not_now_leaves_a_standby(self):
        self.offer_and_decline({**discord('ask'), 'mic': True})
        self.assertEqual(self.sm.state_payload()['standby']['key'], 'discord.exe')

    def test_standby_start_begins_that_call(self):
        self.offer_and_decline({**discord('ask'), 'mic': True})
        self.sm.start()
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.sm.current()['source']['app'], 'discord.exe')
        self.assertIsNone(self.sm.state_payload()['standby'])

    def test_standby_clears_when_the_call_goes_away(self):
        self.offer_and_decline({**discord('ask'), 'mic': True})
        self.sm.on_sources([])
        self.assertIsNone(self.sm.state_payload()['standby'])
        self.assertIsNone(self.events[-1][1]['standby'], 'the bubble hears that the call is gone')

    # A ping after the call (sound without the mic) is not a call to start.
    def test_no_standby_for_a_ping(self):
        self.offer_and_decline({**discord('ask'), 'mic': True})
        self.sm.on_sources([{**discord('ask'), 'mic': False}])
        self.assertIsNone(self.sm.state_payload()['standby'])

    def test_no_standby_while_nothing_was_declined(self):
        self.sm.on_sources([{**discord(), 'mic': True}])
        self.assertIsNone(self.sm.state_payload()['standby'])

    # Discord letting go of its audio is the call ending (tested live,
    # 2026-10-20): the meeting ends and the panel goes, instead of waiting
    # paused for gap_minutes. Rejoining soon offers to continue it.
    def test_a_discord_hang_up_ends_the_meeting(self):
        m = self.live({**discord(), 'mic': True})
        self.gone()
        self.assertIn(self.sm.state, ('ended', 'idle'))
        self.assertIsNone(self.sm.current())
        self.assertEqual(self.captures[-1], ('stop',))
        self.assertIsNotNone(self.store.load(m['id']).get('ended_at'))

    def test_rejoining_discord_soon_can_continue_the_ended_meeting(self):
        self.live({**discord(), 'mic': True})
        self.gone()
        self.clock.advance(60)
        self.sm.on_sources([{**discord(), 'mic': True}])
        self.sm.on_speech(3.5)
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.sm.state_payload()['notice'], 'new')

    # Zoom, Teams and browser calls can drop out for a moment: they still pause.
    def test_a_zoom_call_that_goes_away_pauses(self):
        self.live(zoom())
        self.gone()
        self.assertEqual(self.sm.state, 'paused')

    # After the call, a Discord message ping plays sound without the mic: the
    # paused meeting neither resumes on it nor ends because of it.
    def test_paused_meeting_ignores_a_ping(self):
        m = self.live({**zoom(), 'mic': True})
        self.gone()
        self.sm.on_sources([{**zoom(), 'mic': False}])
        self.assertEqual(self.sm.state, 'paused')
        self.assertEqual(self.sm.current()['id'], m['id'])

    def test_ping_from_another_app_does_not_end_a_paused_meeting(self):
        m = self.live(meet())
        self.gone()
        self.sm.on_sources([{**discord(), 'mic': False}])
        self.assertEqual(self.sm.state, 'paused')
        self.assertEqual(self.sm.current()['id'], m['id'])

    # Discord first seen holding only the mic, then its output session too:
    # the meeting records from that output device, and the speech heard so
    # far still counts.
    def test_pending_source_follows_the_latest_reading(self):
        self.sm.on_sources([{**discord(), 'mic': True, 'device': ''}])
        self.sm.on_speech(1.0)
        self.sm.on_sources([{**discord(), 'mic': True, 'device': 'Speakers'}])
        self.sm.on_speech(2.5)
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.sm.current()['source']['device'], 'Speakers')

    # Discord moving its session between microphones can fall between two
    # reads: one tick without the source must not pause the meeting.
    def test_one_missing_tick_does_not_pause(self):
        self.live()
        self.sm.on_sources([])
        self.assertEqual(self.sm.state, 'live')
        self.clock.advance(1)
        self.sm.on_sources([discord()])
        self.assertEqual(self.sm.state, 'live')
        self.clock.advance(1)
        self.sm.on_sources([])          # the count started over
        self.clock.advance(1)
        self.sm.on_sources([discord()])
        self.assertEqual(self.sm.state, 'live')

    def test_missing_source_pauses_after_confirmation(self):
        self.live(zoom())
        self.sm.on_sources([])
        self.clock.advance(1)
        self.sm.on_sources([])          # two ticks, but only 1 s
        self.assertEqual(self.sm.state, 'live')
        self.clock.advance(1)
        self.sm.on_sources([])
        self.assertEqual(self.sm.state, 'paused')

    def test_auto_start_names_and_saves_the_meeting(self):
        m = self.live()
        self.assertEqual(m['title'], 'Discord')
        self.assertEqual(m['source']['app'], 'discord.exe')
        self.assertTrue(self.store.path(m['id']).exists())
        self.assertEqual(self.events[-1][0], 'meeting')
        self.assertEqual(self.events[-1][1]['state'], 'live')

    def test_ask_mode_offers_then_starts_on_accept(self):
        self.sm.on_sources([discord(mode='ask')])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'offered')
        self.assertEqual(self.captures, [])
        self.sm.offer_accept()
        self.assertEqual(self.sm.state, 'live')

    def test_declined_offer_is_not_asked_again_until_source_goes_away(self):
        self.sm.on_sources([discord(mode='ask')])
        self.sm.on_speech(4.0)
        self.sm.offer_decline()
        self.assertEqual(self.sm.state, 'idle')
        self.sm.on_sources([discord(mode='ask')])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'idle')
        self.sm.on_sources([])
        self.sm.on_sources([discord(mode='ask')])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'offered')

    def test_source_gone_pauses_and_same_source_resumes(self):
        m = self.live(zoom())
        self.sm.add_turn({'t0': started_at(m) + 5, 't1': started_at(m) + 8, 'stream': 'loopback', 'speaker': 's1',
                          'text': 'hi', 'lang': 'en'})
        self.gone()
        self.assertEqual(self.sm.state, 'paused')
        self.assertEqual(self.captures[-1], ('stop',))
        self.clock.advance(120)
        self.sm.on_sources([zoom()])
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.sm.current()['id'], m['id'])
        self.assertEqual(self.sm.state_payload()['notice'], 'resumed')
        self.assertEqual(self.sm.current()['gaps'], [{'start': 2.0, 'end': 122.0, 'reason': 'paused'}])

    def test_source_back_after_gap_starts_new_meeting(self):
        m = self.live(zoom())
        self.gone()
        self.clock.advance(10 * 60 + 1)
        self.assertEqual(self.sm.state, 'idle')
        saved = self.store.load(m['id'])
        self.assertIsNotNone(saved['ended_at'])
        self.clock.advance(5)
        self.sm.on_sources([zoom()])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'live')
        self.assertNotEqual(self.sm.current()['id'], m['id'])
        self.assertEqual(self.sm.state_payload()['notice'], 'new')

    def test_different_code_within_gap_starts_new_and_can_continue_previous(self):
        m = self.live(meet('abc-defg-hij'))
        self.gone()
        self.clock.advance(60)
        self.sm.on_sources([meet('zzz-zzzz-zzz')])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'live')
        self.assertNotEqual(self.sm.current()['id'], m['id'])
        self.assertEqual(self.sm.state_payload()['notice'], 'new')
        self.assertTrue(self.sm.state_payload()['can_continue'])
        base = started_at(self.sm.current())
        self.sm.add_turn({'t0': base + 1, 't1': base + 2, 'stream': 'mic', 'speaker': 'you', 'text': 'late', 'lang': 'en'})
        new_id = self.sm.current()['id']
        self.sm.continue_previous()
        self.assertEqual(self.sm.current()['id'], m['id'])
        self.assertEqual(self.sm.current()['turns'][-1]['text'], 'late')
        self.assertFalse(self.store.path(new_id).exists())

    def test_same_code_resumes_even_from_another_browser_window(self):
        m = self.live(meet('abc-defg-hij'))
        self.sm.on_sources([])
        self.clock.advance(30)
        self.sm.on_sources([meet('abc-defg-hij')])
        self.assertEqual(self.sm.current()['id'], m['id'])

    def test_resumed_meeting_can_be_split_into_a_new_one(self):
        m = self.live(zoom())
        base = started_at(m)
        self.sm.add_turn({'t0': base + 1, 't1': base + 2, 'stream': 'mic', 'speaker': 'you', 'text': 'first', 'lang': 'en'})
        self.gone()
        self.clock.advance(60)
        self.sm.on_sources([zoom()])
        self.sm.add_turn({'t0': base + 70, 't1': base + 72, 'stream': 'mic', 'speaker': 'you', 'text': 'second', 'lang': 'en'})
        self.sm.split_resumed()
        self.assertNotEqual(self.sm.current()['id'], m['id'])
        self.assertEqual([t['text'] for t in self.sm.current()['turns']], ['second'])
        self.assertEqual([t['text'] for t in self.store.load(m['id'])['turns']], ['first'])
        self.assertIsNotNone(self.store.load(m['id'])['ended_at'])

    # ── Screenshots (docs/design/meeting-screenshots.md) ─────────────────────

    def _png(self):
        from PIL import Image
        return Image.new('RGB', (2, 2))

    def test_add_screenshot_lands_in_the_live_meeting_and_publishes(self):
        m = self.live()
        self.clock.advance(100)
        shot = self.sm.add_screenshot(m['id'], self._png(), self.clock.now().timestamp())
        self.assertEqual(shot, {'at': 100.0, 'image': '0100.00.png', 'caption': '', 'description': None})
        self.assertEqual(self.sm.current()['screenshots'], [shot])
        self.assertIn(('meeting_shot', {'id': m['id'], 'shot': shot}), self.events)
        self.assertEqual(self.sm.state_payload()['screenshots'], 'key')
        self.assertTrue(self.store.shot_path(m['id'], shot['image']).exists())

    def test_screenshot_after_end_goes_to_that_meeting_file(self):
        m = self.live()
        self.sm.end()
        self.sm.add_screenshot(m['id'], self._png(), self.clock.now().timestamp() + 1)
        self.assertEqual(len(self.store.load(m['id'])['screenshots']), 1)
        self.assertIsNone(self.sm.add_screenshot('2000-01-01-000000', self._png(), 0.0))

    def test_caption_by_image_name_survives_turn_removal(self):
        m = self.live()
        shot = self.sm.add_screenshot(m['id'], self._png(), self.clock.now().timestamp() + 5)
        self.assertTrue(self.sm.set_caption(m['id'], shot['image'], 'S3 docs'))
        self.assertEqual(self.sm.current()['screenshots'][0]['caption'], 'S3 docs')
        self.assertEqual(self.events[-1], ('meeting_shot', {'id': m['id'], 'shot': self.sm.current()['screenshots'][0], 'caption': True}))
        self.assertFalse(self.sm.set_caption(m['id'], 'nope.png', 'x'))
        self.sm.end()
        self.assertTrue(self.sm.set_caption(m['id'], shot['image'], 'later'))
        self.assertEqual(self.store.load(m['id'])['screenshots'][0]['caption'], 'later')

    def test_continue_previous_moves_screenshots_and_files(self):
        first = self.live(meet('abc-defg-hij'))
        self.sm.add_screenshot(first['id'], self._png(), started_at(first) + 10)
        self.gone()
        self.clock.advance(60)
        self.sm.on_sources([meet('zzz-zzzz-zzz')])
        self.sm.on_speech(4.0)
        second = self.sm.current()
        self.assertNotEqual(second['id'], first['id'])
        self.sm.add_screenshot(second['id'], self._png(), started_at(second) + 10)
        self.sm.continue_previous()
        cur = self.sm.current()
        self.assertEqual(cur['id'], first['id'])
        offset = started_at(second) - started_at(first)
        self.assertEqual([s['at'] for s in cur['screenshots']], [10.0, round(offset + 10, 2)])
        self.assertEqual([s['image'] for s in cur['screenshots']], ['0010.00.png', '0010.00-2.png'])
        self.assertTrue(all(self.store.shot_path(first['id'], s['image']).exists() for s in cur['screenshots']))
        self.assertFalse(self.store.shots_dir(second['id']).exists())

    def test_split_resumed_carries_later_screenshots(self):
        m = self.live(zoom())
        base = started_at(m)
        self.sm.add_screenshot(m['id'], self._png(), base + 1)
        self.gone()
        self.clock.advance(58)          # resumed 60 s in
        self.sm.on_sources([zoom()])
        self.sm.add_screenshot(m['id'], self._png(), base + 70)
        self.sm.split_resumed()
        fresh = self.sm.current()
        self.assertNotEqual(fresh['id'], m['id'])
        self.assertEqual([s['at'] for s in fresh['screenshots']], [10.0])
        self.assertEqual([s['at'] for s in self.store.load(m['id'])['screenshots']], [1.0])
        self.assertTrue(self.store.shot_path(fresh['id'], fresh['screenshots'][0]['image']).exists())
        self.assertTrue(self.store.shot_path(m['id'], '0001.00.png').exists())

    def test_manual_start_without_source_and_end(self):
        self.sm.start()
        self.assertEqual(self.sm.state, 'live')
        self.assertEqual(self.sm.current()['source']['kind'], 'manual')
        self.assertEqual(self.sm.current()['title'], 'Meeting')
        self.sm.end()
        self.assertEqual(self.sm.state, 'idle')
        self.assertEqual(self.captures, [('start', self.store.list()[0]['id']), ('stop',)])
        self.assertEqual(self.events[-2][1]['state'], 'ended')
        self.assertEqual(self.events[-1][1]['state'], 'idle')

    def test_new_ends_current_and_starts_fresh_with_same_source(self):
        m = self.live()
        self.sm.new()
        self.assertEqual(self.sm.state, 'live')
        self.assertNotEqual(self.sm.current()['id'], m['id'])
        self.assertEqual(self.sm.current()['source'], m['source'])
        self.assertIsNotNone(self.store.load(m['id'])['ended_at'])

    def test_pause_and_exclude_record_gaps(self):
        m = self.live()
        self.sm.pause()
        self.assertEqual(self.sm.state, 'paused')
        self.assertTrue(self.sm.state_payload()['paused_by_user'])
        self.clock.advance(10)
        self.sm.resume()
        self.assertEqual(self.sm.state, 'live')
        self.clock.advance(5)
        self.sm.set_excluded(True)
        self.clock.advance(20)
        self.sm.set_excluded(False)
        self.assertEqual(m['gaps'], [{'start': 0.0, 'end': 10.0, 'reason': 'paused'},
                                     {'start': 15.0, 'end': 35.0, 'reason': 'excluded'}])

    def test_user_pause_is_not_resumed_by_the_source(self):
        self.live()
        self.sm.pause()
        self.sm.on_sources([discord()])
        self.assertEqual(self.sm.state, 'paused')

    def test_turns_speakers_and_rename(self):
        m = self.live()
        base = started_at(m)
        self.sm.ensure_speaker({'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0], 'count': 1})
        self.sm.add_turn({'t0': base + 3.25, 't1': base + 7.9, 'stream': 'loopback', 'speaker': 's1', 'text': 'hi', 'lang': 'en'})
        self.assertEqual(m['turns'], [{'start': 3.25, 'end': 7.9, 'stream': 'loopback', 'speaker': 's1', 'text': 'hi', 'lang': 'en'}])
        self.assertEqual(self.events[-1], ('meeting_turn', {'id': m['id'], 'turn': m['turns'][0]}))
        self.sm.rename_speaker('s1', 'Ilona')
        self.assertEqual(m['speakers'][1]['name'], 'Ilona')
        self.assertEqual(self.sm.state_payload()['speakers'][1], {'id': 's1', 'name': 'Ilona', 'colour': 1})

    # The microphone hears the call's audio (a headset leaking, a desk mic):
    # the other side's words then arrive twice, once from the loopback and
    # once as "You" with near-identical text at the same seconds. A mic turn
    # that repeats an overlapping loopback turn is an echo and is dropped,
    # whichever of the two was transcribed first.
    def test_mic_echo_of_a_loopback_turn_is_dropped(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 24.7, 't1': base + 28.6, 'stream': 'loopback', 'speaker': 's1',
                          'text': 'This will be in builder in some way to show for people.', 'lang': 'en'})
        self.sm.add_turn({'t0': base + 24.8, 't1': base + 28.4, 'stream': 'mic', 'speaker': 'you',
                          'text': 'This will be a builder in some way to show it for people.', 'lang': 'en'})
        self.assertEqual([t['speaker'] for t in m['turns']], ['s1'])

    def test_mic_echo_transcribed_first_is_removed_when_the_loopback_turn_arrives(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 43.6, 't1': base + 48.8, 'stream': 'mic', 'speaker': 'you',
                          'text': 'And what we have now, do auto scroll to it. It will show full.', 'lang': 'en'})
        self.sm.add_turn({'t0': base + 42.9, 't1': base + 48.5, 'stream': 'loopback', 'speaker': 's1',
                          'text': 'And what we have now, do auto-scroll to drop-down list to show full.', 'lang': 'en'})
        self.assertEqual([t['speaker'] for t in m['turns']], ['s1'])
        self.assertEqual(self.events[-1], ('meeting_turn', {'id': m['id'], 'reload': True}))

    # From a real Hebrew meeting: the mic's copy is cut at other seconds than
    # the loopback, so it spans two loopback turns and reads differently from
    # each (character similarity 0.03 and 0.40). Its words, looked for in both
    # joined, are mostly there, so it is still the call's echo.
    def test_mic_copy_spanning_two_loopback_turns_is_dropped(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 16.4, 't1': base + 31.4, 'stream': 'loopback', 'speaker': 's2',
                          'text': 'יש הבדל בין, אתה יושב מול קלוד ואתה באיטרציות מול העובד ברמה שאתה נותן לו את הפרומפט, עושה את העבודה.',
                          'lang': 'he'})
        self.sm.add_turn({'t0': base + 31.4, 't1': base + 36.1, 'stream': 'loopback', 'speaker': 's2',
                          'text': 'אתה מסתכל עליו רבע שעה, הוא חוזר, שואל אותך, ואתה כל הזמן בהרבה אינטראקציות איתו.',
                          'lang': 'he'})
        self.sm.add_turn({'t0': base + 29.5, 't1': base + 36.0, 'stream': 'mic', 'speaker': 'you',
                          'text': 'ואתה באיטרציות לא לא עובד לרמה שאתה נותן אותו פה, אתה עושה את העבודה, '
                                  'אתה מסתכל עליו רבע שעה, הוא חוזר, שואל אותך, ואתה כל הזמן',
                          'lang': 'he'})
        self.assertEqual([t['stream'] for t in m['turns']], ['loopback', 'loopback'])

    # Your own sentence while someone else talks shares a word or two at most.
    def test_your_own_words_over_someone_else_are_kept(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 240.0, 't1': base + 251.0, 'stream': 'loopback', 'speaker': 's2',
                          'text': 'אז אני לא יודע מה ויקטור עושה כרגע, לא חוץ מהעמודי ההורדה שתוכננו לעשות והוא מתחיל, אבל',
                          'lang': 'he'})
        self.sm.add_turn({'t0': base + 243.5, 't1': base + 251.0, 'stream': 'mic', 'speaker': 'you',
                          'text': "ויקטור עובד על הדאונלוד פאג' אולי הוא לא עשה קומיט ולכן סם לא יודע",
                          'lang': 'he'})
        self.assertEqual([t['stream'] for t in m['turns']], ['loopback', 'mic'])

    # A one-word "yes" from you is kept even when the other side said "yes"
    # somewhere in a long turn at the same time.
    def test_a_short_word_of_yours_is_not_taken_for_an_echo(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 50.0, 't1': base + 65.0, 'stream': 'loopback', 'speaker': 's2',
                          'text': 'כן, אז מה שאני אומר זה שצריך לבנות את התהליך מחדש לפני שמתחילים', 'lang': 'he'})
        self.sm.add_turn({'t0': base + 55.0, 't1': base + 55.6, 'stream': 'mic', 'speaker': 'you',
                          'text': 'כן.', 'lang': 'he'})
        self.assertEqual([t['stream'] for t in m['turns']], ['loopback', 'mic'])

    def test_talking_over_each_other_keeps_both_turns(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 10.5, 't1': base + 11.5, 'stream': 'loopback', 'speaker': 's1',
                          'text': 'We chat.', 'lang': 'en'})
        self.sm.add_turn({'t0': base + 10.6, 't1': base + 14.7, 'stream': 'mic', 'speaker': 'you',
                          'text': 'With Jumbo form, what we said.', 'lang': 'en'})
        self.assertEqual([t['speaker'] for t in m['turns']], ['s1', 'you'])

    def test_repeating_the_other_side_later_is_not_an_echo(self):
        m = self.live()
        base = started_at(m)
        self.sm.add_turn({'t0': base + 10.0, 't1': base + 13.0, 'stream': 'loopback', 'speaker': 's1',
                          'text': 'Move it to next week.', 'lang': 'en'})
        self.sm.add_turn({'t0': base + 20.0, 't1': base + 23.0, 'stream': 'mic', 'speaker': 'you',
                          'text': 'Move it to next week.', 'lang': 'en'})
        self.assertEqual(len(m['turns']), 2)

    # ── Auto start: countdown, Stop, and quiet after you stop ────────────────

    def counting(self):
        self.settings.update({'meeting.countdown_seconds': 3, 'meeting.quiet_minutes_after_stop': 5})
        self.sm.on_sources([meet()])
        self.sm.on_speech(3.5)

    def test_a_detected_call_counts_down_then_starts(self):
        self.counting()
        self.assertEqual(self.sm.state, 'offered')
        offer = self.sm.state_payload()['offer']
        self.assertEqual((offer['label'], offer['app_name']), ('Google Meet', 'Chrome'))
        self.assertAlmostEqual(offer['starts_at'], self.clock.now().timestamp() + 3, places=3)
        self.assertEqual(self.captures, [])
        self.clock.advance(3)
        self.assertEqual(self.sm.state, 'live')

    def test_start_now_skips_the_countdown(self):
        self.counting()
        self.sm.offer_accept()
        self.assertEqual(self.sm.state, 'live')
        self.clock.advance(3)
        self.assertEqual(len([c for c in self.captures if c[0] == 'start']), 1, 'the timer does nothing more')

    # Stop on the countdown: nothing starts while the call keeps talking,
    # until it has been quiet for 5 minutes.
    def test_stop_waits_until_the_call_is_quiet(self):
        self.counting()
        self.sm.offer_decline()
        self.assertEqual(self.sm.state, 'idle')
        self.clock.advance(3)
        self.assertEqual(self.sm.state, 'idle', 'the countdown was cancelled')
        self.assertTrue(self.sm.state_payload()['auto_paused'])
        for _ in range(6):                       # the call keeps talking for 6 minutes
            self.clock.advance(60)
            self.sm.on_speech(5.0)
            self.assertEqual(self.sm.state, 'idle')
        self.clock.advance(5 * 60)               # then 5 quiet minutes
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'offered', 'counting down again')
        self.assertFalse(self.sm.state_payload()['auto_paused'])

    def test_stopping_a_meeting_waits_for_quiet_too(self):
        self.counting()
        self.clock.advance(3)
        self.sm.end()
        self.assertEqual(self.sm.state, 'idle')
        self.sm.on_sources([meet()])
        self.clock.advance(60)
        self.sm.on_speech(10.0)
        self.assertEqual(self.sm.state, 'idle', "it doesn't start again a minute later")
        self.clock.advance(5 * 60 + 1)
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'offered')

    # A call that ends by itself isn't you stopping it: no wait.
    def test_a_meeting_that_ends_by_itself_does_not_wait(self):
        self.counting()
        self.clock.advance(3)
        self.gone()
        self.clock.advance(10 * 60 + 1)
        self.assertEqual(self.sm.state, 'idle')
        self.assertFalse(self.sm.state_payload()['auto_paused'])
        self.sm.on_sources([meet('zzz-zzzz-zzz')])
        self.sm.on_speech(4.0)
        self.assertEqual(self.sm.state, 'offered')

    def test_starting_by_hand_always_works_and_ends_the_wait(self):
        self.counting()
        self.sm.offer_decline()
        self.sm.start()
        self.assertEqual(self.sm.state, 'live')
        self.assertFalse(self.sm.state_payload()['auto_paused'])

    def test_payload_shape(self):
        p = self.sm.state_payload()
        self.assertEqual(p['state'], 'idle')
        self.live()
        self.sm.set_behind(12.5)
        p = self.sm.state_payload()
        for key in ('state', 'id', 'title', 'source', 'started_at', 'elapsed_s', 'paused_by_user', 'excluded', 'behind_s',
                    'speakers', 'notice', 'turns', 'can_continue', 'can_split', 'offer', 'auto_paused'):
            self.assertIn(key, p)
        self.assertEqual(p['behind_s'], 12.5)


RULES = [
    {'id': 'discord', 'match': ['discord.exe'], 'meeting': 'default'},
    {'id': 'zoom', 'match': ['zoom.exe'], 'meeting': 'ask'},
    {'id': 'meet', 'match': ['chrome.exe', 'msedge.exe', 'brave.exe'], 'window_title': ['Meet - '], 'meeting': 'default'},
    {'id': 'teams-web', 'match': ['chrome.exe', 'msedge.exe'], 'window_title': ['Microsoft Teams'], 'meeting': 'off'},
    {'id': 'terminals', 'match': ['cmd.exe', 'WindowsTerminal.exe'], 'auto_send': False},
]


class DetectorTests(unittest.TestCase):
    def test_native_app_with_active_session_is_a_source(self):
        from koli.meeting.detector import find_sources
        sources = find_sources([{'pid': 1, 'exe': 'discord.exe', 'state': 1}], [], RULES, 'auto')
        self.assertEqual(sources, [{'key': 'discord.exe', 'app': 'discord.exe', 'kind': 'native', 'title': '', 'code': '',
                                    'mode': 'auto', 'device': '', 'mic': None}])

    # Discord in a call: an output session and a microphone session. The
    # loopback records the output device, never the microphone.
    def test_native_source_holds_mic(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 1, 'exe': 'discord.exe', 'state': 1, 'flow': 'render', 'device': 'Speakers'},
                    {'pid': 2, 'exe': 'discord.exe', 'state': 1, 'flow': 'capture', 'device': 'Mic'}]
        [source] = find_sources(sessions, [], RULES, 'auto')
        self.assertIs(source['mic'], True)
        self.assertEqual(source['device'], 'Speakers')

    def test_native_capture_only_is_a_source(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 2, 'exe': 'discord.exe', 'state': 1, 'flow': 'capture', 'device': 'Mic'}]
        [source] = find_sources(sessions, [], RULES, 'auto')
        self.assertIs(source['mic'], True)
        self.assertEqual(source['device'], '')

    # A ping or a join sound: Discord plays sound without holding the mic.
    def test_native_render_only_reports_no_mic(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 1, 'exe': 'discord.exe', 'state': 1, 'flow': 'render', 'device': 'Speakers'},
                    {'pid': 2, 'exe': 'discord.exe', 'state': 0, 'flow': 'capture', 'device': 'Mic'}]
        [source] = find_sources(sessions, [], RULES, 'auto')
        self.assertIs(source['mic'], False)

    def test_no_capture_data_reports_unknown_mic(self):
        from koli.meeting.detector import find_sources
        [source] = find_sources([{'pid': 1, 'exe': 'discord.exe', 'state': 1, 'device': 'Speakers'}], [], RULES, 'auto')
        self.assertIsNone(source['mic'])

    def test_inactive_session_and_unlisted_app_are_ignored(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 1, 'exe': 'discord.exe', 'state': 0}, {'pid': 2, 'exe': 'spotify.exe', 'state': 1},
                    {'pid': 3, 'exe': 'cmd.exe', 'state': 1}]
        self.assertEqual(find_sources(sessions, [], RULES, 'auto'), [])

    def test_rule_mode_wins_over_default_and_off_drops(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 1, 'exe': 'zoom.exe', 'state': 1}, {'pid': 2, 'exe': 'chrome.exe', 'state': 1}]
        tabs = [{'exe': 'chrome.exe', 'title': 'Microsoft Teams - Audio playing', 'media': 'Audio playing', 'hwnd': 9}]
        sources = find_sources(sessions, tabs, RULES, 'auto')
        self.assertEqual([(s['app'], s['mode']) for s in sources], [('zoom.exe', 'ask')])

    def test_browser_tab_behind_others_with_code(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 2, 'exe': 'chrome.exe', 'state': 1}]
        tabs = [{'exe': 'chrome.exe', 'title': 'Inbox - Gmail', 'media': '', 'hwnd': 9},
                {'exe': 'chrome.exe', 'title': 'Meet - abc-defg-hij', 'media': 'Camera and microphone in use', 'hwnd': 9}]
        sources = find_sources(sessions, tabs, RULES, 'auto')
        self.assertEqual(sources, [{'key': 'chrome.exe|Meet - abc-defg-hij', 'app': 'chrome.exe', 'kind': 'browser',
                                    'title': 'Meet - abc-defg-hij', 'code': 'abc-defg-hij', 'mode': 'auto', 'device': '',
                                    'mic': None}])

    def test_browser_tab_without_audio_session_is_not_a_source(self):
        from koli.meeting.detector import find_sources
        tabs = [{'exe': 'chrome.exe', 'title': 'Meet - abc-defg-hij', 'media': '', 'hwnd': 9}]
        self.assertEqual(find_sources([{'pid': 2, 'exe': 'chrome.exe', 'state': 0}], tabs, RULES, 'auto'), [])

    def test_strip_media_suffix(self):
        from koli.meeting.detector import strip_media
        self.assertEqual(strip_media('Meet - abc-defg-hij - Microphone in use'), ('Meet - abc-defg-hij', 'Microphone in use'))
        self.assertEqual(strip_media('Inbox - Gmail'), ('Inbox - Gmail', ''))
        self.assertEqual(strip_media('Tab - Audio muted'), ('Tab', 'Audio muted'))

    def test_detector_tick_reports_every_time(self):
        from koli.meeting.detector import MeetingDetector
        seen = []
        d = MeetingDetector(on_sources=seen.append, rules_provider=lambda: RULES, mode_provider=lambda: 'auto',
                            sessions_fn=lambda: [{'pid': 1, 'exe': 'discord.exe', 'state': 1}], tabs_fn=lambda: [])
        d.tick()
        d.tick()
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0]['app'], 'discord.exe')

    def test_detector_survives_probe_errors(self):
        from koli.meeting.detector import MeetingDetector
        seen = []

        def boom():
            raise RuntimeError('COM failed')
        d = MeetingDetector(on_sources=seen.append, rules_provider=lambda: RULES, mode_provider=lambda: 'auto',
                            sessions_fn=boom, tabs_fn=lambda: [])
        d.tick()
        self.assertEqual(seen, [[]])

    # Loaded by path: the macOS package itself needs fcntl, which Windows lacks.
    def test_platform_stubs_import_everywhere(self):
        import importlib.util
        for name, fn in (('audio_sessions', 'active'), ('browser_tabs', 'tabs')):
            path = ROOT / 'src' / 'koli' / 'platform' / 'macos' / f'{name}.py'
            spec = importlib.util.spec_from_file_location(f'stub_{name}', path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(getattr(module, fn)(), [])

    def test_macos_audio_sessions_mirrors_the_capture_argument(self):
        import importlib.util
        path = ROOT / 'src' / 'koli' / 'platform' / 'macos' / 'audio_sessions.py'
        spec = importlib.util.spec_from_file_location('stub_audio_sessions_capture', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.active(devices_fn=None, capture_devices_fn=None), [])


# After a meeting, the panel follows its summary: up while one is on its
# way, up a while longer once it's ready (with Open), gone when none comes.
class SummaryPanelTests(unittest.TestCase):
    def test_what_the_panel_does_for_each_phase(self):
        from koli.ui.host import summary_panel_action, PANEL_HIDE_DELAY, SUMMARY_READY_SECONDS, SUMMARY_FAILED_SECONDS
        self.assertEqual(summary_panel_action('waiting'), (True, None))
        self.assertEqual(summary_panel_action('writing'), (True, None))
        self.assertEqual(summary_panel_action('countdown'), (True, None))
        self.assertEqual(summary_panel_action('skipped')[0], True)
        self.assertEqual(summary_panel_action('ready'), (True, SUMMARY_READY_SECONDS))
        self.assertEqual(summary_panel_action('failed'), (True, SUMMARY_FAILED_SECONDS))
        self.assertEqual(summary_panel_action('none'), (False, PANEL_HIDE_DELAY))
        self.assertGreaterEqual(SUMMARY_READY_SECONDS, 20, 'long enough to notice and press Open')


# The meeting panel and the bubble follow you to every Windows virtual
# desktop: a window Windows tied to a desktop you left moves to the one
# you're on. A fake desktop manager stands in for Windows.
class VirtualDesktopTests(unittest.TestCase):
    class Manager:
        def __init__(self, desktops, current):
            self.desktops, self.current, self.moves = dict(desktops), current, []

        def desktop_of(self, hwnd):
            return self.desktops.get(hwnd)

        def on_current(self, hwnd):
            return self.desktops.get(hwnd) in (None, self.current)

        def move(self, hwnd, desktop):
            self.moves.append((hwnd, desktop))
            self.desktops[hwnd] = desktop

    def follow(self, desktops, ours=(10,), others=(50,)):
        from koli.ui.win32 import keep_on_current_desktop
        manager = self.Manager(desktops, current='B')
        moved = keep_on_current_desktop(list(ours), manager, top_windows=lambda: list(others) + list(ours))
        return manager, moved

    def test_window_left_on_another_desktop_moves_to_the_current_one(self):
        manager, moved = self.follow({10: 'A', 50: 'B'})
        self.assertEqual(manager.moves, [(10, 'B')])
        self.assertEqual(moved, [10])

    def test_window_on_no_desktop_stays(self):
        manager, _ = self.follow({10: None, 50: 'B'})
        self.assertEqual(manager.moves, [])

    def test_window_on_the_current_desktop_stays(self):
        manager, _ = self.follow({10: 'B', 50: 'B'})
        self.assertEqual(manager.moves, [])

    # Only shell windows in front (no desktop known): nothing moves.
    def test_unknown_current_desktop_moves_nothing(self):
        manager, _ = self.follow({10: 'A', 50: None})
        self.assertEqual(manager.moves, [])


# Windows hides a normal window left on a desktop you switched away from, and
# never gives it back once it is a tool window. So the bubble starts hidden and
# shows only after it became one.
class BubbleStartTests(unittest.TestCase):
    def host(self, enabled=True):
        from koli.ui.host import UiHost
        host = UiHost.__new__(UiHost)
        host.bar_enabled = enabled
        host.bar, host.panel, host.main = mock.Mock(), mock.Mock(), mock.Mock()
        host.main_visible = False
        host._previous_foreground = 0
        host.place_bar = host._apply_bar_opacity = host._apply_follow_focus = mock.Mock()
        return host

    def load_bar(self, host):
        with mock.patch('koli.ui.host.win32') as win32:
            win32.find_window.return_value = 7
            host._on_loaded(host.bar)
        return [call[0] for call in win32.method_calls]

    def test_the_window_is_created_hidden_even_when_the_bubble_is_on(self):
        host = self.host(enabled=True)
        host._is_dark = lambda: True
        host._bar_size = (44, 6)
        host._bar_geometry = lambda w, h: (0, 0, w, h)
        host._panel_size = lambda: (380, 420)
        host._panel_geometry = lambda: (0, 0)
        host.bridge = None
        webview = mock.MagicMock()
        with mock.patch.dict(sys.modules, {'webview': webview}):
            host._create_child_windows()
        for call in webview.create_window.call_args_list:
            self.assertIs(call.kwargs['hidden'], True)

    def test_it_shows_only_after_becoming_a_tool_window(self):
        calls = self.load_bar(self.host(enabled=True))
        self.assertLess(calls.index('make_tool_window'), calls.index('show_no_activate'))

    def test_turned_off_it_stays_hidden(self):
        self.assertNotIn('show_no_activate', self.load_bar(self.host(enabled=False)))


# Who is in a Discord call, read from the rows Discord's window exposes
# (class name, accessible name), as recorded in a live call on 2026-10-20.
class CallPeopleTests(unittest.TestCase):
    @staticmethod
    def _load(system):
        import importlib.util
        path = ROOT / 'src' / 'koli' / 'platform' / system / 'call_people.py'
        spec = importlib.util.spec_from_file_location(f'{system}_call_people', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_dm_call_with_tiles(self):
        mod = self._load('windows')
        rows = [('link__972a0 channelNameFade__972a0', 'unread, Becky (direct message), Ongoing Call, Online'),
                ('focusTarget__54e4b', 'avi151105'), ('focusTarget__54e4b', 'v069675, Muted'),
                ('focusTarget__54e4b', 'v069675, Muted')]
        self.assertEqual(mod.parse_discord(rows), {'with': 'Becky', 'direct': True,
                                                   'people': [{'name': 'avi151105', 'muted': False},
                                                              {'name': 'v069675', 'muted': True}]})

    # Another chat open: the call shows only as a label in the side list.
    def test_call_label_fallback(self):
        mod = self._load('windows')
        rows = [('container_c9d15c textWithIconContainer_c9d15c textXs_c9d15c', 'In a call (Becky)')]
        self.assertEqual(mod.parse_discord(rows), {'with': 'Becky', 'direct': False, 'people': []})

    def test_no_call(self):
        mod = self._load('windows')
        rows = [('link__972a0 channelNameFade__972a0', 'Ilona (direct message), Idle')]
        self.assertEqual(mod.parse_discord(rows), {})

    def test_other_apps_read_nothing(self):
        self.assertEqual(self._load('windows').read('zoom.exe'), {})

    def test_macos_stub(self):
        self.assertEqual(self._load('macos').read('discord.exe'), {})
        self.assertEqual(self._load('macos').read('3cxsoftphone.exe'), {})

    def test_3cx_unknown_number(self):
        mod = self._load('windows')
        rows = [('Microsoft.UI.Xaml.Controls.NavigationViewItem', 'NavigationViewItem'),
                ('TextBlock', '0504767779'), ('TextBlock', 'Add Contact'),
                ('TextBlock', '00:10 - Connected'), ('TextBlock', 'Hold')]
        self.assertEqual(mod.parse_3cx(rows), {'with': '0504767779', 'direct': True, 'people': []})

    def test_3cx_known_contact_and_number(self):
        mod = self._load('windows')
        rows = [('Microsoft.UI.Xaml.Controls.NavigationViewItem', 'NavigationViewItem'),
                ('TextBlock', 'Eran Ronen'), ('TextBlock', '0504767779'),
                ('TextBlock', '01:23 - Connected')]
        self.assertEqual(mod.parse_3cx(rows), {'with': 'Eran Ronen · 0504767779', 'direct': True, 'people': []})

    def test_3cx_prefers_connected_over_hold(self):
        mod = self._load('windows')
        rows = [('Button', 'HoldCard'), ('TextBlock', '0501111111'), ('TextBlock', '00:45 - On Hold'),
                ('Button', 'ActiveCard'), ('TextBlock', '0502222222'), ('TextBlock', '00:12 - Connected')]
        self.assertEqual(mod.parse_3cx(rows), {'with': '0502222222', 'direct': True, 'people': []})

    def test_3cx_conference_not_direct(self):
        mod = self._load('windows')
        rows = [('Button', 'Back'), ('TextBlock', 'Conference'), ('TextBlock', '02:15 - Connected')]
        self.assertEqual(mod.parse_3cx(rows), {'with': 'Conference', 'direct': False, 'people': []})

    def test_3cx_idle_no_call(self):
        mod = self._load('windows')
        rows = [('TextBlock', 'AB'), ('TextBlock', 'More'), ('TextBlock', '6')]
        self.assertEqual(mod.parse_3cx(rows), {})

    def test_whatsapp_one_to_one_call(self):
        mod = self._load('windows')
        rows = [('ListViewItem', 'WhatsApp.PeerStreamVm'), ('TextBlock', 'שלומי'),
                ('CheckBox', 'Mute microphone')]
        self.assertEqual(mod.parse_whatsapp(rows),
                         {'with': 'שלומי', 'direct': True, 'people': [{'name': 'שלומי', 'muted': False}]})

    def test_whatsapp_group_call_and_muted(self):
        mod = self._load('windows')
        rows = [('ListViewItem', 'WhatsApp.PeerStreamVm'), ('TextBlock', 'Eran'),
                ('ListViewItem', 'WhatsApp.PeerStreamVm'), ('TextBlock', 'Viktor'), ('TextBlock', 'Muted'),
                ('CheckBox', 'Mute microphone')]
        self.assertEqual(mod.parse_whatsapp(rows),
                         {'with': 'Eran, Viktor', 'direct': False,
                          'people': [{'name': 'Eran', 'muted': False}, {'name': 'Viktor', 'muted': True}]})

    # A group call as WhatsApp really shows it (2026-12-09): the big tile is a
    # PeerStreamVm, the others CallParticipantVm, and the title says "Group".
    def test_whatsapp_group_call_participant_tiles(self):
        mod = self._load('windows')
        rows = [(mod.WINDOW_ROW, 'Group voice call'),
                ('ListViewItem', 'WhatsApp.PeerStreamVm'), ('TextBlock', 'Eran'),
                ('ListViewItem', 'WhatsApp.CallParticipantVm'), ('TextBlock', 'Shachar'),
                ('ListViewItem', 'WhatsApp.SelfStreamVm'), ('TextBlock', 'You')]
        self.assertEqual(mod.parse_whatsapp(rows),
                         {'with': 'Eran, Shachar', 'direct': False,
                          'people': [{'name': 'Eran', 'muted': False}, {'name': 'Shachar', 'muted': False}]})

    # A group call where only one other person has joined is still no 1:1.
    def test_whatsapp_group_call_one_joined_is_not_direct(self):
        mod = self._load('windows')
        rows = [(mod.WINDOW_ROW, 'Group voice call'),
                ('ListViewItem', 'WhatsApp.PeerStreamVm'), ('TextBlock', 'Eran')]
        self.assertFalse(mod.parse_whatsapp(rows)['direct'])

    def test_whatsapp_idle_no_call(self):
        mod = self._load('windows')
        rows = [('CheckBox', 'Mute microphone'), ('TextBlock', 'WhatsApp')]
        self.assertEqual(mod.parse_whatsapp(rows), {})


class CaptureTests(unittest.TestCase):
    # A fake VAD: a frame is speech when its mean absolute level is above 0.1.
    @staticmethod
    def prob(frame):
        return 0.9 if float(np.abs(frame).mean()) > 0.1 else 0.05

    def make(self, **kw):
        from koli.meeting.capture import Chunker
        self.chunks = []
        self.speech = []
        return Chunker('loopback', self.prob, self.chunks.append, on_speech=self.speech.append, **kw)

    @staticmethod
    def seconds(level, s, rate=16000):
        return np.full(int(s * rate), level, dtype=np.float32)

    def test_cuts_at_a_pause_and_keeps_wall_clock_times(self):
        c = self.make()
        t = 1000.0
        for block in (self.seconds(0.5, 1.0), self.seconds(0.0, 0.8)):
            t += len(block) / 16000
            c.feed(block, t)
        self.assertEqual(len(self.chunks), 1)
        ch = self.chunks[0]
        self.assertEqual(ch['stream'], 'loopback')
        self.assertAlmostEqual(ch['t0'], 1000.0, places=2)
        self.assertLessEqual(ch['t1'], 1001.5)       # trailing silence trimmed
        self.assertGreaterEqual(ch['t1'], 1001.0)
        self.assertAlmostEqual(ch['speech_s'], 1.0, places=1)
        self.assertGreater(sum(self.speech), 0.9)     # on_speech saw about a second

    def test_cuts_at_max_length_while_still_speaking(self):
        c = self.make(max_s=2.0)
        t = 0.0
        for _ in range(5):
            block = self.seconds(0.5, 0.5)
            t += 0.5
            c.feed(block, t)
        self.assertEqual(len(self.chunks), 1)
        self.assertAlmostEqual(len(self.chunks[0]['audio']) / 16000, 2.0, places=1)

    def test_drops_too_short_speech_and_pure_silence(self):
        c = self.make()
        c.feed(self.seconds(0.5, 0.1), 0.1)
        c.feed(self.seconds(0.0, 1.0), 1.1)
        c.feed(self.seconds(0.0, 3.0), 4.1)
        self.assertEqual(self.chunks, [])

    def test_flush_emits_the_open_chunk(self):
        c = self.make()
        c.feed(self.seconds(0.5, 0.7), 0.7)
        self.assertEqual(self.chunks, [])
        c.flush()
        self.assertEqual(len(self.chunks), 1)

    def test_loopback_stream_reports_after_retries(self):
        from koli.meeting.capture import LoopbackStream
        errors = []
        attempts = []

        def open_fn():
            attempts.append(1)
            raise RuntimeError('no loopback device')
        s = LoopbackStream(on_block=lambda a, t: None, on_error=errors.append, retries=2, open_fn=open_fn, retry_wait=0.0)
        s.start()
        s._thread.join(2.0)
        self.assertEqual(len(attempts), 3)
        self.assertIn('no loopback device', errors[0])

    def test_mic_tap_respects_allow(self):
        from koli.meeting.capture import MicTap

        class Recorder:
            def __init__(self):
                self.taps = []

            def add_tap(self, fn):
                self.taps.append(fn)

            def remove_tap(self, fn):
                self.taps.remove(fn)
        rec = Recorder()
        got = []
        allowed = {'ok': True}
        tap = MicTap(lambda: rec, lambda audio, when: got.append(audio), lambda: allowed['ok'])
        tap.start()
        rec.taps[0](np.zeros(160, dtype=np.float32), 1.0)
        allowed['ok'] = False
        rec.taps[0](np.zeros(160, dtype=np.float32), 2.0)
        self.assertEqual(len(got), 1)
        tap.stop()
        self.assertEqual(rec.taps, [])

    def test_recorder_calls_taps_with_16k_mono(self):
        from koli.audio_recorder import AudioRecorder
        rec = AudioRecorder.__new__(AudioRecorder)
        rec._taps = []
        rec._recording_rate = 48000
        rec._needs_resampling_cached = True
        rec.logger = logging.getLogger('test')
        got = []
        rec.add_tap(lambda audio, when: got.append(audio))
        rec._notify_taps(np.zeros((4800, 1), dtype=np.float32))
        self.assertEqual(got[0].shape, (1600,))
        self.assertEqual(got[0].dtype, np.float32)


class SpeakerTests(unittest.TestCase):
    @staticmethod
    def unit(*xs):
        v = np.array(xs, dtype=np.float32)
        return v / np.linalg.norm(v)

    def test_same_voice_joins_far_voice_is_new(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0, 0), 'a2': self.unit(0.95, 0.1, 0), 'b': self.unit(0, 1, 0)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio])
        sid, spk = t.label('a')
        self.assertEqual(sid, 's1')
        self.assertEqual(spk['name'], 'Speaker 1')
        self.assertEqual(spk['colour'], 1)
        sid2, spk2 = t.label('a2')
        self.assertEqual(sid2, 's1')
        self.assertEqual(spk2['count'], 2)
        sid3, spk3 = t.label('b')
        self.assertEqual(sid3, 's2')
        self.assertEqual(spk3['colour'], 2)

    def test_centroid_moves_toward_new_samples(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0), 'a2': self.unit(0.8, 0.6)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.5)
        t.label('a')
        _, spk = t.label('a2')
        c = np.array(spk['centroid'])
        self.assertGreater(c[1], 0.2)
        self.assertAlmostEqual(float(np.linalg.norm(c)), 1.0, places=4)

    def test_load_restores_speakers_and_numbering(self):
        from koli.meeting.speakers import SpeakerTracker
        t = SpeakerTracker(embed=lambda audio: self.unit(0, 0, 1))
        t.load([{'id': 'you', 'name': 'You', 'colour': 0},
                {'id': 's1', 'name': 'Ilona', 'colour': 1, 'centroid': [1.0, 0.0, 0.0], 'count': 4},
                {'id': 's2', 'name': 'Speaker 2', 'colour': 2, 'centroid': [0.0, 1.0, 0.0], 'count': 2}])
        sid, spk = t.label('x')
        self.assertEqual(sid, 's3')
        self.assertEqual(spk['colour'], 3)
        self.assertEqual([s['id'] for s in t.export()], ['s1', 's2', 's3'])

    def test_no_embedder_means_unknown(self):
        from koli.meeting.speakers import SpeakerTracker
        t = SpeakerTracker(embed=None)
        self.assertEqual(t.label(np.zeros(16000)), (SpeakerTracker.UNKNOWN, None))
        t2 = SpeakerTracker(embed=lambda audio: None)
        self.assertEqual(t2.label(np.zeros(16000)), (SpeakerTracker.UNKNOWN, None))

    # A short chunk's voiceprint is unreliable (a real call turned one person
    # into twelve "speakers" from 1-2 s chunks), so it never opens a new
    # speaker: it joins the best match when there is any resemblance, else
    # whoever spoke last on the loopback.
    def test_short_chunk_never_creates_a_speaker(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0, 0, 0), 'a_short': self.unit(0.5, 0.86, 0, 0), 'far': self.unit(0, 0, 1, 0),
                'e': self.unit(0, 0, 0, 1)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.30)
        self.assertEqual(t.label('far', speech_s=1.0)[0], 's1', 'the first voice is kept even when short')
        self.assertEqual(t.label('a', speech_s=4.0)[0], 's2')
        self.assertEqual(t.label('a_short', speech_s=1.0)[0], 's2', 'some resemblance to a: joins a')
        sid, entry = t.label('e', speech_s=1.0)
        self.assertEqual(sid, 's2', 'far from everyone but short: stays with the last speaker')
        self.assertIsNone(entry, 'a continuity join leaves the voiceprint alone')
        self.assertEqual(t.label('e', speech_s=4.0)[0], 's3', 'long and far: a new speaker')

    # Near the threshold the speaker who just spoke wins (turns are sticky).
    def test_last_speaker_is_sticky_near_the_threshold(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0, 0), 'b': self.unit(0, 1, 0), 'near_a': self.unit(0.25, 0.97, 0),
                'weak': self.unit(0.25, 0.0, 0.97)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.30)
        t.label('a', speech_s=4.0)
        t.label('b', speech_s=4.0)
        self.assertEqual(t.label('near_a', speech_s=4.0)[0], 's2', 'a clear better match wins')
        t.label('a', speech_s=4.0)
        # 0.25 to the last speaker (a), 0.0 to b: under the threshold but within the sticky margin of a
        self.assertEqual(t.label('weak', speech_s=4.0)[0], 's1')

    def test_default_voiceprint_model_is_the_voxceleb_one(self):
        import yaml
        from koli.config_manager import _resolve_platform_values
        from koli.settings import schema
        d = _resolve_platform_values(yaml.safe_load(
            (ROOT / 'src' / 'koli' / 'config.defaults.yaml').read_text(encoding='utf-8')))['meeting']
        self.assertEqual(d['speaker_model'], 'eres2net-en')
        self.assertEqual(d['speaker_models']['eres2net-en']['files']['model'],
                         '3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx')
        self.assertIn('eres2net-en', [c[0] for c in schema.get('meeting.speaker_model').choices])

    def test_colours_wrap_after_seven(self):
        from koli.meeting.speakers import SpeakerTracker
        t = SpeakerTracker(embed=lambda audio: audio, similarity=0.99)
        labels = []
        for i in range(9):
            v = np.zeros(9, dtype=np.float32)
            v[i] = 1.0
            labels.append(t.label(v))
        self.assertEqual([spk['colour'] for _, spk in labels][:8], [1, 2, 3, 4, 5, 6, 7, 1])

    def test_registry_knows_speaker_models(self):
        from koli.model_registry import ModelRegistry
        r = ModelRegistry(speaker_models_config={'eres2net': {
            'source': 'csukuangfj/speaker-embedding-models', 'label': 'ERes2Net',
            'files': {'model': '3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx'}}})
        self.assertIn('eres2net', r.speaker_models)
        self.assertFalse(r.is_speaker_model_cached('nope'))


class FakeEngine:
    def __init__(self, answers, initial_prompt=None):
        self.answers = list(answers)
        self.calls = []
        self.prompt_used = []
        self.last_info = {}
        self.initial_prompt = initial_prompt

    def transcribe_audio(self, audio, language=None, use_prompt=True):
        self.calls.append((len(audio), language))
        self.prompt_used.append(use_prompt)
        text = self.answers.pop(0) if self.answers else None
        self.last_info = {'language': 'he' if text and 'שלום' in text else 'en'}
        return text


class TranscriberTests(unittest.TestCase):
    def run_chunks(self, chunks, answers, busy=None, tracker=None, language='auto'):
        from koli.meeting.transcriber import MeetingTranscriber
        from koli.meeting.speakers import SpeakerTracker
        engine = FakeEngine(answers)
        self.turns, self.speakers, self.pending, self.behind = [], [], [], []
        busy_state = busy or {'busy': False}
        t = MeetingTranscriber(engine_provider=lambda: engine, is_busy=lambda: busy_state['busy'],
                               tracker=tracker or SpeakerTracker(embed=lambda a: np.array([1.0, 0.0])),
                               language_provider=lambda: language,
                               on_turn=self.turns.append, on_speaker=lambda sp, mid=None: self.speakers.append(sp),
                               on_pending=self.pending.append, on_behind=self.behind.append, poll_s=0.01)
        t.start()
        for c in chunks:
            t.submit(c)
        deadline = time.time() + 3
        while t.queued_seconds() > 0 or t.working:
            if time.time() > deadline:
                break
            time.sleep(0.01)
        t.stop()
        return engine

    @staticmethod
    def chunk(stream, seconds=1.0, t0=100.0):
        return {'audio': np.zeros(int(16000 * seconds), dtype=np.float32), 'stream': stream, 't0': t0,
                't1': t0 + seconds, 'speech_s': seconds}

    def test_mic_turn_is_you_and_loopback_turn_is_labelled(self):
        engine = self.run_chunks([self.chunk('mic'), self.chunk('loopback', t0=105)], ['hello', 'שלום'])
        self.assertEqual([(t['speaker'], t['text'], t['lang']) for t in self.turns],
                         [('you', 'hello', 'en'), ('s1', 'שלום', 'he')])
        self.assertEqual(self.speakers[0]['id'], 's1')
        self.assertEqual(engine.calls[0][1], 'auto')
        self.assertEqual(self.pending[0], 'mic')
        self.assertIsNone(self.pending[-1])

    # The dictation prompt is a style hint for the app in front; meetings never
    # send it, and a turn that only repeats it is Whisper's echo, not speech.
    def test_meeting_turns_skip_the_dictation_prompt(self):
        from koli.meeting.transcriber import MeetingTranscriber
        from koli.meeting.speakers import SpeakerTracker
        engine = FakeEngine(['Friendly tone.', 'שלום לכולם'], initial_prompt='Friendly tone.')
        turns = []
        t = MeetingTranscriber(engine_provider=lambda: engine, is_busy=lambda: False,
                               tracker=SpeakerTracker(embed=lambda a: np.array([1.0, 0.0])),
                               language_provider=lambda: 'auto', on_turn=turns.append, on_speaker=lambda s: None,
                               on_pending=lambda s: None, on_behind=lambda s: None, poll_s=0.01)
        t.start()
        t.submit(self.chunk('mic'))
        t.submit(self.chunk('mic', t0=102))
        deadline = time.time() + 3
        while (t.queued_seconds() > 0 or t.working) and time.time() < deadline:
            time.sleep(0.01)
        t.stop()
        self.assertEqual(engine.prompt_used, [False, False])
        self.assertEqual([turn['text'] for turn in turns], ['שלום לכולם'])

    def test_empty_transcription_makes_no_turn(self):
        self.run_chunks([self.chunk('loopback')], [None])
        self.assertEqual(self.turns, [])
        self.assertEqual(self.speakers, [])
        self.assertIsNone(self.pending[-1])

    def test_waits_while_dictation_is_busy(self):
        busy = {'busy': True}
        from koli.meeting.transcriber import MeetingTranscriber
        from koli.meeting.speakers import SpeakerTracker
        engine = FakeEngine(['late'])
        turns = []
        t = MeetingTranscriber(engine_provider=lambda: engine, is_busy=lambda: busy['busy'], tracker=SpeakerTracker(),
                               language_provider=lambda: 'en', on_turn=turns.append, on_speaker=lambda s: None,
                               on_pending=lambda s: None, on_behind=lambda s: None, poll_s=0.01)
        t.start()
        t.submit(self.chunk('mic'))
        time.sleep(0.1)
        self.assertEqual(engine.calls, [])
        busy['busy'] = False
        time.sleep(0.3)
        t.stop()
        self.assertEqual([x['text'] for x in turns], ['late'])
        self.assertEqual(engine.calls[0][1], 'en')

    def test_behind_reports_queued_seconds(self):
        self.run_chunks([self.chunk('mic', 2.0), self.chunk('mic', 3.0)], ['a', 'b'])
        self.assertIn(5.0, self.behind)
        self.assertEqual(self.behind[-1], 0.0)

    def test_unknown_speaker_when_no_model(self):
        from koli.meeting.speakers import SpeakerTracker
        self.run_chunks([self.chunk('loopback')], ['x'], tracker=SpeakerTracker(embed=None))
        self.assertEqual(self.turns[0]['speaker'], '?')


class UntimedEngine(FakeEngine):
    gives_timings = False


class UntimedSplitTests(unittest.TestCase):
    # Two people in one chunk, each a flat level the fake voiceprint tells
    # apart: under 0.5 is one voice, above is the other.
    @staticmethod
    def embed(audio):
        return np.array([1.0, 0.0]) if float(np.mean(audio)) < 0.5 else np.array([0.0, 1.0])

    def transcribe(self, engine, voices):
        from koli.meeting.speakers import SpeakerTracker
        from koli.meeting.transcriber import MeetingTranscriber
        turns = []
        t = MeetingTranscriber(lambda: engine, lambda: False, SpeakerTracker(embed=self.embed), lambda: 'auto',
                               turns.append, lambda entry, mid=None: None, lambda stream: None, lambda s: None)
        t.split = lambda audio: voices
        audio = np.concatenate([np.full(16000 * 6, 0.1, np.float32), np.full(16000 * 9, 0.9, np.float32)])
        t._transcribe({'audio': audio, 'stream': 'loopback', 't0': 100.0, 't1': 115.0, 'speech_s': 15.0})
        return turns

    # An online model gives one block of text for the chunk: each voice is
    # sent on its own, so each person gets their own words (2026-12-09).
    def test_a_model_without_timings_hears_each_voice_on_its_own(self):
        engine = UntimedEngine(['Eran talks.', 'Shahar answers.'])
        turns = self.transcribe(engine, [(0.0, 6.0, 0), (6.0, 15.0, 1)])
        self.assertEqual([(t['speaker'], t['text'], t['t0'], t['t1']) for t in turns],
                         [('s1', 'Eran talks.', 100.0, 106.0), ('s2', 'Shahar answers.', 106.0, 115.0)])
        self.assertEqual([n for n, _ in engine.calls], [16000 * 6, 16000 * 9])

    # Whisper's own timings already split the text: one call for the chunk.
    def test_a_model_with_timings_sends_the_chunk_once(self):
        engine = FakeEngine(['Eran talks. Shahar answers.'])
        turns = self.transcribe(engine, [(0.0, 6.0, 0), (6.0, 15.0, 1)])
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(len(turns), 1)

    def test_one_voice_is_still_sent_whole(self):
        engine = UntimedEngine(['Only Eran.'])
        turns = self.transcribe(engine, [(0.0, 15.0, 0)])
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(turns[0]['text'], 'Only Eran.')


class EngineLanguageTests(unittest.TestCase):
    def test_route_honours_a_per_call_language(self):
        from koli.whisper_engine import WhisperEngine
        e = WhisperEngine.__new__(WhisperEngine)
        e.model, e.model_key, e.language, e.initial_prompt = 'M', 'small', 'en', None
        e.language_model = None
        self.assertEqual(e._route(np.zeros(10))[2], 'en')
        self.assertEqual(e._route(np.zeros(10), language='he')[2], 'he')
        self.assertIsNone(e._route(np.zeros(10), language='auto')[2])


class MeetingSettingsTests(unittest.TestCase):
    def defaults(self):
        import yaml
        from koli.config_manager import _resolve_platform_values
        return _resolve_platform_values(yaml.safe_load(
            (ROOT / 'src' / 'koli' / 'config.defaults.yaml').read_text(encoding='utf-8')))

    def test_defaults_match_the_spec(self):
        d = self.defaults()['meeting']
        self.assertTrue(d['enabled'])
        self.assertEqual(d['detect'], 'auto')
        self.assertTrue(d['include_me'])
        self.assertEqual(d['gap_minutes'], 10)
        self.assertEqual(d['start_speech_seconds'], 3)
        self.assertEqual(d['language'], 'auto')
        self.assertEqual(d['model'], '')
        self.assertEqual(d['speaker_model'], 'eres2net-en')
        self.assertIn('eres2net-en', d['speaker_models'])
        self.assertEqual(d['panel']['opacity'], 85)
        self.assertEqual(d['panel']['position'], 'right-edge')
        self.assertEqual((d['panel']['width'], d['panel']['height']), (380, 420))
        self.assertTrue(d['panel']['hide_from_sharing'])
        self.assertFalse(self.defaults()['overlay']['hide_from_sharing'])
        self.assertEqual(self.defaults()['hotkey']['meeting_hotkey'], '')

    def test_schema_section_and_simple_question(self):
        from koli.settings import schema, simple_mode
        self.assertIn('meetings', [s['id'] for s in schema.SECTIONS])
        self.assertEqual(schema.get('meeting.detect').choices,
                         [['auto', 'Automatically'], ['ask', 'Ask me first'], ['off', 'Never']])
        self.assertEqual(schema.get('meeting.panel.custom_x').mode, schema.HIDDEN)
        self.assertEqual(simple_mode.to_patch('calls', 'ask'), {'meeting.detect': 'ask'})
        self.assertEqual(simple_mode.from_settings(lambda p: {'meeting.detect': 'off'}.get(p))['calls'], 'off')

    def test_appliers_route_meeting_keys(self):
        from koli.settings.appliers import _PREFIX_HANDLERS, _LISTENER_KEYS, Appliers
        self.assertIn('hotkey.meeting_hotkey', _LISTENER_KEYS)
        self.assertTrue(any(prefix == 'meeting.' and fn is Appliers.meeting for prefix, fn in _PREFIX_HANDLERS))


class FakeStateManager:
    def __init__(self):
        self.recording = False
        self.processing = False
        self.whisper_engine = FakeEngine(['hello'])
        self.app_rules = type('R', (), {'rules': RULES})()
        self.audio_recorder = type('Rec', (), {'add_tap': lambda s, f: None, 'remove_tap': lambda s, f: None})()

    def is_idle(self):
        return not (self.recording or self.processing)

    def is_transcription_recording(self):
        return self.recording


class FakeConfig:
    def __init__(self, values):
        self.values = values

    def get_path(self, path, default=None):
        return self.values.get(path, default)


class ServiceTests(unittest.TestCase):
    def make(self, enabled=True):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        values = {'meeting.enabled': enabled, 'meeting.detect': 'auto', 'meeting.include_me': True,
                  'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0, 'meeting.language': 'auto',
                  'meeting.model': '', 'meeting.speaker_model': 'eres2net'}
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(values)
        ctx.model_registry = None
        self.events = []
        fake_loopback = type('L', (), {'start': lambda s: None, 'stop': lambda s: None})
        svc = MeetingService(ctx, store=MeetingStore(Path(self.tmp.name)),
                             publish=lambda t, p: self.events.append((t, p)),
                             loopback_factory=lambda on_block, on_error, device=None: fake_loopback(),
                             embedder_factory=lambda: None, loopback_available=lambda: True,
                             sessions_fn=lambda: [])
        self.addCleanup(svc.shutdown)
        return svc

    def test_manual_start_and_end_round_trip(self):
        svc = self.make()
        self.assertEqual(svc.state()['state'], 'idle')
        svc.start()
        self.assertEqual(svc.state()['state'], 'live')
        svc.end()
        self.assertEqual(svc.state()['state'], 'idle')
        heads = svc.list()
        self.assertEqual(len(heads), 1)
        self.assertEqual(svc.get(heads[0]['id'])['turns'], [])
        self.assertIn('Meeting', svc.export(heads[0]['id'], 'txt'))
        self.assertTrue(svc.delete(heads[0]['id']))

    def test_toggle_starts_then_ends(self):
        svc = self.make()
        svc.toggle()
        self.assertEqual(svc.state()['state'], 'live')
        svc.toggle()
        self.assertEqual(svc.state()['state'], 'idle')

    def test_detector_runs_only_when_enabled(self):
        svc = self.make(enabled=False)
        self.assertIsNone(svc.detector)
        svc.apply_setting('meeting.enabled', True)
        self.assertIsNotNone(svc.detector)
        svc.apply_setting('meeting.enabled', False)
        self.assertIsNone(svc.detector)

    def test_mic_blocks_are_dropped_while_dictating_or_excluded(self):
        svc = self.make()
        svc.start()
        self.assertTrue(svc._mic_allowed())
        svc.ctx.state_manager.recording = True
        self.assertFalse(svc._mic_allowed())
        svc.ctx.state_manager.recording = False
        svc.set_excluded(True)
        self.assertFalse(svc._mic_allowed())
        svc.set_excluded(False)
        svc.ctx.config_manager.values['meeting.include_me'] = False
        self.assertFalse(svc._mic_allowed())

    def test_events_topics_registered(self):
        from koli.ui.events import TOPICS
        self.assertIn('meeting', TOPICS)
        self.assertIn('meeting_turn', TOPICS)

    def test_loopback_extra_is_installable(self):
        from koli.services.system import EXTRAS
        self.assertEqual(EXTRAS['loopback'][0], 'soundcard')


class PanelPlacementTests(unittest.TestCase):
    def test_panel_docks_right_lower_half_and_clamps(self):
        from koli.ui.floating_bar import panel_origin
        area = (0, 0, 1920, 1040)
        x, y = panel_origin(area, (380, 420), 1.0, 'right-edge', None)
        self.assertEqual(x, 1920 - 380 - 6)
        self.assertGreater(y, 1040 // 2 - 1)
        self.assertLessEqual(y + 420, 1040 - 6)
        x, y = panel_origin(area, (380, 420), 1.0, 'custom', (1900, 1000))
        self.assertEqual((x, y), (1920 - 380, 1040 - 420))
        x, y = panel_origin(area, (380, 420), 1.0, 'top-left', None)
        self.assertEqual((x, y), (6, 6))


class FakeLoop:
    # A loopback stream the test drives by hand: blocks go in through on_block.
    made = []

    def __init__(self, on_block, on_error, device=None):
        self.on_block = on_block
        self.on_error = on_error
        self.device = device
        self.started = False
        self.stopped = False
        FakeLoop.made.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class ReviewFixTests(unittest.TestCase):
    # The chunker's callbacks run outside its lock: one that re-enters the
    # chunker (or takes another lock) must not deadlock the audio thread.
    def test_chunker_callbacks_run_outside_its_lock(self):
        import threading
        from koli.meeting.capture import Chunker
        chunks = []
        holder = {}

        def on_chunk(chunk):
            chunks.append(chunk)
            holder['c'].flush()
        c = Chunker('mic', lambda f: 0.9 if float(np.abs(f).mean()) > 0.1 else 0.0, on_chunk)
        holder['c'] = c

        def run():
            c.feed(np.full(16000, 0.5, dtype=np.float32), 1.0)
            c.feed(np.zeros(16000, dtype=np.float32), 2.0)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(2.0)
        self.assertFalse(t.is_alive(), 'feed deadlocked on its own lock')
        self.assertEqual(len(chunks), 1)

    # The session calls start/stop capture outside its lock, so a capture
    # callback (or anything it triggers on another thread) can read the state.
    def test_session_capture_callbacks_run_outside_its_lock(self):
        import threading
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seen = []
        holder = {}

        def start_capture(m):
            t = threading.Thread(target=lambda: seen.append(holder['sm'].state_payload()['state']), daemon=True)
            t.start()
            t.join(1.0)
            seen.append('alive' if t.is_alive() else 'finished')
        clock = FakeClock(at(30))
        sm = SessionManager(MeetingStore(Path(tmp.name)), start_capture=start_capture, stop_capture=lambda: None,
                            publish=lambda t, p: None, settings=lambda p, d=None: d, now=clock.now, schedule=clock.schedule)
        holder['sm'] = sm
        sm.start()
        self.assertEqual(seen, ['live', 'finished'])

    def _session(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        clock = FakeClock(at(30))
        self.reloads = []
        sm = SessionManager(store, start_capture=lambda m: None, stop_capture=lambda: None, publish=lambda t, p: None,
                            settings=lambda p, d=None: {'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0}.get(p, d),
                            now=clock.now, schedule=clock.schedule, on_speakers=self.reloads.append)
        return sm, store, clock

    # A chunk transcribed after its meeting ended still lands in that
    # meeting's file (nothing is dropped), never in the next meeting.
    def test_turn_of_an_ended_meeting_lands_in_its_file(self):
        sm, store, clock = self._session()
        sm.start()
        m = sm.current()
        base = started_at(m)
        sm.end()
        sm.add_turn({'meeting_id': m['id'], 't0': base + 5, 't1': base + 8, 'stream': 'mic', 'speaker': 'you',
                     'text': 'last words', 'lang': 'en'})
        saved = store.load(m['id'])
        self.assertEqual(saved['turns'][-1]['text'], 'last words')
        self.assertEqual(saved['turns'][-1]['start'], 5.0)

    def test_turn_of_the_old_meeting_never_lands_in_the_new_one(self):
        sm, store, clock = self._session()
        sm.start()
        m = sm.current()
        base = started_at(m)
        sm.new()
        sm.add_turn({'meeting_id': m['id'], 't0': base + 1, 't1': base + 2, 'stream': 'mic', 'speaker': 'you',
                     'text': 'old', 'lang': 'en'})
        self.assertEqual(sm.current()['turns'], [])
        self.assertEqual(store.load(m['id'])['turns'][-1]['text'], 'old')

    # A Meet tab sitting in the lobby must not start a meeting because YouTube
    # plays in another tab: when any tab of that browser carries a media
    # state, only tabs with one count.
    def test_lobby_tab_does_not_count_while_another_tab_plays(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 2, 'exe': 'chrome.exe', 'state': 1}]
        lobby = {'exe': 'chrome.exe', 'title': 'Meet - abc-defg-hij', 'media': '', 'hwnd': 9}
        youtube = {'exe': 'chrome.exe', 'title': 'Cat videos - YouTube', 'media': 'Audio playing', 'hwnd': 9}
        self.assertEqual(find_sources(sessions, [lobby, youtube], RULES, 'auto'), [])
        in_call = {**lobby, 'media': 'Microphone in use'}
        self.assertEqual([s['code'] for s in find_sources(sessions, [in_call, youtube], RULES, 'auto')], ['abc-defg-hij'])
        # A browser whose tabs report no media state at all still counts by title.
        self.assertEqual(len(find_sources(sessions, [lobby], RULES, 'auto')), 1)

    # Continuing the previous meeting (and splitting a resumed one) tells the
    # speaker tracker which speakers it is now working with.
    def test_speakers_reload_after_continue_previous_and_split(self):
        sm, store, clock = self._session()
        sm.on_sources([meet('abc-defg-hij')])
        sm.on_speech(4.0)
        sm.ensure_speaker({'id': 's1', 'name': 'Ilona', 'colour': 1, 'centroid': [1.0], 'count': 2})
        sm.on_sources([])
        clock.advance(2)
        sm.on_sources([])
        clock.advance(58)
        sm.on_sources([meet('zzz-zzzz-zzz')])
        sm.on_speech(4.0)
        sm.continue_previous()
        self.assertEqual([s['name'] for s in self.reloads[-1]], ['You', 'Ilona'])
        sm.split_resumed()
        self.assertEqual([s['name'] for s in self.reloads[-1]], ['You', 'Ilona'])

    def test_meeting_events_are_not_coalesced(self):
        from koli.ui.host import COALESCE
        self.assertNotIn('meeting', COALESCE)

    # meeting.model picks the online model meetings transcribe with
    # (docs/design/online-models.md), so it is shown with that picker.
    def test_meeting_model_setting_picks_an_online_model(self):
        from koli.settings import schema
        entry = schema.get('meeting.model')
        self.assertNotEqual(entry.mode, schema.HIDDEN)
        self.assertEqual(entry.control, 'stt_model')

    def _service(self, **kw):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        values = {'meeting.enabled': False, 'meeting.detect': 'auto', 'meeting.include_me': True,
                  'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0, 'meeting.language': 'auto',
                  'meeting.model': '', 'meeting.speaker_model': 'eres2net'}
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(values)
        ctx.model_registry = None
        FakeLoop.made = []
        self.probs = []

        def prob_factory():
            self.probs.append(1)
            return lambda frame: 0.9
        args = dict(store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                    embedder_factory=lambda: None, speech_prob_factory=prob_factory, loopback_available=lambda: True,
                    sessions_fn=lambda: [])
        args.update(kw)
        svc = MeetingService(ctx, **args)
        self.addCleanup(svc.shutdown)
        return svc

    # Detection end to end: a source appears, the idle listener hears speech,
    # the meeting starts, and the meeting's own streams take over.
    def test_sources_then_speech_start_a_meeting_automatically(self):
        svc = self._service()
        svc._on_sources([discord()])
        self.assertEqual(len(FakeLoop.made), 1, 'an idle listener opens while a source waits for speech')
        idle = FakeLoop.made[0]
        for i in range(40):
            idle.on_block(np.full(1600, 0.5, dtype=np.float32), 100.0 + i * 0.1)
        self.assertEqual(svc.state()['state'], 'live')
        self.assertTrue(idle.stopped)
        self.assertEqual(len(FakeLoop.made), 2)
        self.assertTrue(FakeLoop.made[1].started)
        self.assertGreaterEqual(len(self.probs), 3, 'each stream gets its own voice detector')
        with mock.patch('koli.meeting.session.END_CONFIRM_SECONDS', 0):
            svc._on_sources([])
            svc._on_sources([])         # gone on two ticks: confirmed
        self.assertIn(svc.state()['state'], ('ended', 'idle'), 'Discord hung up: the meeting ended')
        self.assertTrue(FakeLoop.made[1].stopped)

    def test_idle_listener_closes_when_the_source_goes_away(self):
        svc = self._service()
        svc._on_sources([discord()])
        svc._on_sources([])
        self.assertTrue(FakeLoop.made[0].stopped)
        self.assertEqual(svc.state()['state'], 'idle')

    # Without the loopback package nothing starts, and the problem says why.
    def test_missing_loopback_package_refuses_to_start(self):
        problems = []
        svc = self._service(loopback_available=lambda: False, report=problems.append)
        svc.start()
        self.assertEqual(svc.state()['state'], 'idle')
        self.assertIn('loopback', problems[0].lower())
        svc.apply_setting('meeting.enabled', True)
        self.assertIsNone(svc.detector)

    # Ending a meeting keeps what is still queued; it drains into the file.
    def test_end_does_not_drop_queued_chunks(self):
        svc = self._service()
        svc.start()
        svc.ctx.state_manager.processing = True      # the engine is busy, so the chunk stays queued
        svc.transcriber.submit({'audio': np.zeros(16000, dtype=np.float32), 'stream': 'mic', 't0': 1.0, 't1': 2.0,
                                'speech_s': 1.0, 'meeting_id': svc.state()['id']})
        svc.end()
        self.assertGreater(svc.transcriber.queued_seconds(), 0)


class DeviceRoutingTests(unittest.TestCase):
    # Sessions are read from every output device, each tagged with the device
    # it plays on, so a call on the headset is seen even when the monitor is
    # the Windows default.
    # The Windows probe loaded by path, so the tests run without pycaw.
    @staticmethod
    def _audio_sessions():
        import importlib.util
        path = ROOT / 'src' / 'koli' / 'platform' / 'windows' / 'audio_sessions.py'
        spec = importlib.util.spec_from_file_location('win_audio_sessions', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    class Proc:
        def __init__(self, name, pid):
            self._name, self.pid = name, pid

        def name(self):
            return self._name

    class Session:
        def __init__(self, name, pid, state):
            self.Process = DeviceRoutingTests.Proc(name, pid) if name else None
            self.State = state

    def test_sessions_carry_their_output_device(self):
        mod, Session = self._audio_sessions(), self.Session
        devices = [('Speakers (Logitech USB Headset)', 'dev-1', [Session('Discord.exe', 10, 1), Session(None, 0, 0)]),
                   ('LG ULTRAWIDE', 'dev-2', [Session('Spotify.exe', 20, 0)])]
        out = mod.active(devices_fn=lambda: devices)
        self.assertEqual(out, [{'pid': 10, 'exe': 'discord.exe', 'state': 1, 'device': 'Speakers (Logitech USB Headset)',
                                'device_id': 'dev-1', 'flow': 'render'},
                               {'pid': 20, 'exe': 'spotify.exe', 'state': 0, 'device': 'LG ULTRAWIDE', 'device_id': 'dev-2',
                                'flow': 'render'}])

    # Microphone sessions say which app holds the mic: Discord opens one the
    # second you join a call, before anyone speaks.
    def test_capture_sessions_are_marked(self):
        mod, Session = self._audio_sessions(), self.Session
        out = mod.active(devices_fn=lambda: [('Speakers', 'r1', [Session('Discord.exe', 10, 1)])],
                         capture_devices_fn=lambda: [('Microphone (BY-V20)', 'c1', [Session('Discord.exe', 10, 1)])])
        self.assertEqual(len(out), 2)
        render = next(e for e in out if e['flow'] == 'render')
        capture = next(e for e in out if e['flow'] == 'capture')
        self.assertEqual(render['device'], 'Speakers')
        self.assertEqual(capture['device'], 'Microphone (BY-V20)')
        self.assertEqual(capture['exe'], 'discord.exe')

    def test_render_only_when_capture_probe_missing(self):
        mod, Session = self._audio_sessions(), self.Session
        out = mod.active(devices_fn=lambda: [('Speakers', 'r1', [Session('Discord.exe', 10, 1)])])
        self.assertEqual([e['flow'] for e in out], ['render'])

    def test_source_names_the_device_its_sound_plays_on(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 1, 'exe': 'discord.exe', 'state': 0, 'device': 'LG ULTRAWIDE', 'device_id': 'd2'},
                    {'pid': 1, 'exe': 'discord.exe', 'state': 1, 'device': 'Speakers (Logitech USB Headset)', 'device_id': 'd1'}]
        sources = find_sources(sessions, [], RULES, 'auto')
        self.assertEqual(sources[0]['device'], 'Speakers (Logitech USB Headset)')

    def test_meeting_keeps_the_source_device(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = FakeClock(at(30))
        sm = SessionManager(MeetingStore(Path(tmp.name)), start_capture=lambda m: None, stop_capture=lambda: None,
                            publish=lambda t, p: None, settings=lambda p, d=None: d, now=clock.now, schedule=clock.schedule)
        sm.start({**discord(), 'device': 'Speakers (Logitech USB Headset)'})
        self.assertEqual(sm.current()['source']['device'], 'Speakers (Logitech USB Headset)')

    def _service(self, sessions=None, enabled=False):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        values = {'meeting.enabled': enabled, 'meeting.detect': 'auto', 'meeting.include_me': True,
                  'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0, 'meeting.language': 'auto',
                  'meeting.model': '', 'meeting.speaker_model': 'eres2net'}
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(values)
        ctx.model_registry = None
        FakeLoop.made = []
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                             embedder_factory=lambda: None, speech_prob_factory=lambda: (lambda f: 0.9),
                             loopback_available=lambda: True, sessions_fn=lambda: list(sessions or []))
        self.addCleanup(svc.shutdown)
        return svc

    # The idle listener and the meeting's loopback open on the device the
    # source plays on, not on the Windows default.
    def test_listener_and_meeting_follow_the_source_device(self):
        svc = self._service()
        src = {**discord(), 'device': 'Speakers (Logitech USB Headset)'}
        svc._on_sources([src])
        self.assertEqual(FakeLoop.made[0].device, 'Speakers (Logitech USB Headset)')
        for i in range(40):
            FakeLoop.made[0].on_block(np.full(1600, 0.5, dtype=np.float32), 100.0 + i * 0.1)
        self.assertEqual(svc.state()['state'], 'live')
        self.assertEqual([l.device for l in FakeLoop.made[1:]], ['Speakers (Logitech USB Headset)'])

    # A meeting started by hand listens on every device that has sound, and
    # on the default output when none does.
    def test_manual_start_listens_on_every_device_with_sound(self):
        sessions = [{'pid': 1, 'exe': 'discord.exe', 'state': 1, 'device': 'Headset', 'device_id': 'd1'},
                    {'pid': 2, 'exe': 'spotify.exe', 'state': 1, 'device': 'Monitor', 'device_id': 'd2'},
                    {'pid': 3, 'exe': 'x.exe', 'state': 0, 'device': 'Broadcast', 'device_id': 'd3'}]
        svc = self._service(sessions=sessions)
        svc.start()
        self.assertEqual(sorted(l.device for l in FakeLoop.made), ['Headset', 'Monitor'])
        svc.end()
        self.assertTrue(all(l.stopped for l in FakeLoop.made))
        quiet = self._service(sessions=[])
        quiet.start()
        self.assertEqual([l.device for l in FakeLoop.made], [None])

    # Installing the loopback package while the app runs turns detection on.
    def test_package_install_starts_the_detector(self):
        available = {'ok': False}
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': True, 'meeting.detect': 'auto'})
        ctx.model_registry = None
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                             embedder_factory=lambda: None, loopback_available=lambda: available['ok'],
                             report=lambda m: None)
        self.addCleanup(svc.shutdown)
        self.assertIsNone(svc.detector)
        available['ok'] = True
        svc.package_installed()
        self.assertIsNotNone(svc.detector)


class StartupLoadTests(unittest.TestCase):
    # Meeting detection waits for the app window: probing Chrome and opening
    # a loopback while WebView2 initialises delayed the main window past
    # pywebview's 10 s limit, which then never created the bubble and panel.
    def test_service_waits_for_the_ui_before_detecting(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': True, 'meeting.detect': 'auto'})
        ctx.model_registry = None
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             autostart=False)
        self.addCleanup(svc.shutdown)
        self.assertIsNone(svc.detector)
        svc.ui_ready()
        self.assertIsNotNone(svc.detector)

    # A detector tick that lands during shutdown must not open a listener
    # that nothing will ever close (seen in the log: "Listening to the output
    # of" after "Meeting detection off").
    def test_nothing_opens_after_shutdown(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False, 'meeting.detect': 'auto'})
        ctx.model_registry = None
        FakeLoop.made = []
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [])
        svc.shutdown()
        svc._on_sources([discord()])
        self.assertEqual(FakeLoop.made, [])
        svc.start()
        self.assertEqual(svc.state()['state'], 'idle')

    # Chrome's tab names say "Microphone recording" and "Camera and
    # microphone recording" (seen in a real Meet call), not "in use".
    def test_chrome_recording_suffixes_are_media_states(self):
        from koli.meeting.detector import strip_media
        self.assertEqual(strip_media('Meet - tum-xdrg-hkg - Camera and microphone recording'),
                         ('Meet - tum-xdrg-hkg', 'Camera and microphone recording'))
        self.assertEqual(strip_media('Meet - tum-xdrg-hkg - Microphone recording')[1], 'Microphone recording')
        self.assertEqual(strip_media('Meet - tum-xdrg-hkg - Camera recording')[1], 'Camera recording')

    # The same tab reported by several windows or strips is one source.
    def test_duplicate_tabs_make_one_source(self):
        from koli.meeting.detector import find_sources
        sessions = [{'pid': 2, 'exe': 'chrome.exe', 'state': 1, 'device': 'Headset', 'device_id': 'd1'}]
        tab = {'exe': 'chrome.exe', 'title': 'Meet - abc-defg-hij', 'media': 'Microphone recording', 'hwnd': 9}
        sources = find_sources(sessions, [tab, dict(tab), {**tab, 'hwnd': 10}], RULES, 'auto')
        self.assertEqual(len(sources), 1)

    # Between full scans (every 15 s) only the windows that held a tab in a
    # call are probed again, so twelve Chrome windows don't cost a second
    # every few seconds.
    def test_tab_probe_rescans_only_hot_windows_between_full_scans(self):
        import importlib.util
        path = ROOT / 'src' / 'koli' / 'platform' / 'windows' / 'browser_tabs.py'
        spec = importlib.util.spec_from_file_location('win_browser_tabs', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        probed = []
        names = {1: ['Inbox - Gmail'], 2: ['Meet - abc-defg-hij - Microphone recording'], 3: ['Docs']}
        clock = {'t': 1000.0}
        mod._browser_windows = lambda exes: [(1, 'chrome.exe'), (2, 'chrome.exe'), (3, 'chrome.exe')]
        mod._uia = lambda: object()
        mod._tab_names = lambda uia, hwnd: (probed.append(hwnd) or names[hwnd])
        mod._monotonic = lambda: clock['t']
        mod._reset_cache()
        from koli.meeting.detector import strip_media
        probe = lambda: mod.tabs(strip=strip_media)
        first = probe()
        self.assertEqual(sorted(probed), [1, 2, 3])
        self.assertEqual([t['hwnd'] for t in first if t['media']], [2])
        clock['t'] += 4.0
        probed.clear()
        second = probe()
        self.assertEqual(probed, [2], 'only the window with the call is probed again')
        self.assertEqual([t['title'] for t in second], ['Meet - abc-defg-hij'])
        clock['t'] += 16.0
        probed.clear()
        probe()
        self.assertEqual(sorted(probed), [1, 2, 3], 'a full scan after 15 s')


class FakeInputStream:
    # Stands in for sounddevice.InputStream: the test pushes blocks into the
    # callback the way the audio thread would.
    opened = []

    def __init__(self, device, samplerate, callback):
        self.device, self.samplerate, self.callback = device, samplerate, callback
        self.started = False
        self.closed = False
        FakeInputStream.opened.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def close(self):
        self.closed = True


class MeetingMicTests(unittest.TestCase):
    def test_setting_exists_with_same_as_dictation_default(self):
        import yaml
        from koli.config_manager import _resolve_platform_values
        from koli.settings import schema
        defaults = _resolve_platform_values(yaml.safe_load(
            (ROOT / 'src' / 'koli' / 'config.defaults.yaml').read_text(encoding='utf-8')))
        self.assertEqual(defaults['meeting']['input_device'], '')
        entry = schema.get('meeting.input_device')
        self.assertEqual(entry.control, 'microphone')
        self.assertEqual(schema.coerce(entry, ''), '')
        self.assertEqual(schema.coerce(entry, 'default'), 'default')
        self.assertEqual(schema.coerce(entry, '24'), 24)

    # A separate microphone for meetings: opened at its own rate, handed on
    # as 16 kHz mono, and silenced by allow() like the tap.
    def test_mic_stream_feeds_16k_mono_and_honours_allow(self):
        from koli.meeting.capture import MicStream
        FakeInputStream.opened = []
        got = []
        allowed = {'ok': True}
        opened = lambda device, rate, callback: FakeInputStream(device, rate, callback)
        stream = MicStream(24, lambda audio, when: got.append(audio), lambda: allowed['ok'],
                           on_error=lambda m: None, open_fn=opened, device_rate=lambda d: 48000)
        stream.start()
        s = FakeInputStream.opened[0]
        self.assertEqual((s.device, s.samplerate), (24, 48000))
        s.callback(np.zeros((4800, 1), dtype=np.float32), 4800, None, None)
        self.assertEqual(got[0].shape, (1600,))
        allowed['ok'] = False
        s.callback(np.zeros((4800, 1), dtype=np.float32), 4800, None, None)
        self.assertEqual(len(got), 1)
        stream.stop()
        self.assertTrue(s.closed)

    def test_mic_stream_reports_when_the_device_cannot_open(self):
        from koli.meeting.capture import MicStream
        errors = []

        def boom(device, rate, callback):
            raise RuntimeError('Error opening InputStream: Invalid device')
        stream = MicStream(99, lambda a, t: None, lambda: True, on_error=errors.append, open_fn=boom,
                           device_rate=lambda d: 48000)
        self.assertFalse(stream.start())
        self.assertIn('Invalid device', errors[0])

    def _service(self, values, mic_factory=None):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = {'meeting.enabled': False, 'meeting.detect': 'auto', 'meeting.include_me': True, 'meeting.gap_minutes': 10,
                'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0, 'meeting.language': 'auto', 'meeting.model': '',
                'meeting.speaker_model': 'eres2net', 'meeting.input_device': ''}
        base.update(values)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        self.taps = []
        ctx.state_manager.audio_recorder = type('Rec', (), {'add_tap': lambda s, f: self.taps.append(f),
                                                            'remove_tap': lambda s, f: self.taps.remove(f)})()
        ctx.config_manager = FakeConfig(base)
        ctx.model_registry = None
        FakeLoop.made = []
        self.problems = []
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name)), publish=lambda t, p: None, loopback_factory=FakeLoop,
                             embedder_factory=lambda: None, speech_prob_factory=lambda: (lambda f: 0.9),
                             loopback_available=lambda: True, sessions_fn=lambda: [], report=self.problems.append,
                             mic_stream_factory=mic_factory)
        self.addCleanup(svc.shutdown)
        # The PC running the tests may itself be in a Remote Desktop session.
        self.remote = False
        patcher = mock.patch('koli.services.meetings.desktop_session.is_remote', lambda: self.remote)
        patcher.start()
        self.addCleanup(patcher.stop)
        return svc

    def test_same_as_dictation_taps_the_recorder(self):
        svc = self._service({'meeting.input_device': ''})
        svc.start()
        self.assertEqual(len(self.taps), 1)

    def test_a_separate_device_opens_its_own_stream(self):
        made = []

        class FakeMic:
            def __init__(self, device, on_block, allow, on_error):
                self.device = device
                made.append(self)
                self.stopped = False

            def start(self):
                return True

            def stop(self):
                self.stopped = True
        svc = self._service({'meeting.input_device': 24}, mic_factory=FakeMic)
        svc.start()
        self.assertEqual([m.device for m in made], [24])
        self.assertEqual(self.taps, [])
        svc.end()
        self.assertTrue(made[0].stopped)

    # The chosen device failing to open must not cost your side of the
    # meeting: the dictation microphone is tapped instead, and you are told.
    def test_unopenable_device_falls_back_to_the_tap(self):
        class BrokenMic:
            def __init__(self, device, on_block, allow, on_error):
                self.on_error = on_error

            def start(self):
                self.on_error('Error opening InputStream: Invalid device')
                return False

            def stop(self):
                pass
        svc = self._service({'meeting.input_device': 'default'}, mic_factory=BrokenMic)
        svc.start()
        self.assertEqual(len(self.taps), 1)
        self.assertIn('Invalid device', self.problems[0])

    # Over Remote Desktop the PC's own microphones are silent: the meeting
    # taps the dictation microphone, which is on Remote Audio there.
    def test_remote_desktop_taps_the_recorder_instead_of_the_meeting_mic(self):
        made = []

        class FakeMic:
            def __init__(self, device, on_block, allow, on_error):
                made.append(device)

            def start(self):
                return True

            def stop(self):
                pass
        svc = self._service({'meeting.input_device': 24}, mic_factory=FakeMic)
        self.remote = True
        svc.start()
        self.assertEqual(made, [])
        self.assertEqual(len(self.taps), 1)


# A 4-person Meet came out as "You" and "Speaker 1": each 15 s chunk got one
# voiceprint, an average of everyone in it. The splitter finds the voices
# inside a chunk; these are its pure parts, without the model.
class SplitterProcessTests(unittest.TestCase):
    # A real worker process, with a stand-in for the model: it says one voice
    # as long as the audio, and fails or dies on request (audio of 1 or 2 samples).
    WORKER = '''
import os, sys
from koli.meeting.diarize import serve
def load():
    def diarize(samples):
        if samples.size == 1:
            raise ValueError('no model')
        if samples.size == 2:
            os._exit(3)
        return [(0.0, samples.size / 16000.0, 0)]
    return diarize
serve(load, sys.stdin.buffer, sys.stdout.buffer)
'''

    def setUp(self):
        from koli.meeting.diarize import VoiceSplitter
        self.split = VoiceSplitter([sys.executable, '-c', self.WORKER])
        self.addCleanup(self.split._stop)

    def test_voices_come_back_from_the_worker(self):
        voices = self.split(np.zeros(16000, dtype=np.float32))
        self.assertEqual(voices, [(0.0, 1.0, 0)])
        self.assertEqual(self.split(np.zeros(8000, dtype=np.float32)), [(0.0, 0.5, 0)])

    def test_the_worker_is_only_started_by_the_first_chunk(self):
        self.assertIsNone(self.split._process)
        self.split(np.zeros(160, dtype=np.float32))
        self.assertIsNotNone(self.split._process)

    def test_a_model_failure_is_that_chunks_error_and_the_worker_goes_on(self):
        with self.assertRaisesRegex(RuntimeError, 'no model'):
            self.split(np.zeros(1, dtype=np.float32))
        self.assertEqual(self.split(np.zeros(16000, dtype=np.float32)), [(0.0, 1.0, 0)])

    # A worker that left (idle, or killed) is replaced by the next chunk.
    def test_a_worker_gone_between_chunks_is_started_again(self):
        self.split(np.zeros(160, dtype=np.float32))
        gone = self.split._process
        gone.kill()
        gone.wait(timeout=5)
        self.assertEqual(self.split(np.zeros(16000, dtype=np.float32)), [(0.0, 1.0, 0)])
        self.assertIsNot(self.split._process, gone)

    def test_a_worker_that_keeps_dying_is_left_alone(self):
        from koli.meeting.diarize import MAX_WORKER_FAILURES
        for _ in range(MAX_WORKER_FAILURES):
            with self.assertRaises(EOFError):
                self.split(np.zeros(2, dtype=np.float32))
        self.assertIsNone(self.split._process)
        with self.assertRaisesRegex(RuntimeError, 'keeps failing'):
            self.split(np.zeros(16000, dtype=np.float32))
        self.assertIsNone(self.split._process)

    def test_the_transcriber_treats_a_failed_splitter_as_one_voice(self):
        from koli.meeting.speakers import SpeakerTracker
        from koli.meeting.transcriber import MeetingTranscriber
        t = MeetingTranscriber(lambda: None, lambda: False, SpeakerTracker(), lambda: 'en',
                               lambda turn: None, lambda entry, mid: None, lambda stream: None, lambda s: None)
        t.split = self.split
        self.assertEqual(t._voices_in(np.zeros(1, dtype=np.float32)), [])


class SplitByVoiceTests(unittest.TestCase):
    VOICES = [(0.0, 4.7, 1), (5.7, 10.8, 0), (11.9, 16.6, 1)]

    @staticmethod
    def piece(start, end, text):
        return {'start': start, 'end': end, 'text': text}

    def test_each_sentence_goes_to_the_voice_speaking_then(self):
        from koli.meeting.diarize import parts_by_voice
        parts = parts_by_voice([self.piece(0.0, 4.6, ' Move the release.'), self.piece(5.6, 10.9, ' I disagree.'),
                                self.piece(11.8, 16.7, ' Fine, behind a flag.')], self.VOICES)
        self.assertEqual([(p['voice'], p['text']) for p in parts],
                         [(1, 'Move the release.'), (0, 'I disagree.'), (1, 'Fine, behind a flag.')])
        self.assertEqual((parts[1]['start'], parts[1]['end']), (5.6, 10.9))

    def test_sentences_of_one_voice_in_a_row_are_one_part(self):
        from koli.meeting.diarize import parts_by_voice
        parts = parts_by_voice([self.piece(0.0, 2.0, ' One.'), self.piece(2.0, 4.5, ' Two.'),
                                self.piece(5.8, 10.0, ' Three.')], self.VOICES)
        self.assertEqual([(p['voice'], p['text']) for p in parts], [(1, 'One. Two.'), (0, 'Three.')])

    # A half-second "yes" isn't a turn of its own; it stays with its neighbour.
    def test_a_very_short_part_joins_its_neighbour(self):
        from koli.meeting.diarize import parts_by_voice
        parts = parts_by_voice([self.piece(0.0, 4.6, ' Ready?'), self.piece(5.8, 6.3, ' Yes.'),
                                self.piece(11.9, 16.5, ' Then go.')], self.VOICES)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]['text'], 'Ready? Yes. Then go.')

    # The splitter's voices as runs to send one at a time, from a real
    # WhatsApp chunk (2026-12-09): overlaps start where the earlier voice
    # ends, a 0.6 s blip joins the run after it.
    def test_voice_runs_cut_the_chunk_where_the_voice_changes(self):
        from koli.meeting.diarize import voice_runs
        voices = [(0.0, 0.6, 1), (0.4, 7.8, 0), (6.8, 10.1, 3), (8.4, 10.0, 0), (10.0, 12.5, 4), (14.4, 15.0, 4)]
        self.assertEqual([(r['voice'], r['start'], r['end']) for r in voice_runs(voices)],
                         [(0, 0.0, 7.8), (3, 7.8, 10.1), (4, 10.1, 15.0)])
        self.assertEqual(voice_runs([]), [])

    def test_a_piece_in_a_gap_goes_to_the_nearest_voice(self):
        from koli.meeting.diarize import voice_of
        self.assertEqual(voice_of(self.piece(10.9, 11.5, 'hm'), self.VOICES), 0)
        self.assertIsNone(voice_of(self.piece(1, 2, 'x'), []))

    def test_a_voice_audio_is_all_its_stretches_joined(self):
        from koli.meeting.diarize import voice_audio, voice_seconds
        audio = np.arange(17 * 16000, dtype=np.float32)
        got = voice_audio(audio, self.VOICES, 1)
        self.assertEqual(len(got), int(4.7 * 16000) + int(16.6 * 16000) - int(11.9 * 16000))
        self.assertAlmostEqual(voice_seconds(self.VOICES, 1), 4.7 + 4.7, places=5)


# Whisper makes sentences out of noise. Numbers from a real Hebrew Meet.
class BelievableTests(unittest.TestCase):
    @staticmethod
    def info(*pieces):
        return {'segments': [{'text': t, 'start': 0.0, 'end': 1.0, 'no_speech_prob': 0.0, 'avg_logprob': lp,
                              'compression_ratio': 1.2} for t, lp in pieces]}

    def test_a_short_clip_whisper_wasnt_clearly_sure_of_is_dropped(self):
        from koli.meeting.transcriber import believable_pieces
        self.assertEqual(believable_pieces("We'll see you next time.", self.info(("We'll see you next time.", -1.10)), 1.0), [])
        self.assertEqual(believable_pieces('PR in Chile.', self.info(('PR in Chile.', -0.45)), 1.2), [])

    def test_real_short_speech_is_kept(self):
        from koli.meeting.transcriber import believable_pieces
        kept = believable_pieces('כל פעם לפני שעולה גרסה.', self.info(('כל פעם לפני שעולה גרסה.', -0.09)), 1.95)
        self.assertEqual([p['text'] for p in kept], ['כל פעם לפני שעולה גרסה.'])

    def test_a_long_clip_loses_only_its_unsure_pieces(self):
        from koli.meeting.transcriber import believable_pieces
        kept = believable_pieces('x', self.info(('אני באמצע פגישה', -0.28), (' Piano Intro Bye. Tracey', -2.48)), 15.0)
        self.assertEqual([p['text'] for p in kept], ['אני באמצע פגישה'])

    def test_without_piece_numbers_the_text_is_one_piece(self):
        from koli.meeting.transcriber import believable_pieces
        self.assertEqual(believable_pieces('hello', {}, 3.0), [{'text': 'hello', 'start': 0.0, 'end': 3.0}])


# Every voice heard on a call is saved with a permanent id; meetings point to
# it, so one person can be followed through every meeting, named or not.
class VoiceBookTests(unittest.TestCase):
    def setUp(self):
        from koli.meeting.voices import VoiceBook
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'voices.json'
        self.book = VoiceBook(self.path)

    def test_a_kept_voice_has_an_id_and_is_found_after_a_restart(self):
        from koli.meeting.voices import VoiceBook
        vid = self.book.keep([1.0, 0.0, 0.0], 4, 'm1')
        self.assertRegex(vid, r'^v-[0-9a-f]{12}$')
        again = VoiceBook(self.path)
        self.assertEqual(again.match([0.9, 0.2, 0.0]), {'id': vid, 'name': ''})
        self.assertIsNone(again.match([0.0, 1.0, 0.0]), 'another voice is not this one')
        self.assertEqual(again.get(vid)['meetings'], ['m1'])

    def test_keeping_the_same_voice_again_refines_it(self):
        vid = self.book.keep([1.0, 0.0], 3, 'm1')
        self.assertEqual(self.book.keep([0.95, 0.31], 2, 'm2'), vid, 'it matches, so it is the same voice')
        v = self.book.get(vid)
        self.assertEqual((v['count'], v['meetings']), (5, ['m1', 'm2']))

    # Voices kept with another speaker model (another size) are not matched,
    # and refining one starts it over with the new model.
    def test_voices_from_another_speaker_model_are_skipped(self):
        vid = self.book.keep([1.0, 0.0], 3, 'm1')
        self.assertIsNone(self.book.match([1.0, 0.0, 0.0]))
        self.book.keep([0.0, 0.0, 1.0], 2, 'm2', voice_id=vid)
        v = self.book.get(vid)
        self.assertEqual(v['count'], 2)
        self.assertEqual(self.book.match([0.0, 0.0, 1.0])['id'], vid)

    # Seen live 2026-11-02: "Ilona" was put on a speaker in a call of Eran,
    # Elad and Avi. A saved voice only names someone the call lists.
    def test_a_voice_only_names_someone_in_the_call(self):
        from koli.meeting.voices import name_fits
        ilona = self.book.keep([1.0, 0.0, 0.0], 4, 'm1')
        self.book.set_name(ilona, 'Ilona')
        call = ['Eran Ronen', 'Elad Ronen', 'Avi Barzilay']
        self.assertIsNone(self.book.match([0.95, 0.3, 0.0], names=call))
        self.assertEqual(self.book.match([0.95, 0.3, 0.0])['id'], ilona, 'no list: as before')
        self.assertTrue(name_fits('Eran', call))
        self.assertTrue(name_fits('eran ronen', ['Eran Ronen']))
        self.assertFalse(name_fits('Eran Cohen', ['Eran Ronen']))
        self.assertTrue(name_fits('', call), 'an unnamed voice can be anyone')
        self.assertTrue(name_fits('Speaker 3', call))

    # WhatsApp names people by their contact ("ערן ג'מבו מייל"), which can't
    # be compared with the saved "Eran Ronen": the voice alone decides, from
    # a higher bar, and a voice whose name does fit still comes first.
    def test_a_name_in_another_alphabet_is_matched_by_a_strong_voice_only(self):
        from koli.meeting.voices import name_unknowable
        eran = self.book.keep([1.0, 0.0, 0.0], 40, 'm1')
        self.book.set_name(eran, 'Eran Ronen')
        call = ["ערן ג'מבו מייל", 'שחר - גמבו מייל']
        self.assertEqual(self.book.match([0.9, 0.3, 0.0], names=call)['id'], eran, '0.95: clearly him')
        self.assertIsNone(self.book.match([0.55, 0.835, 0.0], names=call), '0.55: under the higher bar')
        self.assertIsNone(self.book.match([0.7, 0.714, 0.0], first=True, names=call), '0.7: under a first chunk bar')
        self.assertTrue(name_unknowable('Eran Ronen', call))
        self.assertFalse(name_unknowable('Ilona', ['Eran Ronen']), 'same alphabet: the names decide')
        self.assertFalse(name_unknowable('Eran Ronen', None))
        self.assertFalse(name_unknowable('', call))
        # A voice saved under the call's own name fits first, even if weaker.
        shahar = self.book.keep([0.0, 1.0, 0.0], 5, 'm2')
        self.book.set_name(shahar, 'שחר - גמבו מייל')
        self.assertEqual(self.book.match([0.75, 0.66, 0.0], names=call)['id'], shahar)

    def test_a_named_speaker_is_kept_under_a_voice_of_that_name_only(self):
        ilona = self.book.keep([1.0, 0.0, 0.0], 4, 'm1')
        self.book.set_name(ilona, 'Ilona')
        eran = self.book.keep([0.97, 0.24, 0.0], 3, 'm2', names=['Eran Ronen'])
        self.assertNotEqual(eran, ilona)
        self.assertEqual(self.book.get(ilona)['count'], 4, "Ilona's voice is not changed by Eran's")

    # A meeting resumed and ended again must not count its audio twice.
    def test_the_same_meeting_counts_once(self):
        vid = self.book.keep([1.0, 0.0], 3, 'm1')
        self.book.keep([1.0, 0.0], 3, 'm1', voice_id=vid)
        self.assertEqual(self.book.get(vid)['count'], 3)

    def test_a_voice_already_in_the_meeting_is_skipped(self):
        vid = self.book.keep([1.0, 0.0], 1, 'm1')
        self.assertIsNone(self.book.match([1.0, 0.0], taken=[vid]))

    # A speaker's first chunk is a noisy sample: it needs a closer match.
    def test_a_first_chunk_needs_a_closer_match(self):
        vid = self.book.keep([1.0, 0.0], 5, 'm1')
        near = [0.55, 0.835]                                      # cosine 0.55
        self.assertEqual(self.book.match(near)['id'], vid)
        self.assertIsNone(self.book.match(near, first=True))

    def test_a_name_is_a_label_on_the_id(self):
        vid = self.book.keep([1.0, 0.0], 2, 'm1')
        self.book.set_name(vid, 'Eran')
        self.assertEqual(self.book.match([1.0, 0.0]), {'id': vid, 'name': 'Eran'})
        self.book.set_name(vid, 'Speaker 3')
        self.assertEqual(self.book.get(vid)['name'], '', "Koli's own names are never kept")

    def test_merge_and_forget(self):
        a = self.book.keep([1.0, 0.0], 3, 'm1')
        b = self.book.keep([0.0, 1.0], 1, 'm2')
        self.book.merge(b, a)
        self.assertEqual([v['id'] for v in self.book.all()], [a])
        self.assertEqual(self.book.get(a)['meetings'], ['m1', 'm2'])
        self.assertTrue(self.book.forget(a))
        self.assertFalse(self.book.forget(a))
        self.assertEqual(self.book.all(), [])


class TrackerVoicesTests(unittest.TestCase):
    @staticmethod
    def unit(*xs):
        v = np.array(xs, dtype=np.float32)
        return v / np.linalg.norm(v)

    def book(self):
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return VoiceBook(Path(tmp.name) / 'voices.json')

    # A voiceprint of you learned before 2026-10-12 came from noise-reduced,
    # boosted dictations, and any processed voice (a TV) matched it. It is
    # forgotten once, so your voice is learned again from the raw microphone;
    # other people's voices are kept.
    def test_a_voiceprint_of_you_from_processed_audio_is_forgotten(self):
        import json
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'voices.json'
        path.write_text(json.dumps({'voices': [
            {'id': 'v-you', 'name': 'You', 'count': 45, 'self': True, 'mic': 'EMEET', 'centroid': [1.0, 0.0, 0.0]},
            {'id': 'v-eran', 'name': 'Eran', 'count': 9, 'self': False, 'mic': '', 'centroid': [0.0, 1.0, 0.0]},
        ]}), encoding='utf-8')
        book = VoiceBook(path)
        self.assertIsNone(book.self_voice(mic='EMEET'))
        self.assertEqual([v['name'] for v in book.all()], ['Eran'])
        book.keep_self(self.unit(0, 0, 1), 1, mic='EMEET')
        self.assertEqual(VoiceBook(path).self_voice(mic='EMEET')[2], 1, 'the new one, learned raw, is kept')

    # Two voices the splitter heard in one chunk are two people, even when
    # their voiceprints come out close.
    def test_two_voices_of_one_chunk_are_never_one_speaker(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0, 0), 'b': self.unit(0.6, 0.8, 0)}   # cosine 0.6: would join, yet under SAME_VOICE
        t = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.30)
        first, _ = t.label('a', speech_s=4.0)
        second, _ = t.label('b', speech_s=4.0, exclude=[first])
        self.assertNotEqual(first, second)
        without = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.30)
        without.label('a', speech_s=4.0)
        self.assertEqual(without.label('b', speech_s=4.0)[0], 's1', 'without the rule it would have joined')

    def test_a_known_voice_is_linked_by_id_and_named_when_it_has_a_name(self):
        from koli.meeting.speakers import SpeakerTracker
        book = self.book()
        eran = book.keep(self.unit(1, 0, 0), 5, 'm0')
        book.set_name(eran, 'Eran')
        unnamed = book.keep(self.unit(0, 0, 1), 5, 'm0')
        vecs = {'eran': self.unit(0.95, 0.1, 0), 'other': self.unit(0, 0.1, 0.95)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], voices=book)
        sid, entry = t.label('eran', speech_s=4.0)
        self.assertEqual((entry['name'], entry['voice'], entry['voice_id']), ('Eran', 'Eran', eran))
        _, entry = t.label('other', speech_s=4.0)
        self.assertEqual((entry['name'], entry['voice_id']), ('Speaker 2', unnamed))
        self.assertNotIn('voice', entry, 'no name to take')

    # The first chunk is often too short to tell; once the voiceprint firms
    # up and matches, the speaker is linked (and named).
    def test_a_speaker_is_linked_once_its_voice_is_firm(self):
        from koli.meeting.speakers import SpeakerTracker
        book = self.book()
        shachar = book.keep(self.unit(0, 1, 0), 5, 'm0')
        book.set_name(shachar, 'Shachar')
        vecs = {'first': self.unit(0.8, 0.6, 0), 'more': self.unit(0, 1, 0)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], voices=book, similarity=0.30)
        _, entry = t.label('first', speech_s=4.0)
        self.assertEqual(entry['name'], 'Speaker 1', '0.6 is not enough for a first chunk')
        self.assertNotIn('voice_id', entry)
        t.label('more', speech_s=4.0)
        _, entry = t.label('more', speech_s=4.0)
        self.assertEqual((entry['name'], entry['voice_id']), ('Shachar', shachar))

    def test_a_name_you_gave_is_never_replaced(self):
        from koli.meeting.speakers import SpeakerTracker
        book = self.book()
        vid = book.keep(self.unit(0, 1, 0), 5, 'm0')
        book.set_name(vid, 'Shachar')
        t = SpeakerTracker(embed=lambda audio: self.unit(0, 1, 0), similarity=0.30)
        t.label('x', speech_s=4.0)
        t.rename('s1', 'Moshe')
        t.voices = book
        for _ in range(3):
            _, entry = t.label('x', speech_s=4.0)
        self.assertEqual((entry['name'], entry['voice_id']), ('Moshe', vid))


# A real Meet: the splitter cut Speaker 1 in two inside a chunk, and "two
# voices of one chunk are two people" made "Speaker 3", who never spoke
# (voiceprints 0.86 alike; the real people were 0.12-0.30 apart).
class FalseSplitTests(unittest.TestCase):
    @staticmethod
    def unit(*xs):
        v = np.array(xs, dtype=np.float32)
        return v / np.linalg.norm(v)

    def test_a_part_that_is_clearly_the_other_voice_is_not_a_new_speaker(self):
        from koli.meeting.speakers import SpeakerTracker
        vecs = {'a': self.unit(1, 0, 0), 'a_cut': self.unit(0.86, 0.51, 0), 'b': self.unit(0.3, 0.95, 0)}
        t = SpeakerTracker(embed=lambda audio: vecs[audio], similarity=0.30)
        first, _ = t.label('a', speech_s=4.0)
        self.assertEqual(t.label('a_cut', speech_s=4.0, exclude=[first])[0], first)
        self.assertNotEqual(t.label('b', speech_s=4.0, exclude=[first])[0], first, 'a different voice still splits')

    def test_merging_two_labels_moves_the_turns_and_joins_the_voiceprints(self):
        from koli.meeting.session import merge_speaker_into
        m = {'speakers': [{'id': 'you', 'name': 'You', 'colour': 0},
                          {'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0, 0.0], 'count': 3},
                          {'id': 's3', 'name': 'Speaker 3', 'colour': 3, 'centroid': [0.0, 1.0], 'count': 1}],
             'turns': [{'speaker': 's1'}, {'speaker': 's3'}, {'speaker': 'you'}]}
        self.assertTrue(merge_speaker_into(m, 's3', 's1'))
        self.assertEqual([t['speaker'] for t in m['turns']], ['s1', 's1', 'you'])
        self.assertEqual([s['id'] for s in m['speakers']], ['you', 's1'])
        self.assertEqual(m['speakers'][1]['count'], 4)
        self.assertGreater(m['speakers'][1]['centroid'][0], m['speakers'][1]['centroid'][1])
        self.assertFalse(merge_speaker_into(m, 'you', 's1'), 'You is never merged')

    # Renaming "Speaker 3" to Speaker 1's name merges them, in a saved meeting too.
    def test_renaming_to_a_name_in_the_meeting_merges_a_saved_meeting(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore, new_meeting
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False})
        ctx.model_registry = None
        store = MeetingStore(Path(tmp.name) / 'meetings')
        m = new_meeting('m1', 'Meeting', {'key': 'manual', 'app': '', 'kind': 'manual'}, at(0))
        m['speakers'] += [{'id': 's1', 'name': 'Eran', 'colour': 1, 'centroid': [1.0, 0.0], 'count': 5},
                          {'id': 's3', 'name': 'Speaker 3', 'colour': 3, 'centroid': [0.9, 0.1], 'count': 1}]
        m['turns'] = [{'start': 0, 'end': 1, 'stream': 'loopback', 'speaker': 's3', 'text': 'x', 'lang': 'en'}]
        store.save(m)
        svc = MeetingService(ctx, store=store, publish=lambda t, p: None, embedder_factory=lambda: None,
                             loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=VoiceBook(Path(tmp.name) / 'voices.json'))
        self.addCleanup(svc.shutdown)
        svc.rename_saved_speaker('m1', 's3', 'eran')
        saved = store.load('m1')
        self.assertEqual([s['id'] for s in saved['speakers'] if s['id'] != 'you'], ['s1'])
        self.assertEqual(saved['turns'][0]['speaker'], 's1')


class SessionVoiceNameTests(unittest.TestCase):
    def setUp(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sm = SessionManager(MeetingStore(Path(self.tmp.name)), start_capture=lambda m: None,
                                 stop_capture=lambda: None, publish=lambda t, p: None,
                                 settings=lambda p, d=None: d)
        self.sm.start()

    def test_a_remembered_name_replaces_only_speaker_n(self):
        self.sm.ensure_speaker({'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0], 'count': 1})
        self.sm.ensure_speaker({'id': 's2', 'name': 'Speaker 2', 'colour': 2, 'centroid': [0.0], 'count': 1})
        self.sm.rename_speaker('s2', 'Moshe')
        self.sm.ensure_speaker({'id': 's1', 'name': 'Eran', 'colour': 1, 'centroid': [1.0], 'count': 2, 'voice': 'Eran'})
        self.sm.ensure_speaker({'id': 's2', 'name': 'Eran', 'colour': 2, 'centroid': [0.0], 'count': 2, 'voice': 'Eran'})
        names = {s['id']: s['name'] for s in self.sm.meeting['speakers']}
        self.assertEqual((names['s1'], names['s2']), ('Eran', 'Moshe'))
        self.assertNotIn('voice', self.sm.meeting['speakers'][1], 'the marker is never stored')


# Who is in the call (read from Discord's window) on the meeting: the title
# names the other person, and in a 1:1 call their voice gets their name.
class CallNameTests(unittest.TestCase):
    def setUp(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock(at(30))
        settings = {'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0}
        self.sm = SessionManager(MeetingStore(Path(self.tmp.name)), start_capture=lambda m: None,
                                 stop_capture=lambda: None, publish=lambda t, p: None,
                                 settings=lambda p, d=None: settings.get(p, d), now=self.clock.now,
                                 schedule=self.clock.schedule)
        self.sm.on_sources([discord()])
        self.sm.on_speech(3.5)
        self.assertEqual(self.sm.meeting['title'], 'Discord')

    def speakers(self, *names):
        for i, name in enumerate(names, 1):
            self.sm.ensure_speaker({'id': f's{i}', 'name': name, 'colour': i, 'centroid': [float(i)], 'count': 1})

    def mid(self):
        return self.sm.meeting['id']

    def call(self, **kw):
        self.sm.set_call({'with': 'Becky', 'people': [], 'direct': True, **kw}, self.mid())

    def test_call_retitles_default_title(self):
        self.call()
        self.assertEqual(self.sm.meeting['title'], 'Discord · Becky')
        self.assertEqual(self.sm.meeting['call']['with'], 'Becky')

    def test_call_keeps_custom_title(self):
        self.sm.retitle(self.mid(), 'Planning')
        self.call()
        self.assertEqual(self.sm.meeting['title'], 'Planning')

    # Discord showing another chat, or minimized: nothing read, nothing lost.
    def test_empty_call_keeps_previous_call(self):
        self.call(people=[{'name': 'v069675', 'muted': False}])
        self.sm.set_call({}, self.mid())
        self.call()
        self.assertEqual(self.sm.meeting['call']['people'], [{'name': 'v069675', 'muted': False}])
        self.assertEqual(self.sm.meeting['title'], 'Discord · Becky')

    def test_take_call_name_picks_first_default_speaker(self):
        self.speakers('Speaker 1', 'Speaker 2')
        self.call()
        self.assertEqual(self.sm.take_call_name(self.mid()), ('s1', 'Becky'))

    # Diarization split Becky into two voices: only one gets her name.
    def test_call_name_goes_to_one_speaker_only(self):
        self.speakers('Becky', 'Speaker 2')
        self.call()
        self.assertIsNone(self.sm.take_call_name(self.mid()))

    def test_user_name_wins(self):
        self.speakers('Dana')
        self.call()
        self.assertIsNone(self.sm.take_call_name(self.mid()))

    # You renamed the voice the call named: no other voice takes the name later.
    def test_call_name_is_given_once(self):
        self.speakers('Speaker 1', 'Speaker 2')
        self.call()
        sid, name = self.sm.take_call_name(self.mid())
        self.sm.rename_speaker(sid, 'Rebecca')
        self.assertIsNone(self.sm.take_call_name(self.mid()))

    # Only a 1:1 direct-message call names a voice; a label seen elsewhere,
    # a group call or a voice channel only names the meeting.
    def test_no_voice_name_outside_a_direct_call(self):
        self.speakers('Speaker 1')
        self.call(direct=False)
        self.assertEqual(self.sm.meeting['title'], 'Discord · Becky')
        self.assertIsNone(self.sm.take_call_name(self.mid()))

    def test_no_voice_name_in_a_group_call(self):
        self.speakers('Speaker 1')
        self.call(people=[{'name': 'a', 'muted': False}, {'name': 'b', 'muted': False}, {'name': 'c', 'muted': False}])
        self.assertIsNone(self.sm.take_call_name(self.mid()))

    # A read that finishes after its meeting ended or paused touches nothing.
    def test_call_for_another_meeting_is_ignored(self):
        self.speakers('Speaker 1')
        self.sm.set_call({'with': 'Becky', 'people': [], 'direct': True}, 'another-meeting')
        self.assertNotIn('call', self.sm.meeting)
        self.assertEqual(self.sm.meeting['title'], 'Discord')
        self.call()
        self.assertIsNone(self.sm.take_call_name('another-meeting'))

    def test_no_voice_name_while_paused(self):
        self.speakers('Speaker 1')
        self.call()
        mid = self.mid()
        self.sm.on_sources([])
        self.clock.advance(2)
        self.sm.on_sources([])
        self.assertNotEqual(self.sm.state, 'live')      # Discord hung up: the meeting ended
        self.assertIsNone(self.sm.take_call_name(mid))


# One loopback chunk with two voices becomes two turns, two speakers.
class TranscriberSplitTests(unittest.TestCase):
    def test_a_chunk_with_two_voices_becomes_two_turns(self):
        from koli.meeting.transcriber import MeetingTranscriber
        from koli.meeting.speakers import SpeakerTracker
        audio = np.zeros(16000 * 12, dtype=np.float32)
        audio[16000 * 6:] = 1.0      # the second voice's stretch, so the embedder can tell them apart
        engine = FakeEngine(['Move it. I disagree.'])
        engine.transcribe_audio_info = None
        original = engine.transcribe_audio

        def transcribe(a, language=None, use_prompt=True):
            text = original(a, language, use_prompt)
            engine.last_info = {'language': 'en', 'segments': [
                {'text': ' Move it.', 'start': 0.2, 'end': 5.5, 'no_speech_prob': 0.0, 'avg_logprob': -0.1, 'compression_ratio': 1.0},
                {'text': ' I disagree.', 'start': 6.3, 'end': 11.5, 'no_speech_prob': 0.0, 'avg_logprob': -0.1, 'compression_ratio': 1.0}]}
            return text
        engine.transcribe_audio = transcribe
        embed = lambda a: np.array([1.0, 0.0]) if float(np.mean(a)) < 0.5 else np.array([0.0, 1.0])
        turns, speakers = [], []
        t = MeetingTranscriber(engine_provider=lambda: engine, is_busy=lambda: False,
                               tracker=SpeakerTracker(embed=embed), language_provider=lambda: 'auto',
                               on_turn=turns.append, on_speaker=lambda sp, mid=None: speakers.append(sp), on_pending=lambda s: None,
                               on_behind=lambda s: None, poll_s=0.01)
        t.split = lambda a: [(0.0, 5.8, 0), (6.0, 12.0, 1)]
        t.start()
        t.submit({'audio': audio, 'stream': 'loopback', 't0': 100.0, 't1': 112.0, 'speech_s': 11.0})
        deadline = time.time() + 3
        while (t.queued_seconds() > 0 or t.working or len(turns) < 2) and time.time() < deadline:
            time.sleep(0.01)
        t.stop()
        self.assertEqual([(x['speaker'], x['text']) for x in turns], [('s1', 'Move it.'), ('s2', 'I disagree.')])
        self.assertEqual((turns[1]['t0'], turns[1]['t1']), (106.3, 111.5))


# Headphones leak the call into the headset's microphone (38 dB under it in a
# real Meet); Whisper turned that into "You" sentences nobody said. A leak is
# far quieter than the call and rises and falls with it; your voice isn't.
class LeakTests(unittest.TestCase):
    @staticmethod
    def call_and_steps(seconds=10.0, seed=1):
        from koli.meeting.transcriber import STEP_S
        rng = np.random.default_rng(seed)
        n = int(seconds / STEP_S)
        # Speech-like loudness: words and pauses, around -18 dB.
        call_db = np.where(rng.random(n) < 0.6, -18 + rng.normal(0, 3, n), -55 + rng.normal(0, 2, n))
        times = 1000.0 + np.arange(n) * STEP_S
        return list(zip(times.tolist(), call_db.tolist())), call_db

    def test_the_call_heard_faintly_by_the_mic_is_a_leak(self):
        from koli.meeting.transcriber import is_leak, STEP_S
        call, call_db = self.call_and_steps()
        mic = (np.roll(call_db, 1) - 38).astype(np.float32)   # 38 dB under, 50 ms late
        self.assertTrue(is_leak(mic, 1000.0, call))

    def test_your_own_voice_is_not_a_leak_even_when_quiet(self):
        from koli.meeting.transcriber import is_leak
        call, _ = self.call_and_steps(seed=1)
        _, own = self.call_and_steps(seed=2)          # speech of its own, not following the call
        self.assertFalse(is_leak((own - 33).astype(np.float32), 1000.0, call), 'a very low mic, own words')
        self.assertFalse(is_leak((own + 5).astype(np.float32), 1000.0, call), 'talking over the call')

    def test_without_call_audio_nothing_is_a_leak(self):
        from koli.meeting.transcriber import is_leak
        _, own = self.call_and_steps()
        self.assertFalse(is_leak(own.astype(np.float32), 1000.0, []))

    def test_loudness_steps_are_50_ms(self):
        from koli.meeting.transcriber import loudness_steps
        steps = loudness_steps(np.full(16000, 0.1, dtype=np.float32))
        self.assertEqual(len(steps), 20)
        self.assertAlmostEqual(float(steps[0]), -20.0, places=1)


# "So great, Ilona, please send" leaked into the headset mic and came out
# "So we're going to be sending someone to DC": too garbled for the text
# check, too short for the loudness one, but it sounds like Eran, not you.
class YouVoiceTests(unittest.TestCase):
    @staticmethod
    def unit(*xs):
        v = np.array(xs, dtype=np.float32)
        return v / np.linalg.norm(v)

    def test_unknown_you_drops_only_what_clearly_sounds_like_the_call(self):
        from koli.meeting.transcriber import sounds_like_you
        eran = self.unit(1, 0, 0)
        self.assertFalse(sounds_like_you(self.unit(0.9, 0.3, 0.3), None, [eran]))
        self.assertTrue(sounds_like_you(self.unit(0.2, 0.98, 0), None, [eran]))
        self.assertTrue(sounds_like_you(self.unit(0.9, 0.3, 0), None, []), 'no call speakers yet: keep')

    def test_known_you_keeps_what_sounds_more_like_you(self):
        from koli.meeting.transcriber import sounds_like_you
        eran, you = self.unit(1, 0, 0), self.unit(0, 1, 0)
        self.assertTrue(sounds_like_you(self.unit(0.5, 0.86, 0), you, [eran]))
        self.assertFalse(sounds_like_you(self.unit(0.86, 0.5, 0), you, [eran]))

    def test_your_voice_is_kept_apart_from_remote_voices(self):
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        book = VoiceBook(Path(tmp.name) / 'voices.json')
        mine = book.keep_self([0.0, 1.0], 4, 'm1')
        self.assertIsNone(book.match([0.0, 1.0]), 'a remote speaker is never you')
        vid, print_, count = book.self_voice()
        self.assertEqual((vid, count), (mine, 4))
        book.keep_self([0.0, 1.0], 4, 'm1')
        self.assertEqual(book.self_voice()[2], 4, 'a meeting counts once')
        self.assertTrue(next(v for v in book.all() if v['id'] == mine)['self'])

    # Every microphone hears you differently: one voiceprint each.
    def test_your_voice_is_kept_per_microphone(self):
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        book = VoiceBook(Path(tmp.name) / 'voices.json')
        emeet = book.keep_self([1.0, 0.0], 1, mic='Microphone (EMEET Piko+)')
        headset = book.keep_self([0.0, 1.0], 1, mic='Microphone (Logitech USB Headset)')
        self.assertNotEqual(emeet, headset)
        book.keep_self([1.0, 0.0], 1, mic='Microphone (EMEET Piko+)')      # dictations always add
        self.assertEqual(book.self_voice(mic='Microphone (EMEET Piko+)')[2], 2)
        self.assertEqual(book.self_voice(mic='Microphone (Logitech USB Headset)')[2], 1)
        self.assertIsNone(book.self_voice(mic='Microphone (NVIDIA Broadcast)'))

    # Auto-dictation's check: nothing is judged until 3 hotkey dictations
    # taught your voice on that microphone.
    def test_dictation_voice_check_waits_for_three_samples(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False})
        ctx.model_registry = None
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name) / 'meetings'), publish=lambda t, p: None,
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=VoiceBook(Path(tmp.name) / 'voices.json'))
        self.addCleanup(svc.shutdown)
        you, tv = self.unit(1, 0, 0), self.unit(0.1, 1, 0)
        svc.tracker.embed = lambda audio: you if float(audio[0]) == 1.0 else tv
        mine, other = np.ones(16000 * 2, dtype=np.float32), np.full(16000 * 2, 2.0, dtype=np.float32)
        mic = 'Microphone (EMEET Piko+)'
        svc.learn_my_voice(mine, mic)
        svc.learn_my_voice(mine, mic)
        self.assertIsNone(svc.my_voice_similarity(other, mic), 'two samples: not judged yet')
        svc.learn_my_voice(mine, mic)
        self.assertGreater(svc.my_voice_similarity(mine, mic), 0.9)
        self.assertLess(svc.my_voice_similarity(other, mic), 0.2)
        self.assertIsNone(svc.my_voice_similarity(other, 'Microphone (Logitech USB Headset)'), 'another mic is unknown')

    # The Settings voice check reports more than a score: how many dictations
    # taught your voice there, and whether the voice model is ready.
    def test_my_voice_status_says_why_there_is_no_score(self):
        from koli.services.meetings import MY_VOICE_MIN, MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False})
        ctx.model_registry = None
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name) / 'meetings'), publish=lambda t, p: None,
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=VoiceBook(Path(tmp.name) / 'voices.json'))
        self.addCleanup(svc.shutdown)
        mic, clip = 'Microphone (EMEET Piko+)', np.ones(16000 * 2, dtype=np.float32)
        status = svc.my_voice_status(clip, mic, wait_s=0)
        self.assertEqual((status['ready'], status['score']), (False, None), 'no voice model yet')
        svc.tracker.embed = lambda audio: self.unit(1, 0, 0)
        status = svc.my_voice_status(clip, mic, wait_s=0)
        self.assertEqual((status['ready'], status['learned'], status['needed'], status['score']),
                         (True, 0, MY_VOICE_MIN, None))
        for _ in range(3):
            svc.learn_my_voice(clip, mic)
        status = svc.my_voice_status(clip, mic, wait_s=0)
        self.assertEqual(status['learned'], 3)
        self.assertGreater(status['score'], 0.9)

    # The transcriber: a chunk over a silent call teaches your voice; one over
    # a talking call that sounds like Eran is left out before Whisper runs.
    def transcribe_chunks(self, chunks, call_loud, you=None):
        from koli.meeting.transcriber import MeetingTranscriber
        from koli.meeting.speakers import SpeakerTracker
        vecs = {1.0: self.unit(0, 1, 0), 2.0: self.unit(0.95, 0.31, 0)}    # 1 = you, 2 = Eran leaking
        tracker = SpeakerTracker(embed=lambda a: vecs[float(a[0])])
        tracker.load([{'id': 's1', 'name': 'Eran', 'colour': 1, 'centroid': [1.0, 0.0, 0.0], 'count': 5}])
        engine = FakeEngine(['text'] * len(chunks))
        turns = []
        t = MeetingTranscriber(engine_provider=lambda: engine, is_busy=lambda: False, tracker=tracker,
                               language_provider=lambda: 'auto', on_turn=turns.append, on_speaker=lambda s: None,
                               on_pending=lambda s: None, on_behind=lambda s: None, poll_s=0.01)
        t.set_you(you)
        level = 0.3 if call_loud else 0.0
        t.note_call(np.full(16000 * 20, level, dtype=np.float32), 120.0)
        t.start()
        for marker, t0 in chunks:
            t.submit({'audio': np.full(16000 * 3, marker, dtype=np.float32), 'stream': 'mic', 't0': t0, 't1': t0 + 3})
        deadline = time.time() + 3
        while (t.queued_seconds() > 0 or t.working) and time.time() < deadline:
            time.sleep(0.01)
        t.stop()
        return t, turns, engine

    def test_over_a_silent_call_your_voice_is_learned(self):
        t, turns, _ = self.transcribe_chunks([(1.0, 101.0), (1.0, 105.0), (1.0, 109.0)], call_loud=False)
        self.assertEqual(len(turns), 3)
        print_, count = t.you_learned()
        self.assertEqual(count, 3)
        self.assertGreater(print_[1], 0.99)

    def test_over_a_talking_call_a_leak_that_sounds_like_eran_is_left_out(self):
        t, turns, engine = self.transcribe_chunks([(2.0, 101.0), (1.0, 105.0)], call_loud=True, you=self.unit(0, 1, 0))
        self.assertEqual(len(turns), 1, 'only your own chunk')
        self.assertEqual(len(engine.calls), 1, 'Whisper never ran on the leak')
        self.assertIsNone(t.you_learned(), 'nothing is learned while the call talks')


class MicMuteTests(unittest.TestCase):
    def make(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False})
        ctx.model_registry = None
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name) / 'meetings'), publish=lambda t, p: None,
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=VoiceBook(Path(tmp.name) / 'voices.json'))
        self.addCleanup(svc.shutdown)
        return svc

    # One key mutes the microphone in Windows (for the meeting app too) and
    # leaves you out of the meeting; again undoes both.
    def test_mute_toggles_the_microphone_and_exclude_me_together(self):
        import unittest.mock as mock
        svc = self.make()
        state = {'muted': False}
        with mock.patch.object(svc, '_mic_name', return_value='Microphone (Logitech USB Headset)'), \
                mock.patch('koli.platform.media.mic_muted', side_effect=lambda n: state['muted']), \
                mock.patch('koli.platform.media.set_mic_muted',
                           side_effect=lambda n, on: state.update(muted=on) or True):
            self.assertTrue(svc.toggle_mic_mute())
            self.assertTrue(state['muted'])
            self.assertTrue(svc.session.excluded)
            self.assertFalse(svc.toggle_mic_mute())
            self.assertFalse(svc.session.excluded)

    def test_an_unknown_microphone_changes_nothing(self):
        import unittest.mock as mock
        svc = self.make()
        with mock.patch.object(svc, '_mic_name', return_value=None):
            self.assertIsNone(svc.toggle_mic_mute())
        self.assertFalse(svc.session.excluded)


# meeting.keep_audio: off by default; on, each chunk is a WAV beside the
# meeting, and deleting the meeting deletes it.
class KeepAudioTests(unittest.TestCase):
    def test_kept_audio_is_a_wav_per_chunk_and_goes_with_the_meeting(self):
        import wave
        from koli.meeting.store import MeetingStore, new_meeting
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        store.save(new_meeting('m1', 'Meeting', {'key': 'manual', 'app': '', 'kind': 'manual'}, at(0)))
        path = store.save_audio('m1', {'t0': 1700000000.5, 'stream': 'loopback',
                                       'audio': np.full(16000, 0.25, dtype=np.float32)})
        self.assertEqual(path.name, '1700000000.50-loopback.wav')
        with wave.open(str(path)) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (16000, 1, 16000))
        self.assertEqual([h['id'] for h in store.list()], ['m1'], 'the audio folder is not a meeting')
        self.assertTrue(store.delete('m1'))
        self.assertFalse(store.audio_dir('m1').exists())

    def test_the_service_keeps_audio_only_when_asked(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        values = {'meeting.enabled': False, 'meeting.keep_audio': False}
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(values)
        ctx.model_registry = None
        store = MeetingStore(Path(tmp.name) / 'meetings')
        svc = MeetingService(ctx, store=store, publish=lambda t, p: None, embedder_factory=lambda: None,
                             loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=VoiceBook(Path(tmp.name) / 'voices.json'))
        self.addCleanup(svc.shutdown)
        chunk = {'meeting_id': 'm1', 't0': 5.0, 'stream': 'mic', 'audio': np.zeros(1600, dtype=np.float32)}
        svc._keep_audio(chunk)
        self.assertFalse(store.audio_dir('m1').exists())
        values['meeting.keep_audio'] = True
        svc._keep_audio(chunk)
        self.assertEqual([p.name for p in store.audio_dir('m1').iterdir()], ['5.00-mic.wav'])


# While a Discord meeting runs, the service reads who is in the call and
# names the meeting and the far-end voice from it.
class CallPollTests(unittest.TestCase):
    def make(self, source):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False, 'meeting.include_me': True, 'meeting.language': 'auto',
                                         'meeting.speaker_model': 'eres2net', 'meeting.segmentation_model': '',
                                         'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0})
        ctx.model_registry = None
        fake_loopback = type('L', (), {'start': lambda s: None, 'stop': lambda s: None})
        # Meetings in a subfolder: saved voices go beside it, inside tmp.
        svc = MeetingService(ctx, store=MeetingStore(Path(tmp.name) / 'meetings'), publish=lambda t, p: None,
                             loopback_factory=lambda on_block, on_error, device=None: fake_loopback(),
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             call_people_fn=lambda exe: {})
        self.addCleanup(svc.shutdown)
        svc.session.on_sources([source])
        svc.session.on_speech(3.5)
        self.assertEqual(svc.session.state, 'live')
        return svc

    def test_poll_call_names_far_end(self):
        svc = self.make(discord())
        svc.session.ensure_speaker({'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0], 'count': 1})
        svc._poll_call(read=lambda exe: {'with': 'Becky', 'people': [], 'direct': True})
        names = {s['id']: s['name'] for s in svc.session.meeting['speakers']}
        self.assertEqual(names['s1'], 'Becky')
        self.assertEqual(svc.session.meeting['title'], 'Discord · Becky')

    # Naming from the call stays in the meeting: voices are saved when it
    # ends, by the "Remember voices" rules (setting, enough audio).
    def test_poll_call_saves_no_voice(self):
        svc = self.make(discord())
        svc.tracker.embed = lambda audio: np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
        sid, entry = svc.tracker.label(np.zeros(16000 * 4), speech_s=4.0)
        svc.session.ensure_speaker(entry)
        svc._poll_call(read=lambda exe: {'with': 'Becky', 'people': [], 'direct': True})
        self.assertEqual(svc.voices.all(), [])
        self.assertEqual(svc.tracker.export()[0]['name'], 'Becky')

    # The meeting stopped while the window was being read: nothing lands.
    def test_poll_call_stopped_during_read(self):
        import threading
        svc = self.make(discord())
        stop = threading.Event()

        def read(exe):
            stop.set()
            return {'with': 'Becky', 'people': [], 'direct': True}
        svc._poll_call(read=read, stop=stop)
        self.assertEqual(svc.session.meeting['title'], 'Discord')

    # Microphone sessions say who is in a call; the call is still recorded
    # from output devices only, never from your own microphone.
    def test_output_devices_ignore_microphones(self):
        svc = self.make(discord())
        svc._sessions_fn = lambda: [{'exe': 'discord.exe', 'state': 1, 'flow': 'capture', 'device': 'Microphone (BY-V20)'},
                                    {'exe': 'python.exe', 'state': 1, 'flow': 'capture', 'device': 'Microphone (BY-V20)'},
                                    {'exe': 'discord.exe', 'state': 1, 'flow': 'render', 'device': 'Speakers'}]
        self.assertEqual(svc._output_devices({'source': {'device': ''}}), ['Speakers'])

    def test_poll_call_skips_other_apps(self):
        svc = self.make({**discord(), 'key': 'zoom.exe', 'app': 'zoom.exe'})
        asked = []
        svc._poll_call(read=lambda exe: asked.append(exe) or {})
        self.assertEqual(asked, [])

    def test_poll_call_survives_errors(self):
        svc = self.make(discord())
        title = svc.session.meeting['title']

        def broken(exe):
            raise RuntimeError('window gone')
        svc._poll_call(read=broken)
        self.assertEqual(svc.session.meeting['title'], title)


class ServiceVoicesTests(unittest.TestCase):
    def make(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.voices import VoiceBook
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig({'meeting.enabled': False, 'meeting.include_me': True, 'meeting.language': 'auto',
                                         'meeting.speaker_model': 'eres2net', 'meeting.segmentation_model': ''})
        ctx.model_registry = None
        self.book = VoiceBook(Path(tmp.name) / 'voices.json')
        self.store = MeetingStore(Path(tmp.name) / 'meetings')
        fake_loopback = type('L', (), {'start': lambda s: None, 'stop': lambda s: None})
        svc = MeetingService(ctx, store=self.store, publish=lambda t, p: None,
                             loopback_factory=lambda on_block, on_error, device=None: fake_loopback(),
                             embedder_factory=lambda: None, loopback_available=lambda: True, sessions_fn=lambda: [],
                             voices=self.book)
        self.addCleanup(svc.shutdown)
        return svc

    # Three chunks of one voice, one of another (too thin to keep).
    def speak(self, svc, vec, times):
        svc.tracker.embed = lambda audio: np.asarray(vec, dtype=np.float32)
        for _ in range(times):
            sid, entry = svc.tracker.label(np.zeros(16000 * 4), speech_s=4.0)
            if entry:
                svc.session.ensure_speaker(entry)
        return sid

    # One person twice: "Eran" from his saved voice before Meet named
    # anyone, "Eran Ronen" from Meet after. Meet's name is the one kept.
    def test_a_merge_keeps_the_name_meet_gave(self):
        svc = self.make()
        meeting = {'id': 'm', 'speakers': [
            {'id': 's1', 'name': 'Eran', 'count': 30, 'centroid': [1.0, 0.0, 0.0]},
            {'id': 's2', 'name': 'Eran Ronen', 'count': 5, 'centroid': [0.99, 0.1, 0.0], 'named_by_app': True},
            {'id': 's3', 'name': 'Speaker 3', 'count': 50, 'centroid': [0.0, 1.0, 0.0]},
        ], 'turns': [{'speaker': 's1', 'text': 'a'}, {'speaker': 's2', 'text': 'b'}]}
        self.assertTrue(svc._merge_twins(meeting))
        self.assertEqual([s['name'] for s in meeting['speakers']], ['Eran Ronen', 'Speaker 3'])
        self.assertEqual({t['speaker'] for t in meeting['turns']}, {'s2'})

    # During a call that lists its people, the tracker only takes saved
    # voices of those people.
    def test_the_tracker_asks_for_the_calls_people(self):
        svc = self.make()
        ilona = self.book.keep([1.0, 0.0, 0.0], 4, 'm0')
        self.book.set_name(ilona, 'Ilona')
        svc.start()
        svc.session.set_call({'people': [{'name': 'Eran Ronen'}, {'name': 'Avi Barzilay'}]}, svc.session.meeting['id'])
        sid = self.speak(svc, [0.98, 0.2, 0.0], 3)
        names = {s['id']: s['name'] for s in svc.session.meeting['speakers']}
        self.assertNotEqual(names.get(sid), 'Ilona')

    # A voice named during the meeting (from the call, say) is saved under
    # that name when the meeting ends, if it had none yet.
    def test_ending_a_meeting_names_a_new_voice_from_its_speaker(self):
        svc = self.make()
        svc.start()
        sid = self.speak(svc, [1.0, 0.0, 0.0], 3)
        svc.session.rename_speaker(sid, 'Becky')
        svc.end()
        self.assertEqual([v['name'] for v in self.book.all()], ['Becky'])

    # When a meeting ends every voice in it is saved with an id, the meeting
    # file points to it, and the next meeting links the same voice to it.
    def test_ending_a_meeting_saves_its_voices_for_the_next_one(self):
        svc = self.make()
        svc.start()
        meeting_id = svc.session.meeting['id']
        self.speak(svc, [1.0, 0.0, 0.0], 3)
        self.speak(svc, [0.0, 1.0, 0.0], 1)
        svc.end()
        saved = [s for s in self.store.load(meeting_id)['speakers'] if s['id'] != 'you']
        self.assertRegex(saved[0]['voice_id'], r'^v-[0-9a-f]{12}$')
        self.assertNotIn('voice_id', saved[1], 'one chunk is too thin to keep')
        self.assertEqual([v['id'] for v in svc.voices_list()], [saved[0]['voice_id']])
        svc.start()
        sid = self.speak(svc, [0.97, 0.2, 0.0], 1)
        linked = next(s for s in svc.session.meeting['speakers'] if s['id'] == sid)
        self.assertEqual(linked['voice_id'], saved[0]['voice_id'])

    # Two labels that are one voice (the splitter cut a person in two) are
    # merged before the voices are saved.
    def test_labels_that_are_one_voice_merge_when_the_meeting_ends(self):
        svc = self.make()
        svc.start()
        meeting_id = svc.session.meeting['id']
        m = svc.session.meeting
        m['speakers'] += [{'id': 's1', 'name': 'Speaker 1', 'colour': 1, 'centroid': [1.0, 0.0], 'count': 9},
                          {'id': 's3', 'name': 'Speaker 3', 'colour': 3, 'centroid': [0.86, 0.51], 'count': 3}]
        m['turns'] = [{'start': 0, 'end': 1, 'stream': 'loopback', 'speaker': 's3', 'text': 'x', 'lang': 'en'}]
        svc.end()
        saved = self.store.load(meeting_id)
        self.assertEqual([s['id'] for s in saved['speakers'] if s['id'] != 'you'], ['s1'])
        self.assertEqual(saved['turns'][0]['speaker'], 's1')
        self.assertEqual(len(svc.voices_list()), 1)

    def test_naming_a_speaker_names_its_voice(self):
        svc = self.make()
        svc.start()
        sid = self.speak(svc, [1.0, 0.0, 0.0], 2)
        svc.rename_speaker(sid, 'Eran')
        voices = svc.voices_list()
        self.assertEqual([v['name'] for v in voices], ['Eran'])
        self.assertEqual(self.book.match([0.9, 0.1, 0.0])['name'], 'Eran')
        self.assertTrue(svc.forget_voice(voices[0]['id']))
        self.assertEqual(svc.voices_list(), [])

    def test_voices_are_not_saved_when_turned_off(self):
        svc = self.make()
        svc.ctx.config_manager.values['meeting.remember_voices'] = False
        svc.start()
        self.speak(svc, [1.0, 0.0, 0.0], 3)
        svc.end()
        self.assertEqual(svc.voices_list(), [])



# ── AI summaries and summary templates (docs/design/meeting-summary.md) ─────

BOARD_FILE = '''---
id: weekly
name: Weekly sync
description: Short weekly notes.
language: meeting
title:
  mode: generated
date: date
blocks: [header, tldr, sections, next_meeting]
---
Write weekly notes.

{{common_rules}}

## What to return

```json
{"version": 1, "template": "weekly", "title": "", "tldr": [], "sections": [], "next_meeting": []}
```
'''


def summary_meeting(turns=None, lang='he'):
    turns = turns if turns is not None else [
        {'start': 0.0, 'end': 40.0, 'speaker': 'you', 'text': 'שלום לכולם בואו נתחיל עם התקציב', 'lang': lang},
        {'start': 41.0, 'end': 90.0, 'speaker': 's1', 'text': 'אני מציע לקצץ בשיווק עד סוף הרבעון', 'lang': lang},
        {'start': 91.0, 'end': 130.0, 'speaker': 'you', 'text': 'מסכים, עומר שולח תחזית מעודכנת', 'lang': lang},
        {'start': 131.0, 'end': 170.0, 'speaker': 's1', 'text': 'okay', 'lang': 'en'},
    ]
    return {'id': '2026-10-20-100000', 'title': 'Meeting', 'started_at': '2026-10-20T10:00:00+03:00',
            'ended_at': '2026-10-20T10:03:00+03:00', 'source': None,
            'speakers': [{'id': 'you', 'name': 'You', 'colour': 0}, {'id': 's1', 'name': 'Omer', 'colour': 1}],
            'turns': turns, 'screenshots': [{'at': 95.0, 'image': 'a.png', 'caption': 'Budget sheet'}], 'gaps': []}


class FakeResult:
    def __init__(self, text='', error='', provider='codex', model='gpt-test'):
        self.text, self.error, self.provider, self.model = text, error, provider, model

    @property
    def ok(self):
        return bool(self.text) and not self.error


class FakeAI:
    """llm.complete stand-in: answers in turn, remembers what it was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, feature, messages, json=False, on_text=None):
        self.calls.append((feature, messages, json))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(a):        # a model taking its time: gets to write, and to be stopped
            a = a(on_text)
        return a if isinstance(a, FakeResult) else FakeResult(a)


class SummaryTemplateTests(unittest.TestCase):
    def lib(self):
        from koli.meeting.summary_templates import TemplateLibrary
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        return TemplateLibrary(self.root / 'mine', skill_dir=self.root / 'skill')

    def test_builtins_load_and_pass_the_check(self):
        from koli.meeting.summary_templates import problems
        found = self.lib().all()
        self.assertIn('standard', found)
        self.assertIn('board-meeting', found)
        for t in found.values():
            self.assertEqual(problems(t), [], t['id'])
        self.assertEqual(found['board-meeting']['title']['choices'][0], 'Board Meeting Summary')

    def test_prompt_fills_the_shared_rules_and_the_language(self):
        lib = self.lib()
        prompt = lib.prompt(lib.get('board-meeting'), 'Hebrew (he)')
        self.assertNotIn('{{common_rules}}', prompt)
        self.assertIn('Every statement must come from the transcript', prompt)
        self.assertIn('Write the report in Hebrew (he)', prompt)

    def test_save_copy_and_delete_the_users_own(self):
        from koli.meeting.summary_templates import TemplateError
        lib = self.lib()
        t = lib.save(BOARD_FILE)
        self.assertEqual(t['id'], 'weekly')
        self.assertEqual(lib.all()['weekly']['origin'], 'mine')
        text = lib.copy_text('weekly', lib.free_id('Weekly sync'), 'Weekly: sync')
        self.assertIn('id: weekly-sync', text)
        self.assertIn("name: 'Weekly: sync'", text)
        lib.save(text)
        self.assertIn('weekly-sync', lib.all())
        lib.delete('weekly')
        self.assertNotIn('weekly', lib.all())
        with self.assertRaises(TemplateError):
            lib.delete('standard')

    def test_save_refuses_unknown_blocks(self):
        from koli.meeting.summary_templates import TemplateError
        with self.assertRaises(TemplateError) as e:
            self.lib().save(BOARD_FILE.replace('next_meeting]', 'charts]'))
        self.assertIn('"charts"', str(e.exception))

    def test_renamed_on_save_removes_the_old_file(self):
        lib = self.lib()
        lib.save(BOARD_FILE)
        lib.save(BOARD_FILE.replace('id: weekly', 'id: weekly-notes'), replaces='weekly')
        self.assertEqual(sorted(p.stem for p in (self.root / 'mine').glob('*.md')), ['weekly-notes'])

    def test_a_users_copy_replaces_a_builtin_and_skill_templates_show(self):
        lib = self.lib()
        (self.root / 'skill').mkdir()
        (self.root / 'skill' / 'weekly.md').write_text(BOARD_FILE, encoding='utf-8')
        lib.save(BOARD_FILE.replace('id: weekly', 'id: standard').replace('name: Weekly sync', 'name: My brief'))
        found = lib.all()
        self.assertEqual(found['weekly']['origin'], 'skill')
        self.assertEqual(found['standard']['name'], 'My brief')
        self.assertTrue(found['standard']['builtin_copy'])

    def test_a_broken_file_is_skipped(self):
        lib = self.lib()
        (self.root / 'mine').mkdir()
        (self.root / 'mine' / 'bad.md').write_text('no header here', encoding='utf-8')
        self.assertNotIn('bad', lib.all())
        self.assertIn('standard', lib.all())


class SummarizeTests(unittest.TestCase):
    def lib(self):
        from koli.meeting.summary_templates import TemplateLibrary
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return TemplateLibrary(Path(tmp.name), skill_dir=None)

    def test_meeting_language_is_the_language_of_most_words(self):
        from koli.meeting.summarize import meeting_language
        self.assertEqual(meeting_language(summary_meeting()), 'he')
        english = summary_meeting([{'start': 0, 'end': 5, 'speaker': 'you', 'text': 'hello there all of you'}])
        self.assertEqual(meeting_language(english), 'en')

    def test_language_asked_then_template_then_setting_then_meeting(self):
        from koli.meeting.summarize import choose_language
        m = summary_meeting()
        self.assertEqual(choose_language(m, {'language': 'meeting'}), 'he')
        self.assertEqual(choose_language(m, {'language': 'meeting'}, setting='en'), 'en')
        self.assertEqual(choose_language(m, {'language': 'fr'}, setting='en'), 'fr')
        self.assertEqual(choose_language(m, {'language': 'fr'}, asked='de', setting='en'), 'de')

    def test_the_meeting_text_has_ids_seconds_and_screenshots(self):
        from koli.meeting.summarize import meeting_text
        text = meeting_text(summary_meeting())
        self.assertIn('- s1: Omer', text)
        self.assertIn('[41] s1 (Omer): אני מציע', text)
        self.assertIn('[95] SCREENSHOT: Budget sheet', text)
        self.assertLess(text.index('[91]'), text.index('[95] SCREENSHOT'))

    def test_a_board_summary_is_tidied(self):
        from koli.meeting.summarize import summarize
        answer = ('{"title": "Our budget talk", "participants": {"s1": "Omer Cohen", "s9": "Ghost"}, '
                  '"agenda": [{"title": "Budget", "discussion": ["Over plan"], '
                  '"decisions": ["Cut marketing"], "action_items": [{"task": "Send forecast", "owner": "Omer", "status": "soon"}]}], '
                  '"next_meeting": ["Second office"]}')
        ai = FakeAI(answer)
        b = summarize(summary_meeting(), self.lib(), 'board-meeting', ai)
        self.assertEqual(ai.calls[0][0], 'meetings')
        self.assertTrue(ai.calls[0][2])
        self.assertEqual(b['title'], 'Board Meeting Summary')
        self.assertEqual(b['template'], 'board-meeting')
        self.assertEqual(b['language'], 'he')
        self.assertEqual(b['participants'], {'s1': 'Omer Cohen'})
        self.assertEqual(b['agenda'][0]['id'], '1')
        self.assertEqual(b['agenda'][0]['decisions'][0], {'text': 'Cut marketing', 'id': 'D1'})
        action = b['agenda'][0]['action_items'][0]
        self.assertEqual((action['id'], action['status'], action['due']), ('A1', 'do_now', None))
        self.assertEqual(b['next_meeting'][0]['text'], 'Second office')
        self.assertIn('codex/gpt-test', b['generator'])
        self.assertEqual(b['date'], '2026-10-20')

    def test_errors_from_the_ai_and_empty_answers_are_reported(self):
        from koli.meeting.summarize import SummaryError, summarize
        with self.assertRaises(SummaryError) as e:
            summarize(summary_meeting(), self.lib(), 'standard', FakeAI(FakeResult(error='No AI model chosen')))
        self.assertIn('No AI model chosen', str(e.exception))
        with self.assertRaises(SummaryError):
            summarize(summary_meeting(), self.lib(), 'standard', FakeAI('{"title": "x"}'))
        with self.assertRaises(SummaryError):
            summarize(summary_meeting(turns=[]), self.lib(), 'standard', FakeAI('{}'))

    def test_worth_summarizing_needs_length_and_turns(self):
        from koli.meeting.summarize import worth_summarizing
        self.assertTrue(worth_summarizing(summary_meeting(), 2))
        self.assertFalse(worth_summarizing(summary_meeting(), 5))
        self.assertFalse(worth_summarizing(summary_meeting(summary_meeting()['turns'][:2]), 0))

    def test_a_template_draft_gets_one_more_try_and_a_free_id(self):
        from koli.meeting.summarize import draft_template
        bad = BOARD_FILE.replace('next_meeting]', 'charts]')
        ai = FakeAI('```markdown\n' + bad + '\n```', 'Here it is:\n' + BOARD_FILE)
        out = draft_template('describe', 'weekly notes with a short list', ai, taken={'weekly'})
        self.assertEqual(out['problems'], [])
        self.assertIn('id: weekly-2', out['text'])
        self.assertTrue(out['text'].startswith('---'))
        self.assertIn('charts', ai.calls[1][1][-1]['content'])

    def test_examples_ask_for_the_shared_structure(self):
        from koli.meeting.summarize import draft_messages
        msgs = draft_messages('examples', 'Summary one\nSummary two')
        self.assertIn('Work out what they share', msgs[1]['content'])
        self.assertIn('Summary two', msgs[1]['content'])


class MeetingSummaryServiceTests(unittest.TestCase):
    def service(self, values=None, ai=None):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        from koli.meeting.summary_templates import TemplateLibrary
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = {'meeting.enabled': False, 'meeting.summary.auto': True, 'meeting.summary.template': 'standard',
                    'meeting.summary.language': 'meeting', 'meeting.summary.min_minutes': 2}
        settings['meeting.summary.countdown_s'] = 0
        settings.update(values or {})
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(settings)
        ctx.model_registry = None
        self.events = []
        self.store = MeetingStore(Path(tmp.name) / 'meetings')
        svc = MeetingService(ctx, store=self.store, publish=lambda t, p: self.events.append((t, p)),
                             loopback_factory=FakeLoop, embedder_factory=lambda: None, loopback_available=lambda: True,
                             sessions_fn=lambda: [], autostart=False, complete=ai,
                             templates=TemplateLibrary(Path(tmp.name) / 'summary_templates', skill_dir=None))
        self.addCleanup(svc.shutdown)
        return svc

    def wait(self, svc, meeting_id, timeout=5.0):
        end = time.monotonic() + timeout
        while svc.summary_running(meeting_id) and time.monotonic() < end:
            time.sleep(0.02)

    def test_summarize_saves_the_brief_and_tells_the_page(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"title": "Budget cut agreed", "tldr": ["Marketing is cut."]}'))
        self.store.save(m)
        svc.summarize(m['id'])
        self.wait(svc, m['id'])
        brief = self.store.load_brief(m['id'])
        self.assertEqual(brief['tldr'], ['Marketing is cut.'])
        self.assertEqual(brief['written'], 'hand')
        self.assertEqual(self.store.load(m['id'])['title'], 'Budget cut agreed')
        self.assertIn(('meeting_brief', {'id': m['id']}), self.events)

    def test_a_fixed_title_template_leaves_the_meeting_title(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"agenda": [{"title": "Budget", "discussion": ["Over plan"]}]}'))
        self.store.save(m)
        svc.summarize(m['id'], template='board-meeting')
        self.wait(svc, m['id'])
        self.assertEqual(self.store.load_brief(m['id'])['title'], 'Board Meeting Summary')
        self.assertEqual(self.store.load(m['id'])['title'], 'Meeting')

    def test_one_job_per_meeting(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"tldr": ["x"]}'))
        self.store.save(m)
        svc._summarizing[m['id']] = 'hand'
        with self.assertRaises(ValueError):
            svc.summarize(m['id'])

    def test_auto_summary_keeps_a_hand_summary_and_skips_short_meetings(self):
        m = summary_meeting()
        ai = FakeAI('{"tldr": ["auto"]}')
        svc = self.service(ai=ai)
        self.store.save(m)
        self.store.save_brief(m['id'], {'tldr': ['mine'], 'written': 'hand'})
        svc._auto_summary(m['id'])
        self.assertEqual(ai.calls, [])
        short = dict(summary_meeting(), id='2026-10-20-110000', ended_at='2026-10-20T10:01:00+03:00')
        self.store.save(short)
        svc._auto_summary(short['id'])
        self.assertEqual(ai.calls, [])

    def test_auto_summary_runs_once_the_transcript_has_caught_up(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(m)
        svc._schedule_auto_summary(m['id'], settle_s=0.05, poll_s=0.01)
        end = time.monotonic() + 5
        while not self.store.load_brief(m['id']) and time.monotonic() < end:
            time.sleep(0.02)
        self.wait(svc, m['id'])
        self.assertEqual(self.store.load_brief(m['id'])['written'], 'auto')

    # The panel turns into the summary's progress after a meeting ends: it
    # hears whether one is coming, when it is written, and when it's ready.
    def summary_events(self):
        return [p for t, p in self.events if t == 'meeting_summary']

    def test_ending_a_meeting_says_a_summary_is_coming(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        svc._schedule_auto_summary = lambda *a, **k: None
        self.store.save(m)
        svc._meeting_ended(m)
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'waiting'}])

    # A real conversation under the limit: the panel says so, or it looks like a fault.
    def test_ending_a_short_meeting_says_why_there_is_no_summary(self):
        short = dict(summary_meeting(), ended_at='2026-10-20T10:01:00+03:00')
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(short)
        svc._meeting_ended(short)
        event = self.summary_events()[0]
        self.assertEqual(event['phase'], 'skipped')
        self.assertIn('1 min', event['reason'])
        self.assertIn('2 min', event['reason'])

    def test_a_call_with_nothing_said_gets_no_word_about_it(self):
        empty = dict(summary_meeting(), ended_at='2026-10-20T10:01:00+03:00', turns=[])
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(empty)
        svc._meeting_ended(empty)
        self.assertEqual(self.summary_events(), [{'id': empty['id'], 'phase': 'none'}])

    def test_summarize_anyway_writes_a_short_meetings_summary(self):
        short = dict(summary_meeting(), ended_at='2026-10-20T10:01:00+03:00')
        svc = self.service(ai=FakeAI('{"title": "Quick one", "tldr": ["auto"]}'))
        self.store.save(short)
        svc.summary_now(short['id'])
        self.wait(svc, short['id'])
        self.assertEqual(self.store.load_brief(short['id'])['written'], 'auto')

    # The button in the panel: this meeting gets no summary, whatever the setting.
    def test_a_meeting_can_refuse_its_automatic_summary(self):
        m = dict(summary_meeting(), auto_summary=False)
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(m)
        svc._meeting_ended(m)
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'none'}])

    def test_a_meeting_can_ask_for_a_summary_with_the_setting_off(self):
        m = dict(summary_meeting(), auto_summary=True)
        svc = self.service(values={'meeting.summary.auto': False}, ai=FakeAI('{"tldr": ["auto"]}'))
        svc._schedule_auto_summary = lambda *a, **k: None
        self.store.save(m)
        svc._meeting_ended(m)
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'waiting'}])

    # The answer survives the save and reload the summary goes through.
    def test_the_answer_is_kept_with_the_meeting(self):
        m = dict(summary_meeting(), auto_summary=False)
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(m)
        svc._auto_summary(m['id'])
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'none'}])

    def countdown_service(self, ai, seconds=30):
        svc = self.service(values={'meeting.summary.countdown_s': seconds}, ai=ai)
        self.store.save(summary_meeting())
        svc._schedule_auto_summary(summary_meeting()['id'], settle_s=0.01, poll_s=0.01)
        self.until(lambda: any(e['phase'] == 'countdown' for e in self.summary_events()))
        return svc, summary_meeting()['id']

    def until(self, condition, timeout=5.0):
        end = time.monotonic() + timeout
        while not condition() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(condition())

    def test_the_countdown_says_when_it_starts_and_cancel_saves_the_call(self):
        ai = FakeAI('{"tldr": ["auto"]}')
        svc, meeting_id = self.countdown_service(ai)
        event = next(e for e in self.summary_events() if e['phase'] == 'countdown')
        self.assertAlmostEqual(event['starts_at'], time.time() + 30, delta=5)
        svc.stop_summary(meeting_id)
        self.until(lambda: meeting_id not in svc._auto_waiting)
        self.assertEqual(ai.calls, [])
        self.assertIsNone(self.store.load_brief(meeting_id))
        self.assertEqual(self.summary_events()[-1]['phase'], 'none')

    def test_start_now_skips_the_rest_of_the_countdown(self):
        svc, meeting_id = self.countdown_service(FakeAI('{"tldr": ["auto"]}'))
        svc.summary_now(meeting_id)
        self.until(lambda: self.store.load_brief(meeting_id))
        self.wait(svc, meeting_id)

    def test_the_countdown_runs_out_by_itself(self):
        svc, meeting_id = self.countdown_service(FakeAI('{"tldr": ["auto"]}'), seconds=0.05)
        self.until(lambda: self.store.load_brief(meeting_id))
        self.wait(svc, meeting_id)

    # Stop while the model writes: the answer is cut off and nothing is saved.
    def test_stop_while_writing_cuts_the_answer_off(self):
        started, stopped = threading.Event(), threading.Event()

        def slow_answer(on_text):
            started.set()
            for _ in range(500):
                try:
                    on_text('some words ')
                except Exception:
                    stopped.set()
                    raise
                time.sleep(0.01)
            return '{"tldr": ["should never finish"]}'
        m = summary_meeting()
        svc = self.service(ai=FakeAI(slow_answer))
        self.store.save(m)
        svc._auto_summary(m['id'])
        self.assertTrue(started.wait(5))
        svc.stop_summary(m['id'])
        self.assertTrue(stopped.wait(5))
        self.wait(svc, m['id'])
        self.assertIsNone(self.store.load_brief(m['id']))
        phases = [e['phase'] for e in self.summary_events()]
        self.assertEqual(phases, ['writing', 'none'], 'no "failed" after you stopped it')

    # A model that only answers whole can't be cut off: its answer isn't kept.
    def test_stop_with_a_model_that_cannot_be_cut_off_keeps_nothing(self):
        started, release = threading.Event(), threading.Event()

        def whole_answer(_on_text):
            started.set()
            release.wait(5)
            return '{"tldr": ["too late"]}'
        m = summary_meeting()
        svc = self.service(ai=FakeAI(whole_answer))
        self.store.save(m)
        svc._auto_summary(m['id'])
        self.assertTrue(started.wait(5))
        svc.stop_summary(m['id'])
        release.set()
        self.wait(svc, m['id'])
        self.assertIsNone(self.store.load_brief(m['id']))

    def test_no_summary_when_auto_summary_is_off(self):
        m = summary_meeting()
        svc = self.service(values={'meeting.summary.auto': False}, ai=FakeAI('{"tldr": ["auto"]}'))
        self.store.save(m)
        svc._meeting_ended(m)
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'none'}])

    def test_auto_summary_says_writing_then_ready_with_the_title(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"title": "Budget cut agreed", "tldr": ["auto"]}'))
        self.store.save(m)
        svc._schedule_auto_summary(m['id'], settle_s=0.05, poll_s=0.01)
        end = time.monotonic() + 5
        while not any(e['phase'] == 'ready' for e in self.summary_events()) and time.monotonic() < end:
            time.sleep(0.02)
        phases = [e['phase'] for e in self.summary_events()]
        self.assertEqual(phases, ['writing', 'ready'])
        self.assertEqual(self.summary_events()[-1]['title'], 'Budget cut agreed')

    # The transcript never caught up in time: the panel hears no summary is coming.
    def test_giving_up_on_the_wait_says_no_summary(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"tldr": ["auto"]}'))
        svc.transcriber.queued_seconds = lambda: 5.0
        self.store.save(m)
        svc._schedule_auto_summary(m['id'], settle_s=0.05, max_wait_s=0.1, poll_s=0.01)
        end = time.monotonic() + 5
        while not self.summary_events() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.summary_events(), [{'id': m['id'], 'phase': 'none'}])

    def test_a_failed_auto_summary_says_so(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('not json at all'))
        self.store.save(m)
        svc._auto_summary(m['id'])
        end = time.monotonic() + 5
        while not any(e['phase'] == 'failed' for e in self.summary_events()) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual([e['phase'] for e in self.summary_events()], ['writing', 'failed'])

    def test_templates_list_marks_the_default(self):
        svc = self.service(values={'meeting.summary.template': 'board-meeting'})
        rows = {r['id']: r for r in svc.templates_list()}
        self.assertTrue(rows['board-meeting']['default'])
        self.assertFalse(rows['standard']['editable'])
        self.assertIn('Agenda', rows['board-meeting']['sections'])
        self.assertEqual(svc.template_layout('board-meeting')['labels']['agenda'], 'Meeting Agenda')


class GoogleDocTemplateTests(unittest.TestCase):
    BOARD = {'version': 1, 'template': 'board-meeting', 'title': 'Board Meeting Summary', 'date': '2026-10-19', 'language': 'he',
             'attendees': [{'name': 'Dana', 'role': 'CEO'}],
             'agenda': [{'id': '1', 'title': 'Budget', 'discussion': ['Over plan.'],
                         'decisions': [{'id': 'D1', 'text': 'Cut marketing.', 'at': 5}],
                         'action_items': [{'id': 'A1', 'task': 'Send forecast.', 'owner': 'Omer', 'status': 'do_now', 'due': None, 'at': 9}]}],
             'next_meeting': [{'id': 'N1', 'text': 'Second office.'}]}

    def layout(self):
        from koli.meeting.summary_templates import TemplateLibrary, layout
        return layout(TemplateLibrary(Path(tempfile.gettempdir()) / 'koli-no-such-dir', skill_dir=None).get('board-meeting'))

    def test_a_board_report_follows_its_template(self):
        from koli.meeting import gdoc
        page = gdoc.report_html(brief_meeting(), self.BOARD, {}, self.layout())
        for part in ('<h2>Participants</h2>', '<li>Dana — CEO</li>', '<h2>Meeting Agenda</h2>',
                     '<h2>Key Points, Decisions, and Action Items</h2>', '<h3>1. Budget</h3>', 'Cut marketing.',
                     'Send forecast.', '<h2>Points for Discussion at the Next Meeting</h2>', "<body dir='rtl'>",
                     "<p style='color:#666'>2026-10-19</p>"):
            self.assertIn(part, page)
        self.assertNotIn('Who spoke', page)
        self.assertNotIn('Quick summary', page)

    def test_a_board_doc_has_no_quick_summary_tab_and_a_folder_with_the_meeting_name(self):
        from koli.meeting import gdoc
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        m = brief_meeting()
        store.save(m)
        store.save_brief(m['id'], self.BOARD, rename_meeting=False)
        tabs, folders = [], []

        class FakeDrive:
            def ensure_folder(self, path):
                folders.append(path); return 'F1'
            def upload_bytes(self, *a, **k):
                return {'id': 'D1'}
            def delete(self, file_id):
                pass
            def info(self, file_id):
                return {}

        class FakeDocs:
            def get(self, doc_id):
                return {'tabs': [{'tabProperties': {'tabId': 't.0'}}]}
            def batch_update(self, doc_id, requests):
                replies = []
                for r in requests:
                    if 'updateDocumentTabProperties' in r:
                        tabs.append(r['updateDocumentTabProperties']['tabProperties']['title'])
                    if 'addDocumentTab' in r:
                        title = r['addDocumentTab']['tabProperties']['title']
                        tabs.append(title)
                        replies.append({'addDocumentTab': {'tabProperties': {'tabId': 't.' + title[0].lower()}}})
                    else:
                        replies.append({})
                return {'replies': replies}

        gdoc.export(store, m['id'], drive=FakeDrive(), docs=FakeDocs(), layout=self.layout())
        self.assertEqual(tabs, ['Summary', 'Transcript'])
        self.assertEqual(folders, ['Koli/Meetings/2026-10-19 Board Meeting Summary - Dev sync - SEO'])


# Searching saved meetings, and summary titles kept through a resume.
class MeetingSearchTests(unittest.TestCase):
    def store(self):
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        a = summary_meeting()
        a['title'] = 'Budget review'
        b = dict(summary_meeting([{'start': 12.0, 'end': 20.0, 'speaker': 's1', 'text': 'The release moves to Sunday', 'lang': 'en'}]),
                 id='2026-10-21-090000', title='Release sync', started_at='2026-10-21T09:00:00+03:00', screenshots=[])
        store.save(a)
        store.save(b)
        store.save_brief(b['id'], {'tldr': ['Monitoring comes first.'], 'decisions': [{'id': 'D1', 'text': 'Ship on Sunday', 'at': 12}]},
                         rename_meeting=False)
        return store

    def test_a_title_match_needs_no_snippet(self):
        hits = self.store().search('budget')
        self.assertEqual([(h['title'], h['where'], h['at']) for h in hits], [('Budget review', 'title', None)])

    def test_a_transcript_match_has_its_second_and_a_snippet(self):
        hits = self.store().search('release sunday')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['title'], 'Release sync')
        # "release" is in the title, but not every word is: the transcript tells where.
        self.assertEqual((hits[0]['where'], hits[0]['at']), ('transcript', 12.0))
        self.assertIn('Sunday', hits[0]['snippet'])

    def test_summary_captions_and_hebrew_are_searched(self):
        store = self.store()
        self.assertEqual(store.search('monitoring')[0]['where'], 'summary')
        self.assertEqual(store.search('budget sheet')[0]['where'], 'screenshot')
        self.assertEqual(store.search('התקציב')[0]['title'], 'Budget review')

    def test_every_word_must_appear_and_newest_comes_first(self):
        store = self.store()
        self.assertEqual(store.search('budget sunday'), [])
        self.assertEqual(store.search('   '), [])
        self.assertEqual([h['title'] for h in store.search('omer')], ['Release sync', 'Budget review'])

    def test_retitle_updates_the_meeting_kept_for_resume(self):
        from koli.meeting.session import SessionManager
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        session = SessionManager(MeetingStore(Path(tmp.name)), start_capture=lambda m: None, stop_capture=lambda: None,
                                 publish=lambda t, p: None, settings=lambda path, default=None: default)
        session._previous = {'id': 'm1', 'title': 'Discord'}
        session.meeting = {'id': 'm2', 'title': 'Zoom'}
        session.retitle('m1', 'Budget cut agreed')
        self.assertEqual(session._previous['title'], 'Budget cut agreed')
        self.assertEqual(session.meeting['title'], 'Zoom')


class MeetingSummarySettingsTests(unittest.TestCase):
    def test_every_summary_setting_is_in_the_meetings_section(self):
        from koli.settings import schema
        for path in ('meeting.summary.auto', 'meeting.summary.min_minutes', 'ai.meetings.model',
                     'meeting.summary.language', 'ai.meetings.timeout'):
            self.assertEqual((schema.get(path).section, schema.get(path).group), ('meetings', 'Summary'), path)

    def test_short_meetings_are_not_summarized_by_default(self):
        from ruamel.yaml import YAML
        defaults = YAML(typ='safe').load((Path(__file__).resolve().parent.parent / 'src' / 'koli' / 'config.defaults.yaml')
                                         .read_text(encoding='utf-8'))
        self.assertEqual(defaults['meeting']['summary']['min_minutes'], 10)
        self.assertEqual(defaults['ai']['meetings']['timeout'], 180)


if __name__ == '__main__':
    unittest.main()


# Screenshots in the service (docs/design/meeting-screenshots.md): the key
# flow (overlay, wait for the clipboard), the every-snip watcher, captions
# and images, with a fake platform module instead of Windows.
class FakeShots:
    def __init__(self):
        self.sequence = 0
        self.image = None       # what grab_snip returns
        self.overlay = True     # overlay_open() while a snip is expected
        self.opened = 0

    def available(self): return True
    def open_overlay(self): self.opened += 1
    def clipboard_sequence(self): return self.sequence
    def overlay_open(self): return self.overlay
    def grab_snip(self): return self.image
    def clipboard_owner_is_snip(self): return self.image is not None


class ScreenshotFlowTests(unittest.TestCase):
    def setUp(self):
        from koli.services.meetings import MeetingService
        from koli.meeting.store import MeetingStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = {'meeting.enabled': False, 'meeting.detect': 'auto', 'meeting.include_me': True,
                         'meeting.gap_minutes': 10, 'meeting.start_speech_seconds': 3, 'meeting.countdown_seconds': 0,
                         'meeting.language': 'auto', 'meeting.model': '', 'meeting.speaker_model': 'eres2net',
                         'meeting.screenshots': 'key'}
        ctx = type('Ctx', (), {})()
        ctx.state_manager = FakeStateManager()
        ctx.config_manager = FakeConfig(self.settings)
        ctx.model_registry = None
        self.events = []
        self.shots = FakeShots()
        fake_loopback = type('L', (), {'start': lambda s: None, 'stop': lambda s: None})
        self.svc = MeetingService(ctx, store=MeetingStore(Path(self.tmp.name)),
                                  publish=lambda t, p: self.events.append((t, p)),
                                  loopback_factory=lambda on_block, on_error, device=None: fake_loopback(),
                                  embedder_factory=lambda: None, loopback_available=lambda: True,
                                  sessions_fn=lambda: [], shots=self.shots, autostart=False)
        self.addCleanup(self.svc.shutdown)

    def png(self):
        from PIL import Image
        return Image.new('RGB', (2, 2))

    def start_live(self):
        self.svc.start()
        return self.svc.session.current()

    def wait_until(self, cond, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.02)
        self.fail('timed out waiting')

    def shots_of(self, m):
        return self.svc.session.current()['screenshots'] if self.svc.session.current() else self.svc.store.load(m['id'])['screenshots']

    def test_key_flow_records_the_snip_once(self):
        m = self.start_live()
        self.assertEqual(self.svc.screenshot(), {'ok': True})
        self.assertEqual(self.shots.opened, 1)
        self.assertEqual(self.svc.screenshot(), {'ok': False, 'reason': 'busy'})
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.shots_of(m))
        self.wait_until(lambda: self.svc._expecting is None)
        time.sleep(0.3)
        self.assertEqual(len(self.shots_of(m)), 1)
        self.assertEqual(self.events[-1][0], 'meeting_shot')

    def test_esc_clears_expecting_and_a_later_snip_stays_private(self):
        m = self.start_live()
        self.svc.screenshot()
        self.shots.overlay = False
        self.wait_until(lambda: self.svc._expecting is None)
        self.shots.sequence += 1
        self.shots.image = self.png()
        time.sleep(0.4)
        self.assertEqual(self.shots_of(m), [])

    def test_all_mode_watcher_records_a_plain_snip_and_ignores_non_snips(self):
        self.settings['meeting.screenshots'] = 'all'
        m = self.start_live()
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.shots_of(m))
        self.shots.sequence += 1
        self.shots.image = None            # grab_snip says: not a snip
        time.sleep(0.4)
        self.assertEqual(len(self.shots_of(m)), 1)
        self.svc.end()
        self.wait_until(lambda: self.svc._watcher is None)

    def test_switching_to_all_during_a_meeting_starts_the_watcher(self):
        self.start_live()
        self.assertIsNone(self.svc._watcher)
        self.settings['meeting.screenshots'] = 'all'
        self.svc.apply_setting('meeting.screenshots', 'all')
        self.assertIsNotNone(self.svc._watcher)
        self.settings['meeting.screenshots'] = 'key'
        self.svc.apply_setting('meeting.screenshots', 'key')
        self.wait_until(lambda: self.svc._watcher is None)

    def test_off_and_no_meeting_do_nothing(self):
        self.settings['meeting.screenshots'] = 'off'
        self.assertEqual(self.svc.screenshot(), {'ok': False, 'reason': 'no meeting'})
        self.start_live()
        self.assertEqual(self.svc.screenshot(), {'ok': False, 'reason': 'no meeting'})
        self.assertEqual(self.shots.opened, 0)

    def test_snip_after_end_lands_in_the_meeting_pressed_in(self):
        m = self.start_live()
        self.svc.screenshot()
        self.svc.end()
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.svc.store.load(m['id'])['screenshots'])

    def test_image_returns_a_data_url_and_caption_saves(self):
        m = self.start_live()
        shot = self.svc.session.add_screenshot(m['id'], self.png(), time.time())
        self.assertTrue(self.svc.image(m['id'], shot['image'])['url'].startswith('data:image/png;base64,'))
        self.assertTrue(self.svc.set_caption(m['id'], shot['image'], 'hi'))
        self.assertEqual(self.svc.get(m['id'])['screenshots'][0]['caption'], 'hi')
        with self.assertRaises(FileNotFoundError):
            self.svc.image(m['id'], 'nope.png')


# Found in the final review of feat/meeting-screenshots: the key flow and
# the watcher must agree on one snip, a slow overlay must not lose a snip,
# switching to Never must take the button away, and a slow PNG save must
# not hold the session lock.
class ScreenshotReviewFixTests(ScreenshotFlowTests):
    def test_all_mode_with_a_key_snip_records_exactly_once(self):
        self.settings['meeting.screenshots'] = 'all'
        m = self.start_live()
        self.assertEqual(self.svc.screenshot(), {'ok': True})
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.shots_of(m))
        self.wait_until(lambda: self.svc._expecting is None)
        time.sleep(0.7)
        self.assertEqual(len(self.shots_of(m)), 1)

    def test_an_overlay_slow_to_appear_still_keeps_the_snip(self):
        m = self.start_live()
        self.shots.overlay = False          # ScreenClippingHost not up yet
        self.svc.screenshot()
        time.sleep(0.8)
        self.assertIsNotNone(self.svc._expecting)
        self.shots.overlay = True
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.shots_of(m))

    def test_clipboard_written_just_after_the_overlay_hides_is_kept(self):
        m = self.start_live()
        self.svc.screenshot()
        time.sleep(0.7)
        self.shots.overlay = False          # the tool hides, then writes the clipboard
        time.sleep(0.3)
        self.shots.sequence += 1
        self.shots.image = self.png()
        self.wait_until(lambda: self.shots_of(m))

    def test_switching_to_never_sends_a_fresh_state_without_the_button(self):
        self.start_live()
        self.settings['meeting.screenshots'] = 'off'
        self.svc.apply_setting('meeting.screenshots', 'off')
        self.assertEqual(self.events[-1][0], 'meeting')
        self.assertEqual(self.events[-1][1]['screenshots'], 'off')

    def test_a_slow_png_save_does_not_hold_the_session_lock(self):
        import threading
        m = self.start_live()

        class SlowImage:
            def save(self, path, format=None):
                time.sleep(0.6)
                self.png().save(path, format=format)
            png = staticmethod(self.png)
        done = threading.Thread(target=lambda: self.svc.session.add_screenshot(m['id'], SlowImage(), time.time()))
        done.start()
        time.sleep(0.1)
        t0 = time.monotonic()
        self.svc.session.state_payload()
        self.assertLess(time.monotonic() - t0, 0.3)
        done.join(2)
        self.assertEqual(len(self.shots_of(m)), 1)


# A meeting saved to Google Drive as one Google Doc with three tabs (Quick
# summary first, then Report and Transcript) in "Koli/Meetings/<name>/".
BRIEF = {'version': 1, 'title': 'Dev sync: SEO', 'tldr': ['We agreed on SEO first.'],
         'decisions': [{'id': 'D1', 'text': 'SEO starts now.', 'at': 65}],
         'action_items': [{'id': 'A1', 'task': 'Fix titles.', 'owner': 'David', 'status': 'do_now', 'due': None, 'at': 70},
                          {'id': 'A2', 'task': 'Plan DLP.', 'owner': None, 'status': 'plan_only', 'due': None, 'at': 90}],
         'open_questions': [{'id': 'Q1', 'text': 'One API or two?', 'at': 30}], 'parked': [{'id': 'P1', 'text': 'VDR.'}],
         'topics': [{'id': 'T1', 'title': 'SEO', 'start': 0, 'end': 120, 'lead': 'Quick wins first.', 'points': ['Home page.'],
                     'quotes': [{'text': 'נתחיל עם דף הבית', 'who': 'Eran', 'at': 60}]}],
         'roles': {'s1': 'Led'}}


def brief_meeting():
    from koli.meeting.store import new_meeting
    m = new_meeting('2026-10-19-124711', 'Dev sync: SEO', {'app': '', 'kind': 'manual', 'title': '', 'code': ''},
                    datetime.datetime(2026, 10, 19, 12, 47, 11, tzinfo=TZ))
    m['speakers'].append({'id': 's1', 'name': 'Eran', 'colour': 1})
    m['turns'] = [{'start': 0.5, 'end': 9.0, 'stream': 'loopback', 'speaker': 's1', 'text': 'נתחיל עם דף הבית', 'lang': 'he'},
                  {'start': 10.0, 'end': 14.0, 'stream': 'mic', 'speaker': 'you', 'text': 'Agreed.', 'lang': 'en'}]
    m['ended_at'] = '2026-10-19T13:10:36+03:00'
    return m


class GoogleDocTests(unittest.TestCase):
    def test_quick_summary_is_bottom_lines(self):
        from koli.meeting import gdoc
        text = ''.join(r['insertText']['text'] for r in gdoc.quick_requests(brief_meeting(), BRIEF, 't.q') if 'insertText' in r)
        for line in ('We agreed on SEO first.', 'SEO starts now.', 'Fix titles. · David · Do now',
                     'Plan DLP. · Owner not set · Plan only', 'One API or two?', 'VDR.', '00:00–02:00 SEO: Quick wins first.'):
            self.assertIn(line, text)
        self.assertNotIn('Talk time', text)

    def test_transcript_requests_write_every_turn_right_to_left(self):
        from koli.meeting import gdoc
        reqs = gdoc.transcript_requests(brief_meeting(), BRIEF, 't.t')
        text = reqs[0]['insertText']['text']
        self.assertIn('[00:00] Eran: נתחיל עם דף הבית', text)
        self.assertIn('[00:10] You: Agreed.', text)
        rtl = [r for r in reqs if r.get('updateParagraphStyle', {}).get('paragraphStyle', {}).get('direction') == 'RIGHT_TO_LEFT']
        self.assertEqual(len(rtl), 2)
        self.assertTrue(all(r['insertText']['location']['tabId'] == 't.t' for r in reqs if 'insertText' in r))

    def test_report_html_has_the_sections_and_charts(self):
        from koli.meeting import gdoc
        page = gdoc.report_html(brief_meeting(), BRIEF, {})
        for part in ('<h2>Summary</h2>', '<h2>Decisions</h2>', '<h2>Action items</h2>', '<h2>Who spoke</h2>',
                     '<h2>How the meeting went</h2>', 'data:image/png;base64,', "dir='rtl'"):
            self.assertIn(part, page)

    def test_folder_name_is_date_and_title(self):
        from koli.meeting import gdoc
        self.assertEqual(gdoc.folder_name(brief_meeting(), BRIEF), '2026-10-19 Dev sync - SEO')

    def test_export_builds_the_doc_and_remembers_it(self):
        from koli.meeting import gdoc
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        m = brief_meeting()
        store.save(m)
        store.save_brief(m['id'], BRIEF)
        calls = []

        class FakeDrive:
            def ensure_folder(self, path):
                calls.append(('folder', path)); return 'F1'
            def upload_bytes(self, data, name, mime, folder_id=None, file_id=None, convert_to=None):
                calls.append(('upload', name, mime, folder_id, convert_to)); return {'id': 'D1'}
            def delete(self, file_id):
                calls.append(('trash', file_id))
            def info(self, file_id):
                return {'webViewLink': f'https://docs.google.com/document/d/{file_id}/edit'}

        class FakeDocs:
            def get(self, doc_id):
                return {'tabs': [{'tabProperties': {'tabId': 't.0', 'title': 'Tab 1'}}]}
            def batch_update(self, doc_id, requests):
                calls.append(('batch', len(requests), [next(iter(r)) for r in requests][:3]))
                replies = []
                for r in requests:
                    if 'addDocumentTab' in r:
                        title = r['addDocumentTab']['tabProperties']['title']
                        replies.append({'addDocumentTab': {'tabProperties': {'tabId': 't.' + title[0].lower(), 'title': title}}})
                    else:
                        replies.append({})
                return {'replies': replies}

        out = gdoc.export(store, m['id'], drive=FakeDrive(), docs=FakeDocs())
        self.assertEqual(calls[0], ('folder', 'Koli/Meetings/2026-10-19 Dev sync - SEO'))
        self.assertEqual(calls[1], ('upload', '2026-10-19 Dev sync - SEO', 'text/html', 'F1', 'application/vnd.google-apps.document'))
        self.assertEqual(out['doc_id'], 'D1')
        self.assertEqual(store.load(m['id'])['drive']['doc_id'], 'D1')
        self.assertEqual(store.load(m['id'])['drive']['folder_id'], 'F1')
        # A second export updates that same doc: no new doc, nothing trashed,
        # the old tabs go and come back.
        calls.clear()
        FakeDocs.get = lambda self, doc_id: {'tabs': [{'tabProperties': {'tabId': 't.0'}}, {'tabProperties': {'tabId': 't.t'}}]}
        out = gdoc.export(store, m['id'], drive=FakeDrive(), docs=FakeDocs())
        self.assertEqual(out['doc_id'], 'D1')
        self.assertNotIn(('trash', 'D1'), calls)
        self.assertNotIn(('folder', 'Koli/Meetings/2026-10-19 Dev sync - SEO'), calls)
        self.assertEqual(calls[0], ('batch', 1, ['deleteTab']))
        self.assertEqual(calls[1], ('upload', '2026-10-19 Dev sync - SEO', 'text/html', None, None))

    def test_export_makes_a_new_doc_when_the_old_one_is_gone(self):
        from koli.meeting import gdoc
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        m = dict(brief_meeting(), drive={'doc_id': 'OLD', 'folder_id': 'F0', 'name': 'x'})
        store.save(m)
        store.save_brief(m['id'], BRIEF)
        calls = []

        class FakeDrive:
            def ensure_folder(self, path):
                return 'F1'
            def upload_bytes(self, data, name, mime, folder_id=None, file_id=None, convert_to=None):
                calls.append(('upload', file_id)); return {'id': 'D2'}
            def delete(self, file_id):
                calls.append(('trash', file_id))
            def info(self, file_id):
                return {}

        class FakeDocs:
            def get(self, doc_id):
                if doc_id == 'OLD':
                    raise RuntimeError('404')
                return {'tabs': [{'tabProperties': {'tabId': 't.0'}}]}
            def batch_update(self, doc_id, requests):
                return {'replies': [{'addDocumentTab': {'tabProperties': {'tabId': 't.x'}}} for _ in requests]}

        out = gdoc.export(store, m['id'], drive=FakeDrive(), docs=FakeDocs())
        self.assertEqual(out['doc_id'], 'D2')
        self.assertEqual(out['folder_id'], 'F1')
        self.assertIn(('upload', None), calls)

    def test_export_needs_a_brief(self):
        from koli.meeting import gdoc
        from koli.meeting.store import MeetingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MeetingStore(Path(tmp.name))
        m = brief_meeting()
        store.save(m)
        with self.assertRaises(ValueError):
            gdoc.export(store, m['id'], drive=object(), docs=object())


# The follow-ups to a real meeting (2026-10-22): the summary names the
# speakers, a voice heard only after End keeps its entry, people who said
# little or nothing are in the report, the template picked in the panel and
# your instructions shape the summary, the chat answers and edits, and a
# meeting saved to Drive follows its changes there.
class MeetingFollowupTests(unittest.TestCase):
    service = MeetingSummaryServiceTests.service
    wait = MeetingSummaryServiceTests.wait

    def meeting(self):
        m = summary_meeting()
        m['speakers'] = [{'id': 'you', 'name': 'You', 'colour': 0}, {'id': 's1', 'name': 'Speaker 1', 'colour': 1}]
        m['turns'] = m['turns'] + [{'start': 171.0, 'end': 175.0, 'speaker': 's2', 'text': 'David gave me a task', 'lang': 'en'}]
        return m

    def test_roster_lists_quiet_people_and_lost_speakers(self):
        from koli.meeting.store import roster
        m = self.meeting()
        m['attendees'] = ['Ilona', 'speaker 1']
        m['call'] = {'people': [{'name': 'Victor', 'muted': True}]}
        rows = {r['name']: r for r in roster(m)}
        self.assertTrue(rows['Speaker 2']['spoke'])          # turns without a speaker entry still count
        self.assertEqual(rows['Speaker 2']['seconds'], 4.0)
        self.assertFalse(rows['Ilona']['spoke'])
        self.assertIsNone(rows['Ilona']['speaker'])
        self.assertFalse(rows['Victor']['spoke'])
        self.assertEqual(sum(1 for r in roster(m) if r['name'].lower() == 'speaker 1'), 1)

    def test_the_model_reads_who_was_there_and_your_instructions(self):
        from koli.meeting.summarize import messages, meeting_text
        from koli.meeting.summary_templates import TemplateLibrary
        m = dict(self.meeting(), attendees=['Ilona'])
        self.assertIn('- Ilona: was there but did not speak', meeting_text(m))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lib = TemplateLibrary(Path(tmp.name), skill_dir=None)
        msgs = messages(m, lib.get('standard'), lib, 'en', instructions='Focus on the budget')
        self.assertEqual(msgs[-1]['role'], 'user')
        self.assertIn('Focus on the budget', msgs[-1]['content'])
        self.assertEqual(len(messages(m, lib.get('standard'), lib, 'en')), 2)

    def test_the_summary_names_speakers_but_not_you_or_a_name_you_gave(self):
        m = self.meeting()
        m['speakers'].append({'id': 's3', 'name': 'Omer', 'colour': 3})
        svc = self.service(ai=FakeAI('{"tldr": ["x"], "participants": {"you": "Avi", "s1": "Andrew", "s2": "Ilona", "s3": "Victor"}}'))
        self.store.save(m)
        svc.summarize(m['id'], instructions='Name everyone')
        self.wait(svc, m['id'])
        names = {s['id']: s['name'] for s in self.store.load(m['id'])['speakers']}
        self.assertEqual(names, {'you': 'You', 's1': 'Andrew', 's2': 'Ilona', 's3': 'Omer'})
        self.assertEqual(self.store.load_brief(m['id'])['instructions'], 'Name everyone')

    def test_the_template_picked_for_the_meeting_writes_its_summary(self):
        m = dict(self.meeting(), summary_template='board-meeting')
        svc = self.service(ai=FakeAI('{"agenda": [{"title": "Budget", "discussion": ["Over plan"]}]}'))
        self.store.save(m)
        svc.summarize(m['id'])
        self.wait(svc, m['id'])
        self.assertEqual(self.store.load_brief(m['id'])['template'], 'board-meeting')

    def test_a_voice_first_heard_after_end_is_kept_in_the_saved_meeting(self):
        svc = self.service()
        m = self.meeting()
        self.store.save(m)
        svc.session.ensure_speaker({'id': 's2', 'name': 'Speaker 2', 'colour': 2, 'count': 1}, m['id'])
        self.assertIn('s2', [s['id'] for s in self.store.load(m['id'])['speakers']])

    def test_chat_answers_and_does_the_changes_it_names(self):
        m = self.meeting()
        answer = ('{"reply": "Done.", "changes": [{"op": "rename_speaker", "speaker": "s1", "name": "Andrew"},'
                  '{"op": "add_attendee", "name": "Ilona"}, {"op": "rename_speaker", "speaker": "s9", "name": "Nobody"},'
                  '{"op": "delete_everything"}]}')
        ai = FakeAI(answer)
        svc = self.service(ai=ai)
        self.store.save(m)
        out = svc.chat_ask(m['id'], 'Speaker 1 is Andrew and Ilona was there')
        self.assertTrue(out['changed'])
        self.assertEqual(out['messages'][-1]['changes'], ['Speaker 1 is now Andrew', 'Added Ilona'])
        saved = self.store.load(m['id'])
        self.assertEqual(next(s['name'] for s in saved['speakers'] if s['id'] == 's1'), 'Andrew')
        self.assertEqual(saved['attendees'], ['Ilona'])
        self.assertEqual(len(self.store.load_chat(m['id'])), 2)
        # The next question carries the conversation so far.
        svc.chat_ask(m['id'], 'And who spoke most?')
        self.assertIn('Speaker 1 is Andrew and Ilona was there', [x['content'] for x in ai.calls[-1][1]])

    def test_chat_edits_the_summary_in_place(self):
        m = self.meeting()
        svc = self.service(ai=FakeAI('{"reply": "Shorter now.", "changes": [{"op": "edit_summary", "set": {"tldr": ["Short."], "bogus": 1}}]}'))
        self.store.save(m)
        self.store.save_brief(m['id'], {'template': 'standard', 'title': 'Budget', 'tldr': ['Long text.'], 'written': 'hand'})
        svc.chat_ask(m['id'], 'Make it shorter')
        brief = self.store.load_brief(m['id'])
        self.assertEqual(brief['tldr'], ['Short.'])
        self.assertEqual(brief['written'], 'hand')
        self.assertNotIn('bogus', brief)

    def test_a_meeting_in_drive_follows_its_changes_once(self):
        m = dict(self.meeting(), drive={'doc_id': 'D1', 'folder_id': 'F1'})
        svc = self.service()
        self.store.save(m)
        self.store.save_brief(m['id'], {'template': 'standard', 'tldr': ['x']})
        exported = []
        svc.export_to_drive = lambda mid: exported.append(mid) or {'doc_id': 'D1'}
        svc._drive_follow(m['id'], delay_s=0.1)
        svc._drive_follow(m['id'], delay_s=0.1)
        end = time.monotonic() + 3
        while not exported and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertEqual(exported, [m['id']])
        self.assertIn(('meeting_drive', {'id': m['id'], 'phase': 'saved', 'drive': {'doc_id': 'D1'}}), self.events)
        # A meeting never saved to Drive stays where it is.
        other = dict(self.meeting(), id='2026-10-20-120000')
        self.store.save(other)
        svc._drive_follow(other['id'], delay_s=0.01)
        time.sleep(0.1)
        self.assertEqual(exported, [m['id']])

    def test_attendees_are_trimmed_and_unique(self):
        svc = self.service()
        m = self.meeting()
        self.store.save(m)
        svc.set_attendees(m['id'], [' Ilona ', 'ilona', '', 'Victor'])
        self.assertEqual(self.store.load(m['id'])['attendees'], ['Ilona', 'Victor'])


# Summaries after the 2026-10-22 meetings: a fixed-title template still names
# the meeting by its subject, a section the model made up shows in the app
# and the Doc alike, and the board minutes open with the main decisions.
class SummaryFixTests(unittest.TestCase):
    service = MeetingSummaryServiceTests.service
    wait = MeetingSummaryServiceTests.wait

    def test_a_made_up_field_becomes_a_section(self):
        from koli.meeting.summarize import fold_extras
        b = fold_extras({'title': 'T', 'tldr': ['x'], 'avi_vision': {
            'title': 'Be creators', 'audience': 'All workers',
            'article': ['A long paragraph about how AI changes where a programmer creates value, and what that asks of everyone today.'],
            'asks': ['Show your work', 'Learn the tools']}})
        self.assertNotIn('avi_vision', b)
        s = b['sections'][0]
        self.assertEqual(s['title'], 'Be creators')
        self.assertIn('Audience: All workers', s['items'])
        self.assertIn('Show your work', s['items'])
        self.assertTrue(s['text'][0].startswith('A long paragraph'))

    def test_the_doc_shows_sections_the_template_does_not_list(self):
        from koli.meeting import gdoc
        brief = dict(BRIEF, vision={'title': 'Our vision', 'text': ['Everyone builds with AI, every day, from today on, in every team.']})
        page = gdoc.report_html(brief_meeting(), brief, {}, {'blocks': ['header', 'tldr'], 'doc_blocks': ['header', 'tldr', 'transcript']})
        self.assertIn('<h2>Our vision</h2>', page)
        self.assertEqual(gdoc.with_sections(['header', 'notes', 'transcript'], {'sections': [{'title': 'x'}]}),
                         ['header', 'sections', 'notes', 'transcript'])

    def test_a_fixed_title_template_names_the_meeting_by_its_subject(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"subject": "Budget and the second office", "decisions": [{"text": "Cap spend", "at": 160}],'
                                     ' "agenda": [{"title": "Budget", "discussion": ["Over plan"]}]}'))
        self.store.save(m)
        svc.summarize(m['id'], template='board-meeting')
        self.wait(svc, m['id'])
        brief = self.store.load_brief(m['id'])
        self.assertEqual(brief['title'], 'Board Meeting Summary')
        self.assertEqual(brief['decisions'][0]['text'], 'Cap spend')
        self.assertEqual(self.store.load(m['id'])['title'], 'Budget and the second office')

    def test_the_rules_ask_for_the_closing_decision_and_a_subject(self):
        from koli.meeting.summary_templates import TemplateLibrary
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lib = TemplateLibrary(Path(tmp.name), skill_dir=None)
        prompt = lib.prompt(lib.get('board-meeting'), 'English (en)')
        self.assertIn('main outcome', prompt)
        self.assertIn('"subject"', prompt)
        self.assertIn('decisions', lib.get('board-meeting')['blocks'])


# A Discord tab that only plays a sound is not a call (2026-10-22: it started
# a meeting titled "Discord" during a Google Meet), and you can rename a
# meeting; a summary written later keeps your name.
class MeetingTitleTests(unittest.TestCase):
    service = MeetingSummaryServiceTests.service
    wait = MeetingSummaryServiceTests.wait

    def sources(self, tabs):
        from koli.meeting.detector import find_sources
        import ruamel.yaml
        shipped = ruamel.yaml.YAML(typ='safe').load((ROOT / 'src' / 'koli' / 'app_rules.defaults.yaml').read_text(encoding='utf-8'))
        rules = shipped['rules']
        sessions = [{'exe': 'chrome.exe', 'state': 1, 'flow': 'render', 'device': 'Speakers'}]
        return [s['key'] for s in find_sources(sessions, tabs, rules, 'auto')]

    def test_a_discord_tab_counts_only_while_it_uses_the_microphone(self):
        self.assertEqual(self.sources([{'exe': 'chrome.exe', 'title': 'Discord', 'media': 'Audio playing'}]), [])
        self.assertEqual(self.sources([{'exe': 'chrome.exe', 'title': 'Discord', 'media': 'Microphone recording'}]),
                         ['chrome.exe|Discord'])
        # Google Meet still counts by its title.
        self.assertEqual(self.sources([{'exe': 'chrome.exe', 'title': 'Meet - abc-defg-hij', 'media': 'Audio playing'}]),
                         ['chrome.exe|Meet - abc-defg-hij'])

    def test_renaming_a_meeting_sticks_through_a_new_summary(self):
        m = summary_meeting()
        svc = self.service(ai=FakeAI('{"title": "AI title", "tldr": ["x"]}'))
        self.store.save(m)
        self.store.save_brief(m['id'], {'template': 'standard', 'title': 'Old', 'tldr': ['x']})
        self.assertTrue(svc.rename_meeting(m['id'], '  Budget   review '))
        self.assertEqual(self.store.load(m['id'])['title'], 'Budget review')
        self.assertEqual(self.store.load_brief(m['id'])['title'], 'Budget review')
        svc.summarize(m['id'])
        self.wait(svc, m['id'])
        self.assertEqual(self.store.load(m['id'])['title'], 'Budget review')
        self.assertFalse(svc.rename_meeting(m['id'], '   '))


# A Hebrew summary has Hebrew headings (2026-10-22: the board minutes showed
# "Participants", "Discussion" in English over Hebrew text).
class ReportWordsTests(unittest.TestCase):
    def lib(self):
        from koli.meeting.summary_templates import TemplateLibrary
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return TemplateLibrary(Path(tmp.name), skill_dir=None)

    def test_a_non_english_prompt_asks_for_the_words_and_the_fixed_title(self):
        lib = self.lib()
        prompt = lib.prompt(lib.get('board-meeting'), 'Hebrew (he)')
        self.assertIn('"labels"', prompt)
        self.assertIn('"agenda_discussion": "Discussion"', prompt)
        self.assertIn('"title": "Board Meeting Summary / Management Meeting Summary"', prompt)
        self.assertNotIn('"labels"', lib.prompt(lib.get('board-meeting'), 'English (en)'))

    def test_tidy_keeps_the_words_and_a_translated_fixed_title(self):
        from koli.meeting.summarize import tidy
        lib = self.lib()
        b = tidy({'language': 'he', 'title': 'Management Meeting Summary', 'agenda': [{'title': 'תקציב'}],
                  'labels': {'participants': 'משתתפים', 'title': 'סיכום ישיבת הנהלה', 'bogus': 'x', 'notes': 5}},
                 summary_meeting(), lib.get('board-meeting'), 'g', 'he')
        self.assertEqual(b['title'], 'סיכום ישיבת הנהלה')
        self.assertEqual(b['labels'], {'participants': 'משתתפים'})
        # English keeps the fixed title as it is.
        b = tidy({'title': 'Whatever', 'agenda': [{'title': 'Budget'}], 'labels': {'title': 'x'}},
                 summary_meeting(), lib.get('board-meeting'), 'g', 'en')
        self.assertEqual(b['title'], 'Board Meeting Summary')
        self.assertNotIn('labels', b)

    def test_the_doc_uses_the_summarys_words(self):
        from koli.meeting import gdoc
        brief = dict(BRIEF, labels={'decisions': 'החלטות', 'col_task': 'משימה', 'in_short': 'בקצרה'})
        page = gdoc.report_html(brief_meeting(), brief, {})
        self.assertIn('<h2>החלטות</h2>', page)
        self.assertIn('<th>משימה</th>', page)
        quick = ''.join(r['insertText']['text'] for r in gdoc.quick_requests(brief_meeting(), brief, 't') if 'insertText' in r)
        self.assertIn('בקצרה', quick)
