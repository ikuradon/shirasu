"""The NIP-28 channel: settings, the kind 42 copy, and which reports go where (docs/design/nip28-channel.md)."""

import asyncio
from datetime import UTC, datetime
import fcntl
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import azarashi
from nostr_sdk import Event, Keys

from shirasu import channel, inspection
from shirasu import service as main
from shirasu.backup import create_backup, verify_backup
from shirasu.metrics import Collector
from shirasu.outbox import Outbox, channel_key, check_events, post_keys, read_status
from tests.receiver.test_cli_main import CliTestCase
from tests.receiver.test_main import WEATHER_NMEA, Clock
from tests.receiver.test_nankai_publication import isolate_assembly, nankai_page
from tests.receiver.test_outbox import signed_note


CHANNEL_ID = 'ab' * 32
RELAY = 'wss://relay.example.test'
# Hypocenter, report classification 7 (訓練).
# DCX with A1 (Message Type) 0 (Test): L-Alert CAMF versions 0 and 1, and a J-Alert.
DCX_TEST_V0 = '$QZQSM,57,C6B0840DE102111DE0000000000000000000011340000000000000001764C30*0C'
DCX_TEST_V1 = '$QZQSM,57,53B0840DE101113CA0000000000000000000159500000000000000138DFAF2C*78'
JALERT_TEST = '$QZQSM,57,C6B0840DE2BF9159200000000000000000001FFFFFFFFFFFC00000023563FB0*7D'
TRAINING_NMEA = '$QZQSM,56,9AAF9454228003880000A8451440C5C82A010830000000000000001332A67F8*0F'
RECEIVED_AT = datetime(2026, 11, 9, 12, tzinfo=UTC)
ENVIRONMENT = {
    'SHIRASU_NOSTR_SECRET_KEY': 'ignored',
    'SHIRASU_RELAY_URLS': 'wss://user:secret@private.example.test,wss://relay.example.test/?token=x',
    'SHIRASU_GPSD_HOST': '127.0.0.1',
    'SHIRASU_GPSD_PORT': '2947',
}


def vectors(event):
    return [tag.to_vec() for tag in event.tags()]


