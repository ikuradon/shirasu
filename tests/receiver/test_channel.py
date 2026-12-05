"""The NIP-28 channel: settings, the kind 42 copy, and which reports go where (docs/design/nip28-channel.md)."""

import asyncio
from datetime import UTC, datetime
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
from shirasu.outbox import Outbox, channel_key, check_events, post_keys
from tests.receiver.test_cli_main import CliTestCase
from tests.receiver.test_main import MARINE_NMEA, Clock
from tests.receiver.test_outbox import signed_note


CHANNEL_ID = 'ab' * 32
RELAY = 'wss://relay.example.test'
# Hypocenter, report classification 7 (訓練).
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
                'name': 'しらす',
                'about': channel.ABOUT,
                'picture': 'https://shirasu.yabu.me/icon-1024.png',
                'relays': ['wss://yabu.me'],
            },
        )
        self.assertNotIn('secret', channel.channel_content(ENVIRONMENT['SHIRASU_RELAY_URLS']))

    def test_training_is_read_from_the_hashtag_or_the_machine_flag(self):
        self.assertTrue(channel.is_training([['t', 'qzss'], ['t', '訓練']]))
        self.assertTrue(channel.is_training([['L', 'shirasu.flag'], ['l', 'training', 'shirasu.flag']]))
        self.assertFalse(
            channel.is_training([['t', 'qzss'], ['l', 'test', 'shirasu.flag'], ['l', 'training', 'x'], ['t']])
        )


class OutboxPostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.box = Outbox(Path(directory.name) / 'state.sqlite3', 'account', max_pending=3)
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

    def test_a_post_is_saved_whole_or_not_at_all_when_space_runs_out(self):
        self.assertEqual(self.box.enqueue_events('a', self.rows('a'), 10), 'queued')
        self.assertEqual(self.box.enqueue_events('b', self.rows('b'), 11), 'full')
        self.assertEqual(self.box.enqueue('c', signed_note('c'), 'c', 12), 'queued')
        self.assertEqual(self.box.snapshot(12)['counts']['pending'], 3)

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
        report = azarashi.decode(MARINE_NMEA, timestamp=RECEIVED_AT)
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
            result = self.service.accept(azarashi.decode(MARINE_NMEA, timestamp=RECEIVED_AT))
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

        self.service._fail_batch(
            Mock(fail=Mock(side_effect=fail)), SimpleNamespace(key='b'), message, 'typhoon', 5.0, lambda row: []
        )
        self.assertEqual(
            [[row[0] for row in rows] for rows in signed], [['normal', 'normal:channel'], ['drill:channel']]
        )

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
    def settings(self, **values):
        keys = Keys.generate()
        return main.Settings(
            keys.secret_key().to_hex(), 'wss://yabu.me,wss://u:p@private.example.test', 'h', 1, **values
        ), keys

    def test_dry_run_prints_the_signed_kind_40_event_without_sending(self):
        settings, keys = self.settings()
        with (
            patch.object(main.Settings, 'load', return_value=settings),
            patch.object(main.Nostr, 'send', new=AsyncMock()) as send,
        ):
            code, stdout, stderr = self.run_cli('--create-channel', '--dry-run')
        self.assertEqual((code, stderr), (0, ''))
        send.assert_not_awaited()
        event = Event.from_json(stdout)
        self.assertTrue(event.verify())
        self.assertEqual((event.kind().as_u16(), event.author().to_hex()), (40, keys.public_key().to_hex()))
        self.assertEqual(json.loads(event.content())['relays'], ['wss://yabu.me'])

    def test_creating_sends_once_and_prints_only_the_channel_id(self):
        settings, _ = self.settings()
        with (
            patch.object(main.Settings, 'load', return_value=settings),
            patch.object(main.Nostr, 'connect', new=AsyncMock()),
            patch.object(main.Nostr, 'send', new=AsyncMock()) as send,
            patch.object(main.Nostr, 'close', new=AsyncMock()) as close,
        ):
            code, stdout, stderr = self.run_cli('--create-channel')
        self.assertEqual((code, stderr), (0, ''))
        (event,) = send.await_args.args
        self.assertEqual(stdout, event.id().to_hex() + '\n')
        close.assert_awaited_once()

    def test_a_configured_channel_or_a_failed_send_is_refused(self):
        configured, _ = self.settings(channel=channel.Channel(CHANNEL_ID))
        with patch.object(main.Settings, 'load', return_value=configured):
            code, stdout, stderr = self.run_cli('--create-channel')
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn('SHIRASU_CHANNEL_ID is already set', stderr)
        settings, _ = self.settings()
        with (
            patch.object(main.Settings, 'load', return_value=settings),
            patch.object(main.Nostr, 'connect', new=AsyncMock()),
            patch.object(main.Nostr, 'send', new=AsyncMock(side_effect=main.DeliveryError('no relay'))),
            patch.object(main.Nostr, 'close', new=AsyncMock()) as close,
        ):
            code, stdout, stderr = self.run_cli('--create-channel')
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn('チャンネルを作成できません', stderr)
        close.assert_awaited_once()

    def test_dry_run_needs_create_channel(self):
        code, stdout, stderr = self.run_cli('--status', '--dry-run')
        self.assertEqual((code, stdout), (2, ''))
        self.assertIn('--dry-run requires --create-channel', stderr)


if __name__ == '__main__':
    unittest.main()
