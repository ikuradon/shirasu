import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

import azarashi
from azarashi.reports import dcx
from nostr_sdk import Event, Keys, RelayUrl

from shirasu import service as main
from shirasu.backup import create_backup, verify_backup
from shirasu.health import healthy
from shirasu.images.alt import DEFAULT_IMAGE_ALT, image_alt_text
from shirasu.images.protocol import ProtocolError, parse_path
from shirasu.images.publication import ImagePublisher, image_entry
from shirasu.outbox import Outbox, read_status
from tests.posting_helpers import display_tags, hashtag_tags, image_tags, post_footer, seed_sent
from tests.receiver import test_typhoon as typhoon_fixtures


# Valid synthetic null/unknown DCX frames and real DCR examples.
NULL_NMEA = '$QZQSM,55,53B0000DE000000000000000000000000000000000000000000000000E41D10*04'
UNKNOWN_NMEA = '$QZQSM,55,53B0000DFF00000000000000000000000000000000000000000000000B82B78*71'
DCR_NMEA = '$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05'
MARINE_NMEA = '$QZQSM,58,53ADF5A111800283FC5083541042820D5047EA17994309A8622000113240198*7B'
# A one-message report posted at once (marine warnings wait for the rest of their issuance).
WEATHER_NMEA = '$QZQSM,57,C6AD54E0170001B02EE0B03E800000000000000000000000000000101089374*08'
RECEIVED_AT = datetime(2026, 11, 8, tzinfo=UTC)
TYPHOON_NMEA = (
    '$QZQSM,56,C6ADE5A5990002580100008004619010EC80F511B200000000000012D31A380*0C',
    '$QZQSM,57,53ADE5A59900028003001880046320113400F29437000000000000130F45394*7B',
)
IMAGE_KEY = bytes(range(32))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def fake_nostr():
    # Real local cryptography, mocked transport: no production key or network.
    keys = Keys.generate()
    build_event = main.Nostr.build_event
    return SimpleNamespace(
        identity=keys.public_key().to_hex(),
        build_event=Mock(side_effect=lambda text, **kwargs: build_event(SimpleNamespace(keys=keys), text, **kwargs)),
        send=AsyncMock(),
        connect=AsyncMock(),
        connected=AsyncMock(return_value=True),
        close=AsyncMock(),
    )


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.clock = Clock()
        self.nostr = fake_nostr()
        self.outbox = Outbox(self.path, self.nostr.identity)
        self.addCleanup(lambda: self.outbox.close())
        self.stop = asyncio.Event()
        self.service = main.Service(self.nostr, self.outbox, self.stop, clock=self.clock)
        self.report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)
        self.marine = azarashi.decode(MARINE_NMEA, timestamp=RECEIVED_AT)
        self.weather = azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT)
        self.enterContext(patch.object(main, 'logger'))

    def reopen(self, **options):
        self.outbox.close()
        self.outbox = Outbox(self.path, self.nostr.identity, **options)
        self.service = main.Service(self.nostr, self.outbox, self.stop, clock=self.clock)

    def test_summary_waiting_for_outbox_space_is_logged_once_and_not_counted_as_dropped(self):
        collector = Mock(complete=Mock(return_value='full'))
        nankai_a, nankai_b = (
            SimpleNamespace(key='nankai-a', classification=0),
            SimpleNamespace(key='nankai-b', classification=0),
        )
        typhoon = SimpleNamespace(key='typhoon-a')
        for label, batch in (
            ('Nankai', nankai_a),
            ('Nankai', nankai_a),
            ('Nankai', nankai_b),
            ('Nankai', nankai_a),
            ('typhoon', typhoon),
            ('Nankai', nankai_b),
        ):
            self.service._summarize(collector, batch, lambda: '要約', (), None, label, self.clock(), lambda: (), Mock())
        # Every pass retries the saved collection; each waiting summary is logged once.
        self.assertEqual(collector.complete.call_count, 6)
        waiting = [
            call.args[1:] for call in main.logger.warning.call_args_list if call.args[0].startswith('Outbox full')
        ]
        self.assertEqual(waiting, [('Nankai',), ('Nankai',), ('typhoon',)])
        # The reports are kept, so nothing counts as dropped or as a delivery error.
        self.assertNotIn('dropped_full', self.service.state)
        self.assertIsNone(self.service.state.get('last_delivery_error'))
        collector.complete.return_value = 'queued'
        self.service._summarize(
            collector, nankai_a, lambda: '要約', (), None, 'Nankai', self.clock(), lambda: (), Mock()
        )
        collector.complete.return_value = 'full'
        self.service._summarize(
            collector, nankai_a, lambda: '要約', (), None, 'Nankai', self.clock(), lambda: (), Mock()
        )
        self.assertEqual(
            len([call for call in main.logger.warning.call_args_list if call.args[0].startswith('Outbox full')]), 4
        )

    async def test_waiting_summary_keys_are_forgotten_once_nothing_of_their_kind_is_due(self):
        nankai_a, nankai_b = (
            SimpleNamespace(key='nankai-a', classification=0),
            SimpleNamespace(key='nankai-b', classification=0),
        )
        typhoon = SimpleNamespace(key='typhoon-a')
        self.service.nankai = Mock(due=Mock(), complete=Mock(return_value='full'))
        self.service.typhoons = Mock(due=Mock(), complete=Mock(return_value='full'), maintain=Mock(return_value=None))
        self.enterContext(patch.object(main, 'nankai_summary', return_value='南海トラフ'))
        self.enterContext(patch.object(main, 'typhoon_summary', return_value='台風'))
        typhoon.reports, typhoon.update, typhoon.entries = (), False, ()

        async def publish(nankai, typhoon_batch):
            self.service.nankai.due.return_value = nankai
            self.service.typhoons.due.return_value = typhoon_batch
            await self.service.publish_one()

        def waiting_logs():
            return [
                call.args[1] for call in main.logger.warning.call_args_list if call.args[0].startswith('Outbox full')
            ]

        await publish(nankai_a, typhoon)
        await publish(nankai_b, typhoon)
        await publish(nankai_a, typhoon)
        self.assertEqual(
            self.service.full_summaries, {('Nankai', 'nankai-a'), ('Nankai', 'nankai-b'), ('typhoon', 'typhoon-a')}
        )
        self.assertEqual(waiting_logs(), ['Nankai', 'typhoon', 'Nankai'])
        # Nankai collections expired or were replaced: their keys never complete again.
        await publish(None, typhoon)
        self.assertEqual(self.service.full_summaries, {('typhoon', 'typhoon-a')})
        await publish(None, None)
        self.assertEqual(self.service.full_summaries, set())
        # A collection waiting again later is logged again, once.
        await publish(nankai_a, None)
        await publish(nankai_a, None)
        self.assertEqual(waiting_logs(), ['Nankai', 'typhoon', 'Nankai', 'Nankai'])
        self.assertEqual(self.service.full_summaries, {('Nankai', 'nankai-a')})

    async def test_waiting_summary_keys_are_kept_while_signing_backs_off(self):
        batch = SimpleNamespace(key='nankai-a', classification=0)
        self.service.nankai = Mock(due=Mock(return_value=batch), complete=Mock(return_value='full'))
        self.enterContext(patch.object(main, 'nankai_summary', return_value='南海トラフ'))
        await self.service.publish_one()
        self.assertEqual(self.service.full_summaries, {('Nankai', 'nankai-a')})
        # Not asking the collector is not the same as nothing being due.
        self.service.signing_retry_at['Nankai'] = self.clock() + 60
        self.service.nankai.due.return_value = None
        await self.service.publish_one()
        self.service.nankai.due.assert_called_once()
        self.assertEqual(self.service.full_summaries, {('Nankai', 'nankai-a')})

    def test_failed_collection_posts_each_report_and_counts_those_without_text(self):
        signed = []

        def fail(batch, sign, now):
            signed.extend(sign(row) for row in ({'report_key': 'good'}, {'report_key': 'bad'}))
            return 1  # one damaged saved report removed by the collector

        def message(row):
            if row['report_key'] == 'bad':
                raise ValueError('no text')
            return '通報'

        collector = Mock(fail=Mock(side_effect=fail))
        # A report whose machine tags fail is still posted, without them.
        row_tags = Mock(side_effect=ValueError('no tags'))
        self.service._fail_batch(collector, SimpleNamespace(key='batch'), message, 'typhoon', 50.0, row_tags)
        row_tags.assert_called_once_with({'report_key': 'good'})
        self.assertEqual(self.service.state['tag_failures'], 1)
        self.assertEqual(len(signed), 2)
        ((key, event_json, event_id),) = signed[0]
        self.assertEqual(key, 'good')
        self.assertIn(event_id, event_json)
        self.assertIsNone(signed[1])
        self.assertEqual(self.service.state['text_fallbacks'], 1)
        self.assertEqual(self.service.state['discarded_reports'], 2)
        self.assertEqual(self.service.state['last_queued'], 50.0)
        self.assertTrue(self.service.wake.is_set())
        main.logger.exception.assert_called_once()
        main.logger.error.assert_called_once()
        self.assertIn('Removed %s damaged saved %s reports', main.logger.error.call_args.args[0])

    def test_storage_failure_while_failing_a_collection_stops_the_service(self):
        collector = Mock(fail=Mock(side_effect=sqlite3.OperationalError('disk I/O error')))
        # Storage failures are not signing failures: they propagate and stop the service.
        with self.assertRaises(sqlite3.OperationalError):
            self.service._fail_batch(collector, SimpleNamespace(key='batch'), Mock(), 'Nankai', 52.0, Mock())
        self.assertNotIn('Nankai', self.service.signing_failures)
        self.assertIsNone(self.service.state['last_signing_error'])

    def test_status_is_saved_in_one_transaction(self):
        self.service.state['last_received'] = 5.0
        with patch.object(self.outbox, 'set_status', side_effect=AssertionError('one write per value')):
            self.service.save_status()
        status = read_status(self.path, self.clock())['status']
        self.assertEqual((status['heartbeat'], status['last_received'], status['running']), (self.clock(), 5.0, True))

    async def test_null_and_unknown_reports_update_reception_but_are_not_queued(self):
        for sentence, expected_type in ((NULL_NMEA, dcx.NullMsg), (UNKNOWN_NMEA, dcx.Unknown)):
            with self.subTest(report=expected_type.__name__):
                report = azarashi.decode(sentence, timestamp=RECEIVED_AT)
                self.assertIsInstance(report, expected_type)
                self.assertEqual(self.service.accept(report), 'ignored')
        self.assertEqual(self.service.state['last_received'], self.clock())
        self.nostr.build_event.assert_not_called()
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['pending'], 0)

    async def test_real_report_is_durably_signed_and_delivered_with_original_nmea(self):
        self.assertEqual(self.service.accept(self.report), 'queued')
        record = self.outbox.next_due(self.clock())
        event = Event.from_json(record['event_json'])
        self.assertTrue(event.verify())
        self.assertEqual(event.kind().as_u16(), 1)
        self.assertEqual(event.author().to_hex(), self.nostr.identity)
        self.assertEqual(event.content(), f'{self.report}\n\n{post_footer(self.report)}\n---\nNMEA: {DCR_NMEA}')
        self.assertEqual(event.id().to_hex(), record['event_id'])

        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.nostr.send.await_args.args[0].as_json(), record['event_json'])
        self.assertEqual(self.outbox.snapshot(self.clock())['counts'], {'pending': 0, 'sent': 1, 'expired': 0})
        self.assertEqual(self.service.state['last_published'], self.clock())

    async def test_marine_groups_regions_in_the_durably_signed_publication(self):
        expected = (
            '【海上警報】発表（通常）\n'
            '発表時刻：11月8日 17:35 JST\n\n'
            '■ 海上着氷警報\n'
            '・サハリン西方海上\n'
            '・北海道西方海上\n\n'
            '■ 海上風警報\n'
            '・宗谷海峡\n'
            '・北海道西方海上\n'
            '・檜山津軽沖\n'
            '・関東海域南部\n'
            '・沿海州南部沖\n'
            '・能登沖\n'
            f'\n{post_footer(self.marine)}\n---\nNMEA: {MARINE_NMEA}'
        )
        self.assertEqual(self.service.accept(self.marine), 'buffered')
        # Posted once no further message of its issuance has come for the wait.
        self.assertFalse(await self.service.publish_one())
        self.clock.now += main.DEFAULT_MARINE_WAIT_SECONDS
        self.service._summarize_marine()
        record = self.outbox.next_due(self.clock())
        event = Event.from_json(record['event_json'])
        self.assertTrue(event.verify())
        self.assertEqual(event.author().to_hex(), self.nostr.identity)
        self.assertEqual(event.content(), expected)
        self.assertEqual(event.id().to_hex(), record['event_id'])

        self.assertTrue(await self.service.publish_one())
        delivered = self.nostr.send.await_args.args[0]
        self.assertEqual(delivered.as_json(), record['event_json'])
        self.assertEqual(delivered.content(), expected)
        self.assertEqual(self.outbox.snapshot(self.clock())['counts'], {'pending': 0, 'sent': 1, 'expired': 0})

    async def test_old_marine_pending_event_keeps_its_signature_through_retry_and_restart(self):
        old_content = f'{self.marine}\n---\nNMEA: {MARINE_NMEA}'
        self.assertNotEqual(main.report_message(self.marine), old_content)
        old_event = self.nostr.build_event(old_content)
        old_json = old_event.as_json()
        old_id = old_event.id().to_hex()
        self.outbox.enqueue(main.report_key(self.marine), old_json, old_id, self.clock())

        self.assertEqual(self.service.accept(self.marine), 'duplicate')
        self.assertEqual(self.outbox.next_due(self.clock())['event_json'], old_json)
        self.nostr.send.side_effect = [main.DeliveryError('relay temporarily unavailable'), None]
        self.assertTrue(await self.service.publish_one())

        self.reopen()
        self.clock.now += 1
        self.assertEqual(self.service.accept(self.marine), 'duplicate')
        record = self.outbox.next_due(self.clock())
        self.assertEqual(record['event_json'], old_json)
        self.assertEqual(record['event_id'], old_id)
        self.assertEqual(record['attempts'], 1)
        self.assertTrue(await self.service.publish_one())

        self.assertEqual(self.nostr.send.await_count, 2)
        for call in self.nostr.send.await_args_list:
            event = call.args[0]
            self.assertTrue(event.verify())
            self.assertEqual(event.as_json(), old_json)
            self.assertEqual(event.id().to_hex(), old_id)
            self.assertEqual(event.content(), old_content)
        self.assertEqual(self.outbox.snapshot(self.clock())['counts'], {'pending': 0, 'sent': 1, 'expired': 0})

    async def test_seeded_old_marine_is_not_republished_with_the_new_format(self):
        old_content = f'{self.marine}\n---\nNMEA: {MARINE_NMEA}'
        old_event = self.nostr.build_event(old_content)
        old_json = old_event.as_json()
        old_id = old_event.id().to_hex()
        key = main.report_key(self.marine)
        seed_sent(self.outbox, key, old_json, old_id, self.clock() - 100, self.clock())

        self.reopen()
        self.clock.now += 5
        report = azarashi.decode(MARINE_NMEA, timestamp=datetime(2026, 11, 8, 1, tzinfo=UTC))
        self.assertNotEqual(main.report_message(report), old_content)
        self.assertEqual(main.report_key(report), key)
        self.assertEqual(self.service.accept(report), 'duplicate')
        self.assertFalse(await self.service.publish_one())
        self.nostr.send.assert_not_awaited()
        row = self.outbox.connection.execute(
            'SELECT event_json, event_id, state FROM events WHERE identity = ? AND key = ?',
            (self.nostr.identity, key),
        ).fetchone()
        self.assertEqual((row['event_json'], row['event_id'], row['state']), (old_json, old_id, 'sent'))
        self.assertEqual(self.outbox.snapshot(self.clock())['counts'], {'pending': 0, 'sent': 1, 'expired': 0})

    async def test_duplicates_stay_suppressed_after_database_reopen(self):
        self.assertEqual(self.service.accept(self.report), 'queued')
        original = self.outbox.next_due(self.clock())['event_id']
        self.clock.now += 5
        self.assertEqual(self.service.accept(self.report), 'duplicate')
        self.assertEqual(self.outbox.next_due(self.clock())['event_id'], original)
        await self.service.publish_one()

        self.reopen()
        later_report = azarashi.decode(DCR_NMEA, timestamp=datetime(2026, 11, 8, 1, tzinfo=UTC))
        self.assertEqual(self.service.accept(later_report), 'duplicate')
        self.assertFalse(await self.service.publish_one())
        self.nostr.send.assert_awaited_once()

    async def test_failed_delivery_waits_then_retries_the_same_event(self):
        self.service.accept(self.report)
        self.nostr.send.side_effect = [main.DeliveryError('relay unavailable'), None]
        self.assertTrue(await self.service.publish_one())
        self.assertFalse(await self.service.publish_one())
        self.nostr.send.assert_awaited_once()
        self.assertEqual(self.service.state['last_delivery_error'], 'relay unavailable')

        self.clock.now += 1
        self.assertTrue(await self.service.publish_one())
        sent = [call.args[0] for call in self.nostr.send.await_args_list]
        self.assertEqual(sent[0].as_json(), sent[1].as_json())
        self.assertIsNone(self.service.state['last_delivery_error'])
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['sent'], 1)

    async def test_lost_ack_and_restart_reuse_the_already_attempted_event_id(self):
        self.service.accept(self.report)
        self.nostr.send.side_effect = TimeoutError('relay ACK lost')
        await self.service.publish_one()
        attempted_json = self.nostr.send.await_args.args[0].as_json()

        self.reopen()
        self.clock.now += 1
        self.nostr.send.side_effect = None
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.nostr.send.await_args.args[0].as_json(), attempted_json)
        self.assertEqual(self.service.accept(self.report), 'duplicate')

    async def test_fifo_keeps_later_reports_behind_a_retrying_older_report(self):
        self.service.accept(self.report)
        self.clock.now += 0.1
        self.service.accept(self.weather)
        self.nostr.send.side_effect = [main.DeliveryError('temporarily blocked'), None, None]
        await self.service.publish_one()
        # The later report is already due, but cannot overtake the failed head.
        self.assertFalse(await self.service.publish_one())
        self.nostr.send.assert_awaited_once()
        self.clock.now += 1
        await self.service.publish_one()
        await self.service.publish_one()
        contents = [call.args[0].content() for call in self.nostr.send.await_args_list]
        self.assertEqual(
            contents,
            [main.report_message(self.report), main.report_message(self.report), main.report_message(self.weather)],
        )

    async def test_capacity_failure_is_visible_and_can_be_queued_when_capacity_returns(self):
        self.reopen(max_pending=1)
        self.service.accept(self.report)
        self.assertEqual(self.service.accept(self.weather), 'full')
        self.service.save_status()
        status = read_status(self.path, now=self.clock())['status']
        self.assertEqual(status['dropped_full'], 1)
        self.assertIn('Outbox full', status['last_delivery_error'])
        await self.service.publish_one()
        self.assertEqual(self.service.accept(self.weather), 'queued')

    async def test_expired_reports_are_not_delivered_or_revived_by_reception(self):
        self.service.accept(self.report)
        self.clock.now += 3600
        self.assertFalse(await self.service.publish_one())
        self.nostr.send.assert_not_awaited()
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['expired'], 1)
        self.assertEqual(self.service.accept(self.report), 'duplicate')

    async def test_cancellation_preserves_pending_event_for_restart(self):
        self.service.accept(self.report)
        original_json = self.outbox.next_due(self.clock())['event_json']
        started = asyncio.Event()

        async def blocked_send(event):
            started.set()
            await asyncio.Event().wait()

        self.nostr.send.side_effect = blocked_send
        task = asyncio.create_task(self.service.publish_one())
        try:
            await asyncio.wait_for(started.wait(), 1)
        finally:
            task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.reopen()
        record = self.outbox.next_due(self.clock())
        self.assertEqual(record['event_json'], original_json)
        self.assertEqual(record['attempts'], 0)
        self.nostr.send.side_effect = None
        await self.service.publish_one()
        self.assertEqual(self.nostr.send.await_args.args[0].as_json(), original_json)

    async def test_unformattable_report_is_published_as_decoder_text(self):
        with patch.object(main, 'report_message', side_effect=ValueError('broken report')):
            self.assertEqual(self.service.accept(self.weather), 'queued')
        event = Event.from_json(self.outbox.next_due(self.clock())['event_json'])
        self.assertTrue(event.verify())
        self.assertTrue(event.content().startswith(str(self.weather)))
        self.assertTrue(event.content().endswith('NMEA: ' + WEATHER_NMEA))
        self.assertEqual(self.service.state['text_fallbacks'], 1)
        self.assertEqual(self.service.accept(self.weather), 'duplicate')

    async def test_report_that_cannot_be_signed_is_discarded_and_reception_continues(self):
        build_event = self.nostr.build_event.side_effect
        self.nostr.build_event.side_effect = ValueError('cannot sign')
        self.assertEqual(self.service.accept(self.weather), 'failed')
        self.assertEqual(self.service.state['discarded_reports'], 1)
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['pending'], 0)
        self.nostr.build_event.side_effect = build_event
        self.assertEqual(self.service.accept(self.report), 'queued')

    async def test_storage_failure_still_stops_reception(self):
        with patch.object(self.outbox, 'enqueue_events', side_effect=sqlite3.OperationalError('disk I/O error')):
            with self.assertRaises(sqlite3.OperationalError):
                self.service.accept(self.report)

    async def test_permanently_rejected_head_is_set_aside_so_later_reports_go_out(self):
        self.service.accept(self.report)
        self.clock.now += 0.1
        self.service.accept(self.weather)
        self.nostr.send.side_effect = [main.RejectedError('blocked: banned'), None]
        self.assertTrue(await self.service.publish_one())
        self.assertTrue(await self.service.publish_one())
        contents = [call.args[0].content() for call in self.nostr.send.await_args_list]
        self.assertEqual(contents, [main.report_message(self.report), main.report_message(self.weather)])
        self.assertEqual(
            self.outbox.snapshot(self.clock())['counts'], {'pending': 0, 'sent': 1, 'expired': 0, 'rejected': 1}
        )
        self.assertEqual(self.service.accept(self.report), 'duplicate')
        self.assertFalse(await self.service.publish_one())

    async def test_damaged_saved_event_is_quarantined_so_delivery_and_backups_continue(self):
        self.service.accept(self.report)
        self.clock.now += 0.1
        self.service.accept(self.weather)
        with self.outbox.connection:
            self.outbox.connection.execute(
                "UPDATE events SET event_json = '{}' WHERE key = ?", (main.report_key(self.report),)
            )
        self.assertTrue(await self.service.publish_one())
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(
            [call.args[0].content() for call in self.nostr.send.await_args_list], [main.report_message(self.weather)]
        )
        counts = self.outbox.snapshot(self.clock())['counts']
        self.assertEqual((counts['corrupt'], counts.get('rejected', 0)), (1, 0))
        archive = Path(self.directory.name) / 'backup.sqlite3'
        self.assertEqual(verify_backup(create_backup(self.path, archive)['path'])['counts']['corrupt'], 1)
        self.assertEqual(self.service.accept(self.report), 'duplicate')

    async def test_saved_event_signed_by_another_account_is_quarantined(self):
        self.service.accept(self.report)
        other = Keys.generate()
        foreign = main.Nostr.build_event(SimpleNamespace(keys=other), main.report_message(self.report))
        with self.outbox.connection:
            self.outbox.connection.execute(
                'UPDATE events SET event_json = ?, event_id = ?', (foreign.as_json(), foreign.id().to_hex())
            )
        self.assertTrue(await self.service.publish_one())
        self.nostr.send.assert_not_awaited()
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['corrupt'], 1)

    async def test_unexpected_send_error_is_retried_instead_of_stopping_the_publisher(self):
        self.service.accept(self.report)
        self.nostr.send.side_effect = [RuntimeError('internal SDK error'), None]
        self.assertTrue(await self.service.publish_one())
        self.assertIn('internal SDK error', self.service.state['last_delivery_error'])
        self.clock.now += 1
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['sent'], 1)

    async def test_immediate_failures_keep_a_report_for_the_whole_retry_hour(self):
        # With the real backoff, 60 immediate failures end after 54 minutes;
        # the attempt limit must leave the hour to the retry deadline.
        created = self.clock()
        self.service.accept(self.report)
        self.nostr.send.side_effect = main.DeliveryError('relay not connected')
        while self.clock() - created < 3599:
            due = self.outbox.snapshot(self.clock())['next_attempt_at']
            self.clock.now = min(max(due, self.clock()), created + 3599)
            await self.service.publish_one()
        self.assertEqual(self.nostr.send.await_count, 65)
        self.assertEqual(self.outbox.snapshot(self.clock())['counts']['pending'], 1)
        self.clock.now = created + 3600
        self.assertFalse(await self.service.publish_one())
        snapshot = self.outbox.snapshot(self.clock())
        self.assertEqual((snapshot['counts']['expired'], snapshot['expired_total']), (1, 1))

    async def test_health_recovers_after_an_outage_expires_every_waiting_report(self):
        self.service.accept(self.report)
        self.nostr.send.side_effect = main.DeliveryError('relay unavailable')
        self.assertTrue(await self.service.publish_one())
        self.clock.now += 3600
        self.assertFalse(await self.service.publish_one())

        def connected():
            self.stop.set()
            return True

        self.nostr.connected.side_effect = connected
        self.service.state.update(gpsd_connected=True, last_received=self.clock())
        self.clock.now += 1
        await self.service.monitor()
        snapshot = read_status(self.path, now=self.clock())
        self.assertEqual(snapshot['status']['last_delivery_error'], 'relay unavailable')
        self.assertEqual(snapshot['counts'], {'pending': 0, 'sent': 0, 'expired': 1})
        self.assertTrue(healthy(snapshot, self.clock()))

    async def test_monitor_keeps_saving_status_when_relay_state_is_unavailable(self):
        self.nostr.connected.side_effect = RuntimeError('relay pool closed')
        self.service.state['relay_connected'] = True
        task = asyncio.create_task(self.service.monitor())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        self.stop.set()
        await task
        self.assertFalse(read_status(self.path, now=self.clock())['status']['relay_connected'])

    async def test_monitor_logs_when_the_relay_connection_is_lost_and_restored(self):
        # The SDK reconnects by itself and writes nothing to Python logging, so
        # without this the logs never say when the relay was unreachable.
        # A failed status read is unknown, not a lost or restored connection.
        failure = RuntimeError('relay pool busy')
        states = iter([True, failure, True, False, failure, False, True])
        saved = []

        def connected():
            self.stop.set()
            state = next(states)
            if isinstance(state, Exception):
                raise state
            return state

        self.nostr.connected.side_effect = connected
        for _ in range(7):
            self.stop.clear()
            await self.service.monitor()
            saved.append(read_status(self.path, now=self.clock())['status']['relay_connected'])
        self.assertEqual(saved, [True, False, True, False, False, False, True])

        def messages(level, text):
            return [call for call in getattr(main.logger, level).call_args_list if text in call.args[0]]

        self.assertEqual(len(messages('info', 'Relay connected')), 2)
        self.assertEqual(len(messages('warning', 'Relay connection lost')), 1)


class ImageServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.clock = Clock()
        self.nostr = fake_nostr()
        self.outbox = Outbox(self.path, self.nostr.identity)
        self.addCleanup(lambda: self.outbox.close())
        self.stop = asyncio.Event()
        self.images = ImagePublisher('https://images.example.test', 'k1', IMAGE_KEY)
        self.service = main.Service(self.nostr, self.outbox, self.stop, clock=self.clock, images=self.images)
        self.report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)
        self.marine = azarashi.decode(MARINE_NMEA, timestamp=RECEIVED_AT)
        self.weather = azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT)
        self.typhoons = tuple(
            azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC))
            for nmea, ms in zip(TYPHOON_NMEA, (1794228531340, 1794228535353))
        )
        self.enterContext(patch.object(main, 'logger'))

    def reopen(self, *, images=True, nankai_wait_seconds=180, **outbox_options):
        self.outbox.close()
        self.outbox = Outbox(self.path, self.nostr.identity, **outbox_options)
        self.service = main.Service(
            self.nostr,
            self.outbox,
            self.stop,
            clock=self.clock,
            images=self.images if images else None,
            nankai_wait_seconds=nankai_wait_seconds,
        )

    def image_url(self, event):
        tags = [tag.to_vec() for tag in event.tags() if tag.to_vec()[0] == 'imeta']
        self.assertEqual(len(tags), 1)
        url = next(value.removeprefix('url ') for value in tags[0] if value.startswith('url '))
        self.assertIn(url, event.content())
        self.assertIn('m image/png', tags[0])
        return url

    async def test_other_reports_publish_immediately_while_typhoon_points_wait(self):
        self.assertEqual(self.service.accept(self.typhoons[0]), 'buffered')
        self.assertFalse(await self.service.publish_one())
        for report in (self.report, self.weather):
            self.assertEqual(self.service.accept(report), 'queued')
            self.assertTrue(await self.service.publish_one())
            event = self.nostr.send.await_args.args[0]
            url = self.image_url(event)
            self.assertEqual(parse_path(urlsplit(url).path, {'k1': IMAGE_KEY}), (image_entry(report),))
            self.assertIn('alt ' + image_alt_text((image_entry(report),)), image_tags(event)[0])
            self.assertTrue(event.content().endswith('NMEA: ' + report.nmea))
        self.assertEqual(self.service.typhoons.pending_count(), 1)
        self.assertEqual(self.nostr.send.await_count, 2)

    async def test_collection_survives_restart_and_publishes_one_signed_summary(self):
        self.assertEqual(self.service.accept(self.typhoons[0]), 'buffered')
        self.clock.now += 4
        self.assertEqual(self.service.accept(self.typhoons[1]), 'buffered')
        self.reopen()
        self.assertEqual(self.service.typhoons.pending_count(), 2)
        self.clock.now = 1179.9
        self.assertFalse(await self.service.publish_one())
        self.clock.now = 1180
        self.assertTrue(await self.service.publish_one())
        self.nostr.send.assert_awaited_once()
        event = self.nostr.send.await_args.args[0]
        self.assertTrue(event.verify())
        self.assertIn('受信した2時点', event.content())
        self.assertEqual(
            parse_path(urlsplit(self.image_url(event)).path, {'k1': IMAGE_KEY}),
            tuple(image_entry(report) for report in self.typhoons),
        )
        self.assertIn(
            'alt ' + image_alt_text(tuple(image_entry(report) for report in self.typhoons)), image_tags(event)[0]
        )
        self.assertEqual(self.service.typhoons.pending_count(), 0)
        self.assertEqual(self.service.accept(self.typhoons[0]), 'duplicate')
        self.assertFalse(await self.service.publish_one())

    async def test_late_point_publishes_an_updated_complete_track_without_replacing_the_old_event(self):
        self.service.accept(self.typhoons[0])
        self.clock.now += 180
        await self.service.publish_one()
        original = self.nostr.send.await_args.args[0]
        original_json = original.as_json()
        self.clock.now += 1
        self.assertEqual(self.service.accept(self.typhoons[1]), 'buffered')
        self.clock.now += 180
        await self.service.publish_one()
        updated = self.nostr.send.await_args.args[0]
        self.assertIn('【追加更新】', updated.content())
        self.assertEqual(
            parse_path(urlsplit(self.image_url(updated)).path, {'k1': IMAGE_KEY}),
            tuple(image_entry(report) for report in self.typhoons),
        )
        self.assertEqual(
            parse_path(urlsplit(self.image_url(original)).path, {'k1': IMAGE_KEY}), (image_entry(self.typhoons[0]),)
        )
        saved = self.outbox.connection.execute(
            'SELECT event_json FROM events WHERE event_id = ?', (original.id().to_hex(),)
        ).fetchone()
        self.assertEqual(saved['event_json'], original_json)

    async def test_disabling_images_drains_existing_collection_as_text_and_stops_new_buffering(self):
        self.assertEqual(self.service.accept(self.typhoons[0]), 'buffered')
        self.reopen(images=False)
        self.assertEqual(self.service.accept(self.typhoons[0]), 'duplicate')
        self.assertEqual(self.service.accept(self.typhoons[1]), 'queued')
        self.assertEqual(self.service.typhoons.pending_count(), 1)
        self.assertTrue(await self.service.publish_one())
        self.clock.now = 1180
        self.assertTrue(await self.service.publish_one())
        summary = self.nostr.send.await_args.args[0]
        self.assertIn('受信した1時点', summary.content())
        self.assertIn(TYPHOON_NMEA[0], summary.content())
        self.assertEqual(self.service.typhoons.pending_count(), 0)
        for call in self.nostr.send.await_args_list:
            self.assertEqual(display_tags(call.args[0]), hashtag_tags(call.args[0]))
            self.assertNotIn('https://images.', call.args[0].content())
        self.service.save_status()
        self.assertFalse(read_status(self.path, now=self.clock())['status']['images_enabled'])

    async def test_disabling_images_can_reopen_with_a_shorter_delivery_lifetime(self):
        self.service.accept(self.typhoons[0])
        self.reopen(images=False, max_age_seconds=120, nankai_wait_seconds=60)
        self.assertEqual(self.service.typhoons.pending_count(), 1)
        self.assertEqual(self.service.accept(self.report), 'queued')

    async def test_capacity_combines_buffered_points_and_outbox_but_preserves_duplicate_refresh(self):
        self.reopen(max_pending=2)
        self.assertEqual(self.service.accept(self.typhoons[0]), 'buffered')
        self.assertEqual(self.service.accept(self.report), 'queued')
        original = self.outbox.next_due(self.clock())['event_json']
        self.assertEqual(self.service.accept(self.weather), 'full')
        self.assertEqual(self.service.state['dropped_full'], 1)
        self.clock.now += 5
        self.assertEqual(self.service.accept(self.report), 'duplicate')
        self.assertEqual(self.service.accept(self.typhoons[0]), 'duplicate')
        row = self.outbox.connection.execute(
            'SELECT event_json, last_seen FROM events WHERE key = ?', (main.report_key(self.report),)
        ).fetchone()
        self.assertEqual(row['event_json'], original)
        self.assertEqual(row['last_seen'], self.clock())
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.service.accept(self.weather), 'queued')

    async def test_disabled_images_still_count_saved_raw_points_towards_capacity(self):
        self.reopen(max_pending=1)
        self.service.accept(self.typhoons[0])
        self.reopen(images=False, max_pending=1)
        self.assertEqual(self.service.accept(self.report), 'full')
        self.clock.now = 1180
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.service.accept(self.report), 'queued')

    async def test_expired_buffered_points_release_capacity_before_immediate_enqueue(self):
        self.reopen(max_pending=1)
        self.service.accept(self.typhoons[0])
        self.clock.now += 3600
        self.assertEqual(self.service.accept(self.report), 'queued')
        self.assertEqual(self.service.typhoons.pending_count(), 0)

    async def test_image_encoding_failure_keeps_the_text_and_raw_record_deliverable(self):
        with patch.object(ImagePublisher, 'url', side_effect=ProtocolError('bad input')):
            self.assertEqual(self.service.accept(self.report), 'queued')
        self.assertEqual(self.service.state['last_image_error'], 'ProtocolError')
        await self.service.publish_one()
        event = self.nostr.send.await_args.args[0]
        self.assertEqual(event.content(), main.report_message(self.report))
        self.assertEqual(display_tags(event), hashtag_tags(event))
        self.assertTrue(event.verify())

    async def test_alt_failure_keeps_the_image_text_and_original_record_deliverable(self):
        with patch.object(main, 'image_alt_text', side_effect=RuntimeError('description unavailable')):
            self.assertEqual(self.service.accept(self.report), 'queued')
        self.assertIsNone(self.service.state['last_image_error'])
        await self.service.publish_one()
        event = self.nostr.send.await_args.args[0]
        url = self.image_url(event)
        self.assertEqual(parse_path(urlsplit(url).path, {'k1': IMAGE_KEY}), (image_entry(self.report),))
        self.assertIn('alt ' + DEFAULT_IMAGE_ALT, image_tags(event)[0])
        self.assertEqual(event.content().removeprefix(url + '\n\n'), main.report_message(self.report))
        self.assertTrue(event.verify())

    async def test_invalid_receipt_context_falls_back_to_text_without_losing_report(self):
        with patch.object(main, 'image_entry', side_effect=ValueError('naive receipt timestamp')):
            self.assertEqual(self.service.accept(self.report), 'queued')
        self.assertIsNotNone(self.service.state['last_image_error'])
        await self.service.publish_one()
        self.assertEqual(self.nostr.send.await_args.args[0].content(), main.report_message(self.report))

    async def test_summary_encoding_failure_also_publishes_text_and_finishes_collection(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        with patch.object(ImagePublisher, 'url', side_effect=ProtocolError('bad input')):
            self.assertTrue(await self.service.publish_one())
        event = self.nostr.send.await_args.args[0]
        self.assertIn('受信した2時点', event.content())
        for nmea in TYPHOON_NMEA:
            self.assertIn(nmea, event.content())
        self.assertEqual(display_tags(event), hashtag_tags(event))
        self.assertEqual(self.service.typhoons.pending_count(), 0)

    async def test_typhoon_summary_failure_posts_each_point_as_text_and_closes_the_collection(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        with patch('shirasu.service.typhoon_summary', side_effect=ValueError('broken summary')):
            self.assertTrue(await self.service.publish_one())
        self.assertTrue(await self.service.publish_one())
        self.assertFalse(await self.service.publish_one())
        contents = [call.args[0].content() for call in self.nostr.send.await_args_list]
        self.assertCountEqual(contents, [main.report_message(report) for report in self.typhoons])
        self.assertEqual(self.service.state['text_fallbacks'], 1)
        self.assertEqual(self.service.typhoons.pending_count(), 0)
        for report in self.typhoons:
            self.assertEqual(self.service.accept(report), 'duplicate')

    async def test_points_arriving_after_a_failed_summary_are_posted_as_text(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        with patch('shirasu.service.typhoon_summary', side_effect=ValueError('broken summary')):
            await self.service.publish_one()
        late = typhoon_fixtures.report(2)
        self.assertEqual(self.service.accept(late), 'queued')
        self.assertEqual(self.service.accept(late), 'duplicate')
        for report in self.typhoons:
            self.assertEqual(self.service.accept(report), 'duplicate')
        while await self.service.publish_one():
            pass
        event = self.nostr.send.await_args.args[0]
        self.assertEqual(event.content(), main.report_message(late))
        self.assertEqual(image_tags(event), [])
        self.assertEqual(self.nostr.send.await_count, 3)

    async def test_image_failure_keeps_the_summary_as_text(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        with patch.object(main, 'with_image', side_effect=RuntimeError('image bug')):
            self.assertTrue(await self.service.publish_one())
        self.assertFalse(await self.service.publish_one())
        event = self.nostr.send.await_args.args[0]
        self.assertIn('受信した2時点', event.content())
        self.assertEqual(image_tags(event), [])
        self.assertEqual(self.service.typhoons.pending_count(), 0)

    async def test_signing_failure_keeps_the_collection_for_a_later_attempt(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        build_event = self.nostr.build_event.side_effect
        self.nostr.build_event.side_effect = RuntimeError('signer unavailable')
        self.assertFalse(await self.service.publish_one())
        self.assertEqual(self.service.typhoons.pending_count(), 2)
        self.assertNotIn('discarded_reports', self.service.state)
        self.assertIn('signer unavailable', self.service.state['last_signing_error'])
        # The collection backs off instead of trying the signer on every loop.
        attempts = self.nostr.build_event.call_count
        self.assertFalse(await self.service.publish_one())
        self.assertEqual(self.nostr.build_event.call_count, attempts)
        self.nostr.build_event.side_effect = build_event
        self.clock.now += 1
        self.assertTrue(await self.service.publish_one())
        self.assertIsNone(self.service.state['last_signing_error'])
        self.assertIn('受信した2時点', self.nostr.send.await_args.args[0].content())

    async def test_failed_summary_keeps_its_points_while_the_signer_fails(self):
        for report in self.typhoons:
            self.service.accept(report)
        self.clock.now += 180
        build_event = self.nostr.build_event.side_effect
        self.nostr.build_event.side_effect = RuntimeError('signer unavailable')
        with patch('shirasu.service.typhoon_summary', side_effect=ValueError('broken summary')):
            self.assertFalse(await self.service.publish_one())
        # Signing each point failed, so the collection and its points stay saved.
        self.assertEqual(self.service.typhoons.pending_count(), 2)
        self.assertEqual(self.outbox.connection.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)
        self.assertEqual(self.service.state['last_signing_error'], 'RuntimeError: signer unavailable')
        self.assertNotIn('discarded_reports', self.service.state)
        self.assertNotIn('text_fallbacks', self.service.state)
        self.nostr.build_event.side_effect = build_event
        self.clock.now += 1
        with patch('shirasu.service.typhoon_summary', side_effect=ValueError('broken summary')):
            self.assertTrue(await self.service.publish_one())
        self.assertTrue(await self.service.publish_one())
        self.assertFalse(await self.service.publish_one())
        contents = [call.args[0].content() for call in self.nostr.send.await_args_list]
        self.assertCountEqual(contents, [main.report_message(report) for report in self.typhoons])
        self.assertIsNone(self.service.state['last_signing_error'])
        self.assertEqual(self.service.typhoons.pending_count(), 0)

    def test_signing_failure_stays_reported_until_every_kind_recovers(self):
        self.service._signing_failed('Nankai', RuntimeError('signer unavailable'), self.clock())
        self.service._signing_failed('typhoon', RuntimeError('signer unavailable'), self.clock())
        self.service._signing_ok('typhoon')
        self.assertIn('signer unavailable', self.service.state['last_signing_error'])
        self.service.save_status()
        status = self.outbox.snapshot(self.clock())['status']
        self.assertIn('signer unavailable', status['last_signing_error'])
        self.service._signing_ok('Nankai')
        self.assertIsNone(self.service.state['last_signing_error'])

    async def test_undecodable_saved_point_does_not_stop_publication(self):
        for report in self.typhoons:
            self.service.accept(report)
        with self.outbox.connection:
            self.outbox.connection.execute(
                'UPDATE typhoon_reports SET nmea = ? WHERE report_key = ?',
                ('$QZQSM,55,broken*00', main.report_key(self.typhoons[1])),
            )
        self.clock.now += 180
        self.assertTrue(await self.service.publish_one())
        self.assertFalse(await self.service.publish_one())
        self.assertEqual(self.nostr.send.await_args.args[0].content(), main.report_message(self.typhoons[0]))
        self.assertEqual(self.service.state['discarded_reports'], 1)
        self.assertEqual(self.service.typhoons.pending_count(), 0)

    async def test_retry_and_restart_reuse_the_signed_url_after_key_rotation(self):
        self.service.accept(self.report)
        self.nostr.send.side_effect = main.DeliveryError('relay unavailable')
        await self.service.publish_one()
        original = self.nostr.send.await_args.args[0]
        original_url = self.image_url(original)
        self.images = ImagePublisher('https://new-images.example.test', 'k2', b'x' * 32)
        self.reopen()
        self.clock.now += 1
        self.nostr.send.side_effect = None
        with (
            patch.object(ImagePublisher, 'url', side_effect=AssertionError('retry must not regenerate URL')),
            patch.object(main, 'image_alt_text', side_effect=AssertionError('retry must not regenerate ALT')),
        ):
            self.assertTrue(await self.service.publish_one())
        retried = self.nostr.send.await_args.args[0]
        self.assertEqual(retried.as_json(), original.as_json())
        self.assertEqual(self.image_url(retried), original_url)


class NostrTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.keys = Keys.generate()
        self.relay = RelayUrl.parse('wss://relay.example.test')
        self.client = SimpleNamespace(
            connect=AsyncMock(),
            add_relay=AsyncMock(),
            shutdown=AsyncMock(),
            send_event=AsyncMock(return_value=SimpleNamespace(success=[self.relay], failed={})),
        )
        builder = Mock()
        builder.authenticator.return_value = builder
        builder.build.return_value = self.client
        with patch.object(main, 'ClientBuilder', return_value=builder):
            self.nostr = main.Nostr(self.keys.secret_key().to_bech32(), 'wss://relay.example.test')
        self.event = self.nostr.build_event('通報本文\n---\nNMEA: sample')
        self.enterContext(patch.object(main, 'logger'))

    def test_configuration_needs_a_relay_and_exposes_only_the_public_identity(self):
        keys = Keys.generate()
        for relays in ('', ' , ', ','):
            with self.subTest(relays=relays):
                with self.assertRaisesRegex(ValueError, 'At least one Nostr relay'):
                    main.Nostr(keys.secret_key().to_hex(), relays)
        nostr = main.Nostr(keys.secret_key().to_hex(), ' ws://127.0.0.1:1 , ,ws://127.0.0.1:2')
        self.assertEqual(len(nostr.urls), 2)
        self.assertEqual(nostr.identity, keys.public_key().to_hex())

    async def test_real_signature_and_reconnect_before_each_delivery(self):
        self.assertTrue(self.event.verify())
        self.assertEqual(self.event.kind().as_u16(), 1)
        self.assertEqual(self.event.author().to_hex(), self.keys.public_key().to_hex())
        self.assertEqual(self.event.content(), '通報本文\n---\nNMEA: sample')
        await self.nostr.connect()
        await self.nostr.send(self.event)
        await self.nostr.send(self.event)
        self.client.add_relay.assert_awaited_once_with(self.relay)
        self.assertEqual(self.client.connect.await_count, 3)
        self.assertEqual(self.client.send_event.await_count, 2)
        call = self.client.send_event.await_args
        self.assertIs(call.args[0], self.event)
        self.assertEqual(call.kwargs['ok_timeout'].total_seconds(), 10)
        self.assertEqual(call.kwargs['authentication_timeout'].total_seconds(), 10)

    async def test_image_metadata_uses_the_installed_sdk_and_is_covered_by_the_signature(self):
        url = 'https://images.example.test/v1/k1/payload.signature.png'
        event = self.nostr.build_event('通報本文\n\n' + url, image_url=url)
        self.assertTrue(event.verify())
        self.assertEqual(
            [tag.to_vec() for tag in event.tags()], [['imeta', 'url ' + url, 'm image/png', 'alt みちびき受信通報の図']]
        )
        restored = Event.from_json(event.as_json())
        self.assertTrue(restored.verify())
        self.assertEqual([tag.to_vec() for tag in restored.tags()], [tag.to_vec() for tag in event.tags()])

    async def test_hashtags_are_signed_for_plain_and_image_posts_without_tagging_raw_records(self):
        url = 'https://images.example.test/v1/k1/payload.signature.png'
        text = '台風の通報本文。\n\n#QZSS #台風 #訓練\n---\nNMEA: #受信原文'
        expected = [['t', 'qzss'], ['t', '台風'], ['t', '訓練']]
        for image_url in (None, url):
            with self.subTest(image=image_url is not None):
                content = url + '\n\n' + text if image_url else text
                event = self.nostr.build_event(content, image_url=image_url)
                tags = expected + (
                    [['imeta', 'url ' + url, 'm image/png', 'alt みちびき受信通報の図']] if image_url else []
                )
                self.assertEqual(event.content(), content)
                self.assertEqual([tag.to_vec() for tag in event.tags()], tags)
                restored = Event.from_json(event.as_json())
                self.assertTrue(restored.verify())
                self.assertEqual([tag.to_vec() for tag in restored.tags()], tags)

    async def test_specific_image_alt_is_signed_and_text_only_events_have_no_image_metadata(self):
        url = 'https://images.example.test/v1/k1/payload.signature.png'
        alt = '【訓練・試験】【取消】気象警報・注意報。発表日時：2026年11月9日21時50分（JST）。'
        event = self.nostr.build_event('通報本文\n\n' + url, image_url=url, image_alt=alt)
        self.assertEqual([tag.to_vec() for tag in event.tags()], [['imeta', 'url ' + url, 'm image/png', 'alt ' + alt]])
        self.assertTrue(Event.from_json(event.as_json()).verify())
        self.assertEqual(self.nostr.build_event('本文のみ', image_alt=alt).tags(), [])

    async def test_no_ack_is_a_delivery_failure(self):
        for failures in ({self.relay: 'blocked: test rejection'}, {}):
            with self.subTest(failures=bool(failures)):
                self.client.send_event.return_value = SimpleNamespace(success=[], failed=failures)
                with self.assertRaises(main.DeliveryError):
                    await self.nostr.send(self.event)

    async def test_permanent_relay_rejections_are_not_retried(self):
        other = RelayUrl.parse('wss://other.example.test')
        for reason in (
            'blocked: banned',
            'invalid: event too large',
            'pow: difficulty 30 required',
            'restricted: not allowed',
            'blocked:',
        ):
            with self.subTest(reason=reason):
                self.client.send_event.return_value = SimpleNamespace(success=[], failed={self.relay: reason})
                with self.assertRaises(main.RejectedError):
                    await self.nostr.send(self.event)
        for failures in (
            {self.relay: 'rate-limited: slow down'},
            {self.relay: 'timeout'},
            {self.relay: 'rate-limited: current backlog too large'},
            {self.relay: 'event too large'},
            {self.relay: 'error: blocked: by upstream'},
            {self.relay: 'blocked: banned', other: 'relay not connected'},
            {},
        ):
            with self.subTest(failures=failures):
                self.client.send_event.return_value = SimpleNamespace(success=[], failed=failures)
                with self.assertRaises(main.DeliveryError) as raised:
                    await self.nostr.send(self.event)
                self.assertNotIsInstance(raised.exception, main.RejectedError)

    async def test_rejection_requires_every_configured_relay_to_refuse(self):
        other = RelayUrl.parse('wss://other.example.test')
        builder = Mock()
        builder.authenticator.return_value = builder
        builder.build.return_value = self.client
        with patch.object(main, 'ClientBuilder', return_value=builder):
            nostr = main.Nostr(self.keys.secret_key().to_bech32(), 'wss://relay.example.test,wss://other.example.test')
        self.client.send_event.return_value = SimpleNamespace(success=[], failed={self.relay: 'blocked: banned'})
        with self.assertRaises(main.DeliveryError) as raised:
            await nostr.send(self.event)
        self.assertNotIsInstance(raised.exception, main.RejectedError)
        self.client.send_event.return_value = SimpleNamespace(
            success=[], failed={self.relay: 'blocked: banned', other: 'invalid: bad tag'}
        )
        with self.assertRaises(main.RejectedError):
            await nostr.send(self.event)

    async def test_hung_send_is_bounded_by_the_outer_timeout(self):
        async def blocked_send(*args, **kwargs):
            await asyncio.Event().wait()

        self.client.send_event.side_effect = blocked_send
        real_timeout = asyncio.timeout
        with patch.object(main.asyncio, 'timeout', side_effect=lambda seconds: real_timeout(0.01)) as timeout:
            with self.assertRaises(TimeoutError):
                await self.nostr.send(self.event)
        timeout.assert_called_once_with(30)


class OperationalTests(unittest.TestCase):
    def test_image_configuration_loads_explicitly_and_secrets_are_hidden_from_repr(self):
        config = SimpleNamespace(
            SECRET_KEY='private-nostr-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
        )
        environment = {
            'SHIRASU_IMAGE_BASE_URL': 'https://images.example.test',
            'SHIRASU_IMAGE_KEY_ID': 'k1',
            'SHIRASU_IMAGE_SIGNING_KEY': IMAGE_KEY.hex(),
            'SHIRASU_TYPHOON_WAIT_SECONDS': '120',
        }
        with patch.dict(os.environ, environment, clear=True):
            settings = main.Settings.load(config)
        self.assertEqual(settings.images.base_url, environment['SHIRASU_IMAGE_BASE_URL'])
        self.assertEqual(settings.typhoon_wait_seconds, 120)
        self.assertNotIn(config.SECRET_KEY, repr(settings))
        self.assertNotIn(IMAGE_KEY.hex(), repr(settings))
        self.assertNotIn(repr(IMAGE_KEY), repr(settings))
        with patch.dict(os.environ, {'SHIRASU_NANKAI_WAIT_SECONDS': '60'}, clear=True):
            config.RETRY_MAX_AGE_SECONDS = 120
            settings = main.Settings.load(config)
            self.assertIsNone(settings.images)
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaisesRegex(ValueError, 'shorter than the retry lifetime'):
                main.Settings.load(config)

    def test_typhoon_wait_setting_has_a_finite_bounded_collection_window(self):
        config = SimpleNamespace(
            SECRET_KEY='unused-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
        )
        for value in ('0', '-1', '301', 'nan', 'inf', 'invalid'):
            with self.subTest(value=value), patch.dict(os.environ, {'SHIRASU_TYPHOON_WAIT_SECONDS': value}, clear=True):
                with self.assertRaises(ValueError):
                    main.Settings.load(config)

    def test_nankai_wait_applies_without_images_and_precedes_collection_expiry(self):
        config = SimpleNamespace(
            SECRET_KEY='unused-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
            RETRY_MAX_AGE_SECONDS=120,
        )
        with patch.dict(os.environ, {'SHIRASU_NANKAI_WAIT_SECONDS': '60'}, clear=True):
            settings = main.Settings.load(config)
            self.assertEqual(settings.nankai_wait_seconds, 60)
            self.assertIsNone(settings.images)
        for value in ('0', '-1', '120', '301', 'nan', 'inf', 'invalid'):
            with self.subTest(value=value), patch.dict(os.environ, {'SHIRASU_NANKAI_WAIT_SECONDS': value}, clear=True):
                with self.assertRaises(ValueError):
                    main.Settings.load(config)

    def test_settings_load_defaults_and_allow_a_safe_retention_boundary(self):
        config = SimpleNamespace(
            SECRET_KEY='unused-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
        )
        with patch.dict(os.environ, {'SHIRASU_STATE_PATH': '/tmp/test-state.sqlite3'}):
            settings = main.Settings.load(config)
            self.assertEqual(settings.state_path, '/tmp/test-state.sqlite3')
            self.assertEqual(settings.retry_max_age, 3600)
            self.assertEqual(settings.dedup_seconds, 86400)
            self.assertEqual(settings.max_pending, 1000)
            self.assertEqual(settings.read_timeout, 30)

            config.DEDUP_SECONDS = 3660
            self.assertEqual(main.Settings.load(config).dedup_seconds, 3660)
            config.RETRY_MAX_AGE_SECONDS = 0
            config.DEDUP_SECONDS = 60
            self.assertEqual(main.Settings.load(config).retry_max_age, 0)

    def test_disabled_retry_deadline_is_warned_at_startup(self):
        config = SimpleNamespace(
            SECRET_KEY='unused-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
        )
        with patch.object(main, 'logger') as logger:
            main.Settings.load(config)
            logger.warning.assert_not_called()
            config.RETRY_MAX_AGE_SECONDS = 0
            main.Settings.load(config)
            logger.warning.assert_called_once()

    def test_settings_reject_invalid_limits_and_premature_dedup_expiry(self):
        base = dict(
            SECRET_KEY='unused-test-key',
            RELAY_URLS='wss://relay.example.test',
            GPSD_HOST='gpsd.example.test',
            GPSD_PORT=2947,
        )
        for name, value in (
            ('RETRY_MAX_AGE_SECONDS', -1),
            ('RETRY_MAX_AGE_SECONDS', float('nan')),
            ('RETRY_MAX_AGE_SECONDS', float('inf')),
            ('DEDUP_SECONDS', 0),
            ('DEDUP_SECONDS', 3659.9),
            ('DEDUP_SECONDS', float('nan')),
            ('MAX_PENDING', 0),
            ('GPSD_READ_TIMEOUT', 0),
            ('GPSD_READ_TIMEOUT', float('inf')),
        ):
            with self.subTest(setting=name, value=value):
                with self.assertRaises(ValueError):
                    main.Settings.load(SimpleNamespace(**base, **{name: value}))

    def test_health_detects_stale_or_failed_processing(self):
        now = 1000
        state = {
            'running': True,
            'gpsd_connected': True,
            'relay_connected': True,
            'heartbeat': now,
            'last_received': now,
            'last_delivery_error': None,
        }
        snapshot = {'status': state, 'oldest_pending_age_seconds': None}
        self.assertTrue(healthy(snapshot, now))
        for change in (
            {'running': False},
            {'gpsd_connected': False},
            {'relay_connected': False},
            {'heartbeat': now - 90},
            {'heartbeat': now + 1},
            {'last_received': now - 90},
            {'last_delivery_error': 'relay rejected the event'},
        ):
            with self.subTest(change=change):
                self.assertFalse(healthy(dict(snapshot, status=dict(state, **change)), now))
        self.assertFalse(healthy(dict(snapshot, oldest_pending_age_seconds=90), now))
        self.assertTrue(healthy(dict(snapshot, oldest_pending_age_seconds=89), now))

    def test_health_clears_a_delivery_error_once_the_relay_is_confirmed_after_it(self):
        # After an outage the expired reports leave the last error behind with
        # nothing left to send that could clear it.
        now = 1000
        state = {
            'running': True,
            'gpsd_connected': True,
            'relay_connected': True,
            'heartbeat': now,
            'last_received': now,
            'last_delivery_error': 'relay unavailable',
            'last_delivery_error_at': now - 30,
            'relay_confirmed_at': now - 10,
        }
        snapshot = {'status': state, 'counts': {'pending': 0, 'expired': 4}, 'oldest_pending_age_seconds': None}
        self.assertTrue(healthy(snapshot, now))
        for change in ({'relay_confirmed_at': now - 30}, {'relay_confirmed_at': now - 31}, {'relay_connected': False}):
            with self.subTest(change=change):
                self.assertFalse(healthy(dict(snapshot, status=dict(state, **change)), now))
        self.assertFalse(healthy(dict(snapshot, counts={'pending': 1, 'expired': 4}), now))
        self.assertFalse(healthy({'status': state, 'oldest_pending_age_seconds': None}, now))
        # An error saved before failure times were recorded is cleared too.
        del state['last_delivery_error_at']
        self.assertTrue(healthy(snapshot, now))
        del state['relay_confirmed_at']
        self.assertFalse(healthy(snapshot, now))

    def test_daemon_lock_prevents_two_writers_and_is_released(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.sqlite3'
            with main.daemon_lock(path):
                with self.assertRaisesRegex(RuntimeError, 'Another shirasu process'):
                    with main.daemon_lock(path):
                        self.fail('Second daemon obtained the lock')
            with main.daemon_lock(path):
                pass


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.settings = main.Settings(
            'unused-test-key', 'wss://relay.example.test', 'gpsd.example.test', 2947, state_path=str(self.path)
        )
        self.nostr = fake_nostr()
        self.enterContext(patch.object(main, 'Nostr', return_value=self.nostr))
        self.enterContext(patch.object(main, 'logger'))
        self.loop = asyncio.get_running_loop()
        # Tests must not replace the runner's process-wide signal handlers.
        self.enterContext(patch.object(self.loop, 'add_signal_handler'))

    async def test_thread_handoff_and_shutdown_complete_without_deadlock(self):
        stop = asyncio.Event()
        report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)
        loop = self.loop
        receivers = []
        callbacks = []

        class Receiver:
            def __init__(self, host, port, on_report, on_state, thread_stop, **kwargs):
                self.report = on_report
                self.state = on_state
                self.stop = thread_stop
                self.thread_id = None
                self.closed = False
                receivers.append(self)

            def run(self):
                self.thread_id = threading.get_ident()
                self.state(True, None)
                callbacks.append(self.report(report))
                loop.call_soon_threadsafe(stop.set)
                if not self.stop.wait(2):
                    raise RuntimeError('Worker was not stopped')

            def close(self):
                self.closed = True
                self.stop.set()

        with patch.object(main, 'GpsdReceiver', Receiver):
            await asyncio.wait_for(main.run(self.settings, stop), timeout=3)

        self.assertEqual(callbacks, ['queued'])
        self.assertNotEqual(receivers[0].thread_id, threading.get_ident())
        self.assertTrue(receivers[0].closed)
        self.nostr.close.assert_awaited_once()
        snapshot = read_status(self.path)
        self.assertEqual(snapshot['counts']['pending'] + snapshot['counts']['sent'], 1)
        self.assertFalse(snapshot['status']['running'])

    async def test_unformattable_report_does_not_stop_the_receiver(self):
        stop = asyncio.Event()
        report = azarashi.decode(WEATHER_NMEA, timestamp=RECEIVED_AT)
        loop = self.loop
        callbacks = []

        class Receiver:
            def __init__(self, host, port, on_report, on_state, thread_stop, **kwargs):
                self.report = on_report
                self.stop = thread_stop

            def run(self):
                callbacks.append(self.report(report))
                loop.call_soon_threadsafe(stop.set)
                self.stop.wait(2)

            def close(self):
                self.stop.set()

        with (
            patch.object(main, 'GpsdReceiver', Receiver),
            patch.object(main, 'report_message', side_effect=ValueError('broken report')),
        ):
            await asyncio.wait_for(main.run(self.settings, stop), timeout=3)
        self.assertEqual(callbacks, ['queued'])

    async def test_worker_failure_terminates_run_and_closes_resources(self):
        receiver = SimpleNamespace(run=Mock(side_effect=RuntimeError('receiver failed')), close=Mock())
        with patch.object(main, 'GpsdReceiver', return_value=receiver):
            with self.assertRaisesRegex(RuntimeError, 'receiver failed'):
                await asyncio.wait_for(main.run(self.settings, asyncio.Event()), timeout=3)
        receiver.close.assert_called_once()
        self.nostr.close.assert_awaited_once()
        self.assertFalse(read_status(self.path)['status']['running'])

    async def test_callback_timeout_error_propagates_instead_of_becoming_a_wait_timeout(self):
        report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)

        class Receiver:
            def __init__(self, host, port, on_report, on_state, thread_stop, **kwargs):
                self.report = on_report
                self.stop = thread_stop

            def run(self):
                self.report(report)

            def close(self):
                self.stop.set()

        with (
            patch.object(main, 'GpsdReceiver', Receiver),
            patch.object(main.Service, 'accept', new=Mock(side_effect=TimeoutError('database callback failed'))),
        ):
            with self.assertRaisesRegex(TimeoutError, 'database callback failed'):
                await asyncio.wait_for(main.run(self.settings, asyncio.Event()), timeout=3)
        self.nostr.close.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