class ChannelSettingTests(unittest.TestCase):
    def test_channel_id_must_be_a_lowercase_event_id(self):
        self.assertEqual(channel.channel_id(CHANNEL_ID), CHANNEL_ID)
        for value in ('AB' * 32, 'ab' * 31, 'zz' * 32, None, 'ab' * 33):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'SHIRASU_CHANNEL_ID'):
                channel.channel_id(value)

    def test_only_a_relay_without_credentials_is_published(self):
        self.assertEqual(channel.public_relay(' wss://relay.example.test '), RELAY)
        for url in (
            'https://relay.example.test',
            'wss://u:p@relay.example.test',
            'wss://relay.example.test/?k=v',
            'wss://',
        ):
            with self.subTest(url=url):
                self.assertIsNone(channel.public_relay(url))
                with self.assertRaisesRegex(ValueError, 'SHIRASU_CHANNEL_RELAY'):
                    channel.relay_hint(url)
        self.assertEqual(channel.default_relay('wss://u:p@a.example.test, ,ws://b.example.test'), 'ws://b.example.test')
        self.assertEqual(channel.default_relay('wss://u:p@a.example.test'), '')

    def test_settings_without_a_channel_id_post_kind_1_only(self):
        for values in ({}, {'SHIRASU_CHANNEL_ID': ' '}):
            with self.subTest(values=values):
                self.assertIsNone(channel.channel_from_settings(values, RELAY))

    def test_the_relay_hint_is_set_or_taken_from_the_relays(self):
        given = channel.channel_from_settings(
            {'SHIRASU_CHANNEL_ID': f' {CHANNEL_ID} ', 'SHIRASU_CHANNEL_RELAY': 'wss://hint.example.test'}, RELAY
        )
        self.assertEqual(given, channel.Channel(CHANNEL_ID, 'wss://hint.example.test'))
        self.assertEqual(given.root_tag(), ['e', CHANNEL_ID, 'wss://hint.example.test', 'root'])
        default = channel.channel_from_settings({'SHIRASU_CHANNEL_ID': CHANNEL_ID}, ENVIRONMENT['SHIRASU_RELAY_URLS'])
        self.assertEqual(default, channel.Channel(CHANNEL_ID, ''))
        with self.assertRaises(ValueError):
            channel.Channel('x')
        with self.assertRaises(ValueError):
            channel.Channel(CHANNEL_ID, 'https://relay.example.test')

    def test_receiver_settings_and_fingerprint_name_the_channel(self):
        keys = Keys.generate()
        environ = dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY=keys.secret_key().to_hex(), SHIRASU_CHANNEL_ID=CHANNEL_ID)
        with tempfile.TemporaryDirectory() as secrets:
            settings = main.Settings.load(None, environ=environ, secrets_dir=Path(secrets))
            plain = main.Settings.load(
                None, environ=ENVIRONMENT | environ | {'SHIRASU_CHANNEL_ID': ''}, secrets_dir=Path(secrets)
            )
            with self.assertRaisesRegex(ValueError, 'SHIRASU_CHANNEL_ID'):
                main.Settings.load(None, environ=dict(environ, SHIRASU_CHANNEL_ID='x'), secrets_dir=Path(secrets))
        self.assertEqual(settings.channel, channel.Channel(CHANNEL_ID, ''))
        self.assertIn(f'channel={CHANNEL_ID} relay=(none)', main.settings_fingerprint(settings))
        self.assertIn('channel=disabled', main.settings_fingerprint(plain))

    def test_kind_40_content_names_the_channel_and_only_public_relays(self):
        content = json.loads(channel.channel_content(ENVIRONMENT['SHIRASU_RELAY_URLS'] + ',wss://yabu.me'))
        self.assertEqual(
            content,
            {
                'name': 'しらす 災危通報',
                'about': 'みちびき（QZSS）の災危通報を受信して流す非公式のチャンネル。訓練・試験の通報も流します',
                'picture': 'https://shirasu.yabu.me/icon-1024.png',
                'relays': ['wss://yabu.me'],
            },
        )
        self.assertNotIn('secret', channel.channel_content(ENVIRONMENT['SHIRASU_RELAY_URLS']))

    def test_saved_posts_are_read_as_training_by_the_hashtag_or_the_machine_flag(self):
        self.assertTrue(channel.is_training_post([['t', 'qzss'], ['t', '訓練']]))
        self.assertTrue(channel.is_training_post([['L', 'shirasu.flag'], ['l', 'training', 'shirasu.flag']]))
        self.assertFalse(
            channel.is_training_post([['t', 'qzss'], ['l', 'test', 'shirasu.flag'], ['l', 'training', 'x'], ['t']])
        )

    def test_relays_with_a_path_fragment_or_bad_port_are_not_published_by_default(self):
        for url in (
            'wss://relay.example.test/token',
            'wss://relay.example.test/#x',
            'wss://relay.example.test?',
            'wss://h:x',
        ):
            with self.subTest(url=url):
                self.assertIsNone(channel.public_relay(url))
        self.assertEqual(channel.relay_hint('wss://relay.example.test/nostr'), 'wss://relay.example.test/nostr')
        self.assertEqual(
            channel.default_relay('wss://a.example.test/token,wss://b.example.test/'), 'wss://b.example.test/'
        )


def decoded(nmea, **camf):
    report = azarashi.decode(nmea, timestamp=RECEIVED_AT)
    for name, value in camf.items():
        setattr(report.camf, name, value)
    return report


class TrainingReportTests(unittest.TestCase):
    """Test or training from the decoded message, never from the display tags."""

    def test_dcr_classification_7_is_training(self):
        self.assertTrue(channel.is_training_report(azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT)))
        self.assertFalse(channel.is_training_report(azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT)))

    def test_dcx_a1_test_with_a_known_version_is_training(self):
        for nmea in (DCX_TEST_V0, DCX_TEST_V1, JALERT_TEST):
            with self.subTest(nmea=nmea):
                self.assertTrue(channel.is_training_report(decoded(nmea)))
        self.assertFalse(channel.is_training_report(decoded(DCX_TEST_V1, a1=1)))

    def test_dcx_a1_test_with_an_unknown_or_mismatched_version_follows_the_switch(self):
        self.assertFalse(channel.UNKNOWN_VERSION_DCX_TEST_IS_TRAINING)
        for report in (decoded(DCX_TEST_V1, vn=3), decoded(DCX_TEST_V1, vn=0), decoded(DCX_TEST_V1, vn=None)):
            with self.subTest(vn=report.camf.vn):
                self.assertFalse(channel.is_training_report(report))
                with patch.object(channel, 'UNKNOWN_VERSION_DCX_TEST_IS_TRAINING', True):
                    self.assertTrue(channel.is_training_report(report))

    def test_unexpected_input_is_a_normal_report(self):
        broken = decoded(DCX_TEST_V1)
        broken.camf = None
        self.assertFalse(channel.is_training_report(broken))
        self.assertFalse(channel.is_training_report(object()))
        self.assertFalse(channel.is_training_report(decoded(DCX_TEST_V1, a1='0')))


class OutboxPostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.sqlite3'
        self.box = Outbox(self.path, 'account', max_pending=3)
        self.addCleanup(self.box.close)

    def rows(self, key, *keys):
        return [(row_key, signed_note(row_key + '-event'), row_key + '-event') for row_key in keys or post_keys(key)]

    def test_events_must_belong_to_the_post_once_each(self):
        self.assertEqual(post_keys('k'), ('k', 'k:channel'))
        for events in ([], [('other', '{}', 'id')], [('k', '{}', '')], [('k', '{}')], [['k', '{}', 'id']]):
            with self.subTest(events=events), self.assertRaises(ValueError):
                check_events('k', events)
        with self.assertRaisesRegex(ValueError, 'at most one'):
            check_events('k', [('k', '{}', 'a'), ('k', '{}', 'b')])
        with self.assertRaises(ValueError):
            check_events('', [('', '{}', 'a')])

    def test_both_events_are_queued_in_order_and_deduplicate_the_report(self):
        self.assertEqual(self.box.enqueue_events('k', self.rows('k'), 10), 'queued')
        self.assertEqual(self.box.next_due(10)['key'], 'k')
        self.box.mark_sent('k', 11)
        self.assertEqual(self.box.next_due(11)['key'], channel_key('k'))
        self.assertEqual(self.box.enqueue_events('k', self.rows('k'), 12), 'duplicate')
        self.assertEqual(self.box.enqueue('k', signed_note('x'), 'x', 12), 'duplicate')

    def test_a_channel_only_post_still_suppresses_the_report(self):
        self.assertEqual(self.box.enqueue_events('t', self.rows('t', channel_key('t')), 10), 'queued')
        self.assertTrue(self.box.has_event('t'))
        self.assertEqual(self.box.enqueue_events('t', self.rows('t'), 11), 'duplicate')
        self.assertEqual(self.box.snapshot(11)['counts']['pending'], 1)

    def test_capacity_counts_reports_whatever_their_events(self):
        self.assertEqual(self.box.enqueue_events('a', self.rows('a'), 10), 'queued')
        self.assertEqual(self.box.enqueue_events('b', self.rows('b', channel_key('b')), 11), 'queued')
        self.assertEqual(self.box.enqueue('c', signed_note('c'), 'c', 12), 'queued')
        self.assertEqual(self.box.pending_count(), 3)
        self.assertEqual(self.box.enqueue_events('d', self.rows('d'), 13), 'full')
        self.assertEqual(self.box.snapshot(13)['counts']['pending'], 4)  # events
        self.box.mark_sent('a', 14)  # its copy still pending: the report still counts
        self.assertEqual(self.box.pending_count(), 3)
        self.box.mark_sent(channel_key('a'), 15)
        self.assertEqual(self.box.enqueue_events('d', self.rows('d'), 16), 'queued')

    def test_a_one_report_outbox_still_takes_a_two_event_post(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with Outbox(Path(directory.name) / 's.sqlite3', 'account', max_pending=1) as box:
            self.assertEqual(box.enqueue_events('a', self.rows('a'), 10), 'queued')
            self.assertEqual(box.enqueue_events('b', self.rows('b'), 11), 'full')

    def test_the_copy_waits_until_its_post_is_finished_and_shares_its_deadline(self):
        # FIFO: the copy goes only after its kind 1 event is sent, given up or rejected.
        self.box.enqueue_events('k', self.rows('k'), 10)
        self.box.mark_failed('k', 'offline', 11, 5)
        self.assertIsNone(self.box.next_due(12))
        self.assertEqual(self.box.next_due(17)['key'], 'k')
        self.box.close()
        expiring = Outbox(self.path, 'account', max_age_seconds=60)
        self.addCleanup(expiring.close)
        # The copy shares its post's retry deadline: retried to the end, both are given up.
        self.assertIsNone(expiring.next_due(71))
        self.assertEqual(expiring.snapshot(71)['counts']['expired'], 2)

    def test_each_event_is_delivered_or_given_up_on_its_own(self):
        self.box.enqueue_events('k', self.rows('k'), 10)
        self.box.mark_rejected('k', 'blocked: kind 1', 11)
        self.assertEqual(self.box.next_due(11)['key'], channel_key('k'))
        self.box.mark_sent(channel_key('k'), 12)
        self.assertEqual(self.box.snapshot(12)['counts'], {'pending': 0, 'sent': 1, 'expired': 0, 'rejected': 1})

    def test_a_replacing_post_is_saved_unless_the_report_was_posted(self):
        with self.box.connection:
            self.box.save_in_transaction('k', self.rows('k'), 10)
            self.box.save_in_transaction('k', self.rows('k', 'k'), 11)
        self.assertEqual(self.box.snapshot(11)['counts']['pending'], 2)


class ChannelServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.keys = Keys.generate()
        self.nostr = main.Nostr(self.keys.secret_key().to_hex(), RELAY)
        self.nostr.send = AsyncMock()
        self.outbox = Outbox(Path(directory.name) / 'state.sqlite3', self.nostr.identity)
        self.addCleanup(self.outbox.close)
        self.clock = Clock()
        self.channel = channel.Channel(CHANNEL_ID, RELAY)
        self.service = main.Service(self.nostr, self.outbox, asyncio.Event(), clock=self.clock, channel=self.channel)

    def saved(self):
        rows = self.outbox.connection.execute('SELECT key, event_json FROM events ORDER BY created_at, rowid')
        return [(row['key'], Event.from_json(row['event_json'])) for row in rows]

    def assert_copy(self, post, copy):
        self.assertTrue(copy.verify())
        self.assertEqual(copy.kind().as_u16(), 42)
        self.assertEqual(copy.content(), post.content())
        self.assertEqual(copy.created_at().as_secs(), post.created_at().as_secs())
        self.assertEqual(vectors(copy), [['e', CHANNEL_ID, RELAY, 'root'], *vectors(post)])

    async def test_a_normal_report_goes_to_kind_1_then_the_channel(self):
        report = azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT)
        self.assertEqual(self.service.accept(report), 'queued')
        (key, post), (copy_key, copy) = self.saved()
        self.assertEqual(copy_key, channel_key(key))
        self.assertEqual(post.kind().as_u16(), 1)
        self.assertNotIn(['t', '訓練'], vectors(post))
        self.assert_copy(post, copy)
        self.assertEqual(self.service.accept(report), 'duplicate')
        for _ in range(2):
            self.assertTrue(await self.service.publish_one())
        self.assertEqual([call.args[0].kind().as_u16() for call in self.nostr.send.await_args_list], [1, 42])

    async def test_a_training_report_goes_to_the_channel_only(self):
        report = azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT)
        self.assertEqual(self.service.accept(report), 'queued')
        ((key, copy),) = self.saved()
        self.assertTrue(key.endswith(':channel'))
        self.assertEqual(copy.kind().as_u16(), 42)
        self.assertIn(['t', '訓練'], vectors(copy))
        self.assertIn(['l', 'training', 'shirasu.flag'], vectors(copy))
        self.assertEqual(self.service.accept(report), 'duplicate')

    async def test_without_a_channel_a_training_report_is_still_kind_1(self):
        service = main.Service(self.nostr, self.outbox, asyncio.Event(), clock=self.clock)
        service.accept(azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT))
        ((_, post),) = self.saved()
        self.assertEqual(post.kind().as_u16(), 1)

    async def test_a_report_whose_copy_cannot_be_signed_is_counted_and_dropped(self):
        with (
            patch.object(self.nostr, 'build_channel_event', side_effect=RuntimeError('signer')),
            patch.object(main, 'logger'),
        ):
            result = self.service.accept(azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT))
        self.assertEqual(result, 'failed')
        self.assertEqual(self.service.state['discarded_reports'], 1)
        self.assertEqual(self.saved(), [])

    async def test_a_summary_goes_to_the_channel_too_and_a_signing_failure_waits(self):
        completed = []
        collector = SimpleNamespace(complete=lambda batch, events, now: completed.append(events) or 'queued')
        batch = SimpleNamespace(key='summary')
        message = '台風の通報本文。\n\n#QZSS #台風\n---\nNMEA: x'
        with (
            patch.object(self.nostr, 'build_channel_event', side_effect=RuntimeError('signer')),
            patch.object(main, 'logger'),
        ):
            self.service._summarize(collector, batch, lambda: message, (), None, 'typhoon', 1.0, lambda: [], None)
        self.assertEqual(completed, [])
        self.assertIn('typhoon', self.service.signing_failures)
        self.service._summarize(collector, batch, lambda: message, (), None, 'typhoon', 2.0, lambda: [], None)
        ((post, copy),) = completed
        self.assertEqual((post[0], copy[0]), ('summary', 'summary:channel'))
        self.assert_copy(Event.from_json(post[1]), Event.from_json(copy[1]))

    async def test_failed_collections_post_each_report_by_its_rule(self):
        signed = []

        def fail(batch, sign, now):
            signed.extend(sign(row) for row in ({'report_key': 'normal'}, {'report_key': 'drill'}))
            return 0

        def message(row):
            return '通報\n\n#QZSS' + (' #訓練' if row['report_key'] == 'drill' else '') + '\n---\nNMEA: x'

        # The rule comes from row_training (the decoded report), not from the #訓練 of the text.
        self.service._fail_batch(
            Mock(fail=Mock(side_effect=fail)),
            SimpleNamespace(key='b'),
            message,
            'typhoon',
            5.0,
            lambda row: [],
            lambda row: row['report_key'] == 'normal',
        )
        self.assertEqual(
            [[row[0] for row in rows] for rows in signed], [['normal:channel'], ['drill', 'drill:channel']]
        )
        drill_copy = Event.from_json(signed[0][0][1])
        self.assertIn(['t', '訓練'], vectors(drill_copy))  # added: the text had no #訓練

    def test_the_text_fallback_keeps_the_training_hashtag(self):
        report = azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT)
        with patch.object(main, 'report_message', side_effect=ValueError('format')), patch.object(main, 'logger'):
            self.assertIn('#訓練', self.service._text(report))
        with (
            patch.object(main, 'report_message', side_effect=ValueError('format')),
            patch.object(main, 'report_hashtags', side_effect=ValueError('tags')),
            patch.object(main, 'logger'),
        ):
            self.assertIn('#QZSS\n---', self.service._text(report))


class SavedEventsTests(unittest.IsolatedAsyncioTestCase):
    """Real databases: summaries, failed collections, events saved before the channel, backups."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.keys = Keys.generate()
        self.nostr = main.Nostr(self.keys.secret_key().to_hex(), RELAY)
        self.outbox = Outbox(self.root / 'state.sqlite3', self.nostr.identity)
        self.addCleanup(self.outbox.close)
        self.clock = Clock()
        isolate_assembly(self)

    def service(self, with_channel=True):
        return main.Service(
            self.nostr,
            self.outbox,
            asyncio.Event(),
            clock=self.clock,
            channel=channel.Channel(CHANNEL_ID, RELAY) if with_channel else None,
        )

    def saved(self):
        rows = self.outbox.connection.execute(
            'SELECT key, state, event_json, event_id FROM events ORDER BY created_at, rowid'
        )
        return [
            (row['key'], row['state'], main._verified_event(dict(row, identity=self.nostr.identity))) for row in rows
        ]

    def kinds(self):
        return [(key.endswith(':channel'), event.kind().as_u16()) for key, _, event in self.saved()]

    def nankai(self, service, classification):
        page = nankai_page('訓練です。'.encode(), classification=classification)
        self.assertEqual(service.accept(page), 'buffered')
        self.clock.now += 400
        service._summarize_nankai(self.clock())

    def test_a_training_nankai_summary_goes_to_the_channel_only(self):
        self.nankai(self.service(), 7)
        self.assertEqual(self.kinds(), [(True, 42)])
        self.assertIn(['t', '訓練'], vectors(self.saved()[0][2]))

    def test_a_normal_nankai_summary_goes_to_both(self):
        self.nankai(self.service(), 3)
        self.assertEqual(self.kinds(), [(False, 1), (True, 42)])

    def test_a_failed_training_collection_posts_each_page_to_the_channel_only(self):
        with patch.object(main, 'nankai_summary', side_effect=ValueError('no summary')), patch.object(main, 'logger'):
            self.nankai(self.service(), 7)
        self.assertEqual(self.kinds(), [(True, 42)])

    def test_events_saved_before_the_channel_follow_the_rule_once_it_is_set(self):
        before = self.service(with_channel=False)
        before.accept(azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT))
        before.accept(azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT))
        sent = azarashi.decode(DCX_TEST_V1, timestamp=RECEIVED_AT)
        before.accept(sent)
        sent_key = self.saved()[-1][0]
        self.outbox.mark_sent(sent_key, self.clock())
        (normal, normal_post), (drill, drill_post) = [(k, e) for k, _, e in self.saved()[:2]]
        self.outbox.connection.execute(
            'INSERT INTO events (identity, key, event_json, event_id, state, created_at, last_seen, next_attempt_at)'
            " VALUES (?, 'damaged', '{}', 'x', 'pending', 0, 0, 0)",
            (self.nostr.identity,),
        )
        self.outbox.connection.commit()
        service = self.service()
        with patch.object(main, 'logger'):
            self.assertEqual(service.adopt_channel(), (1, 1))
            self.assertEqual(service.adopt_channel(), (0, 0))  # applied once
        rows = {key: (state, event) for key, state, event in self.saved()}
        self.assertEqual(set(rows), {'damaged', normal, channel_key(normal), channel_key(drill), sent_key})
        self.assertEqual(rows[sent_key][0], 'sent')  # already delivered: left as it is
        self.assertEqual(rows[channel_key(drill)][1].content(), drill_post.content())
        self.assertEqual(rows[channel_key(drill)][1].kind().as_u16(), 42)
        self.assertEqual(rows[channel_key(normal)][1].created_at().as_secs(), normal_post.created_at().as_secs())
        # FIFO by receipt time: the damaged row (0), then both reports' events (one second here); an added
        # copy follows what was already saved at the same second, the moved drill keeps its place.
        self.assertEqual(
            [key for key, state, _ in self.saved() if state == 'pending'],
            ['damaged', normal, channel_key(drill), channel_key(normal)],
        )
        self.assertEqual(self.service(with_channel=False).adopt_channel(), (0, 0))

    def test_a_backup_with_channel_events_verifies_and_restores(self):
        service = self.service()
        service.accept(azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT))
        service.accept(azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT))
        backup = self.root / 'backup.sqlite3'
        summary = create_backup(self.root / 'state.sqlite3', backup)
        self.assertEqual(summary['events_verified'], 3)
        self.assertEqual(verify_backup(backup)['events_verified'], 3)
        with Outbox(backup, self.nostr.identity) as restored:
            self.assertEqual(restored.pending_count(), 2)
            self.assertEqual(restored.enqueue_events('x', [('x', signed_note('x'), 'x')], self.clock()), 'queued')

    def test_status_and_metrics_count_delivery_events_and_tell_the_channel_apart(self):
        service = self.service()
        service.accept(azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT))
        service.accept(azarashi.decode(TRAINING_NMEA, timestamp=RECEIVED_AT))
        service.save_status()
        path = self.root / 'state.sqlite3'
        snapshot = read_status(path, now=self.clock())
        self.assertEqual(snapshot['counts']['pending'], 3)
        self.assertEqual(snapshot['channel_counts'], {'pending': 2, 'expired': 0, 'rejected': 0})
        self.assertIn('うちチャンネル', inspection.format_status(dict(snapshot, healthy=True), self.clock()))
        values = Collector(path, clock=self.clock).collect_delivery()
        self.assertEqual((values['pending_reports'], values['channel_pending_events']), (3, 2))

    async def test_the_site_relay_check_reads_the_event_by_id(self):
        event = self.nostr.build_channel_creation()
        client = Mock(
            add_relay=AsyncMock(),
            connect=AsyncMock(),
            shutdown=AsyncMock(),
            fetch_events=AsyncMock(return_value=[event]),
        )
        with patch.object(main, 'ClientBuilder', return_value=Mock(build=Mock(return_value=client))):
            self.assertTrue(await main.relay_has_event(RELAY, event))
            client.fetch_events.return_value = []
            self.assertFalse(await main.relay_has_event(RELAY, event))
        self.assertEqual(client.shutdown.await_count, 2)


class InspectionTests(unittest.TestCase):
    def test_history_and_show_name_the_channel_copy(self):
        def row(key):
            return {
                'key': key,
                'event_id': 'e' * 64,
                'event_json': '{}',
                'state': 'sent',
                'attempts': 0,
                'created_at': 0.0,
                'last_seen': 0.0,
                'next_attempt_at': 0.0,
                'sent_at': 1.0,
                'last_error': '',
            }

        history = inspection.prepare_history({'identity': 'a', 'total': 2, 'events': [row('k'), row('k:channel')]})
        self.assertEqual([record['destination'] for record in history['events']], ['post', 'channel'])
        lines = inspection.format_history(history).splitlines()
        self.assertNotIn('（チャンネル）', lines[3])
        self.assertIn('不明（チャンネル）', lines[4])
        shown = inspection.prepare_event({'identity': 'a', 'event': row('k:channel')})
        self.assertIn('\n通報種別       不明（チャンネル）\n', inspection.format_event(shown))


class CreateChannelTests(CliTestCase):
    def settings(self, keys=None, **values):
        keys = keys or Keys.generate()
        values.setdefault('channel_relay', 'wss://yabu.me')
        relays = 'wss://yabu.me,wss://u:p@private.example.test'
        return main.Settings(keys.secret_key().to_hex(), relays, 'h', 1, str(self.path), **values), keys

    def create(self, settings, *argv, send=None, found=True):
        send = send or AsyncMock()
        with (
            patch.object(main.Settings, 'load', return_value=settings),
            patch.object(main.Nostr, 'connect', new=AsyncMock()),
            patch.object(main.Nostr, 'send', new=send),
            patch.object(main.Nostr, 'close', new=AsyncMock()),
            patch.object(main, 'relay_has_event', new=AsyncMock(return_value=found)) as confirm,
        ):
            return (*self.run_cli('--create-channel', *argv), send, confirm)

    def test_dry_run_saves_and_prints_the_signed_kind_40_event_without_sending(self):
        settings, keys = self.settings()
        code, stdout, stderr, send, _ = self.create(settings, '--dry-run')
        self.assertEqual((code, stderr), (0, ''))
        send.assert_not_awaited()
        event = Event.from_json(stdout)
        self.assertTrue(event.verify())
        self.assertEqual((event.kind().as_u16(), event.author().to_hex()), (40, keys.public_key().to_hex()))
        self.assertEqual(json.loads(event.content())['relays'], ['wss://yabu.me'])
        self.assertEqual(main.channel_creation_path(self.path).read_text(), event.as_json())

    def test_creating_sends_the_saved_event_and_prints_only_its_id_and_retries_resend_it(self):
        settings, keys = self.settings()
        _, shown, _, _, _ = self.create(settings, '--dry-run')
        code, stdout, stderr, send, confirm = self.create(settings)
        self.assertEqual((code, stderr), (0, ''))
        (event,) = send.await_args.args
        self.assertEqual(event.as_json(), shown.strip())  # what --dry-run showed is what is sent
        self.assertEqual(stdout, event.id().to_hex() + '\n')
        self.assertEqual(confirm.await_args.args, ('wss://yabu.me', event))
        # An ACK lost, or the site relay not showing it yet: the next run sends the same event.
        again = self.settings(keys)[0]
        code, stdout2, stderr, send2, _ = self.create(again, found=False)
        self.assertEqual((code, stdout2), (1, ''))
        self.assertIn('does not return the channel event yet', stderr)
        self.assertEqual(send2.await_args.args[0].id().to_hex(), event.id().to_hex())
        code, stdout3, _, _, _ = self.create(again, send=AsyncMock(side_effect=main.DeliveryError('x')))
        self.assertEqual((code, stdout3), (1, ''))
        self.assertEqual(self.create(again)[1], stdout)

    def test_a_saved_event_of_another_key_is_refused(self):
        settings, _ = self.settings()
        self.create(settings, '--dry-run')
        code, stdout, stderr, send, _ = self.create(self.settings()[0])
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn("does not hold this key's signed kind 40 event", stderr)
        send.assert_not_awaited()

    def test_a_parallel_run_is_refused(self):
        settings, _ = self.settings()
        lock = Path(str(main.channel_creation_path(self.path)) + '.lock')
        with lock.open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, stdout, stderr, send, _ = self.create(settings)
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn('Another --create-channel is running', stderr)
        send.assert_not_awaited()

    def test_errors_never_show_relay_credentials(self):
        settings, _ = self.settings()
        secret = main.DeliveryError('wss://u:p@private.example.test refused')
        code, _, stderr, _, _ = self.create(settings, send=AsyncMock(side_effect=secret))
        self.assertEqual(code, 1)
        self.assertNotIn('u:p', stderr)
        with patch.object(main, 'create_channel', new=AsyncMock(side_effect=RuntimeError('wss://u:p@x'))):
            code, _, stderr, _, _ = self.create(settings)
        self.assertEqual((code, stderr.strip()), (1, 'チャンネルを作成できません: RuntimeError'))
        with patch.object(main.Settings, 'load', side_effect=ValueError('bad setting')):
            code, _, stderr = self.run_cli('--create-channel')
        self.assertEqual((code, stderr.strip()), (1, '設定を読み取れません: bad setting'))

    def test_a_configured_channel_or_no_relay_to_confirm_on_is_refused(self):
        for settings, message in (
            (self.settings(channel=channel.Channel(CHANNEL_ID))[0], 'SHIRASU_CHANNEL_ID is already set'),
            (self.settings(channel_relay='')[0], 'set SHIRASU_CHANNEL_RELAY'),
        ):
            with self.subTest(message=message):
                code, stdout, stderr, send, _ = self.create(settings)
                self.assertEqual((code, stdout), (1, ''))
                self.assertIn(message, stderr)
                send.assert_not_awaited()

    def test_dry_run_needs_create_channel(self):
        code, stdout, stderr = self.run_cli('--status', '--dry-run')
        self.assertEqual((code, stdout), (2, ''))
        self.assertIn('--dry-run requires --create-channel', stderr)


if __name__ == '__main__':
    unittest.main()
