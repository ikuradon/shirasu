"""Marine warnings: one post per issuance, each (warning, region) pair once."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import azarashi
from nostr_sdk import Keys

from shirasu import service as main
from shirasu.backup import create_backup, verify_backup
from shirasu.channel import Channel
from shirasu.images.protocol import parse_path
from shirasu.images.publication import ImagePublisher
from shirasu.outbox import Outbox, read_status, report_key
from shirasu.reports.format import marine_pairs
from shirasu.reports.marine import (
    DEFAULT_MARINE_WAIT_SECONDS,
    MAX_BATCH_REPORTS,
    MAX_COLLECTION_SECONDS,
    MarineCollector,
    marine_summary,
    validate_storage,
)
from shirasu.reports.tags import report_tags
from tests.posting_helpers import display_tags, hashtag_tags, image_tags, machine_tags
from tests.receiver.test_main import IMAGE_KEY, WEATHER_NMEA, Clock
from tests.receiver.test_typhoon import mutated, signed_note


# One real issuance (発表 2026-12-07 11:35 JST), received 20 seconds apart from
# 04:06:59Z and posted as six separate posts before this change. Each message
# repeats its pairs to fill eight slots; the issuance is spread over all six.
RECEIVED_MS = 1796616419000
FRAMES = (
    '$QZQSM,56,9AADF61C518002D3F65A7ECB4FD969FB2D3F65A7ECB4FD969FB00011CACB54C*75',
    '$QZQSM,56,53ADF61C518002D3F65A7ECB4FD969FB2D4005A800B50016A00000131A90770*08',
    '$QZQSM,56,C6ADF61C518002D4005A800B50016A002D4005A800B50016A00000104DD862C*73',
    '$QZQSM,56,9AADF61C518002D40A5A814B50296A052D40A5A814B50296A0500011A150BC0*70',
    '$QZQSM,56,53ADF61C518002D40A5A814B50296A05513F6A27ED44FDA89FB00012CC1367C*09',
    '$QZQSM,56,C6ADF61C51800513F6A27ED44FDA89FB513F6A27ED44FDA89FB000100E08AEC*02',
)
EXPECTED_TEXT = (
    '【海上警報】発表（通常）\n'
    '発表時刻：12月7日 11:35 JST\n'
    '\n■ 海上濃霧警報\n'
    '・済州島西海上\n'
    '・長崎西海上\n'
    '・女島南西海上\n'
    '\n■ 海上風警報\n'
    '・済州島西海上\n'
    '\n#QZSS #海上警報\n---\n' + '\n'.join('NMEA: ' + nmea for nmea in FRAMES)
)
# Encoded fields (bit offset, width, value) of a DCR marine message.
TRAINING = (14, 3, 7)
CORRECTION = (41, 2, 1)
CANCELLATION = (41, 2, 2)
MINUTE = 35


def slots(*pairs):
    """Fields that fill the eight (warning, region) slots, repeating the last pair."""
    pairs = list(pairs) + [pairs[-1]] * (8 - len(pairs))
    fields = []
    for index, (code, region) in enumerate(pairs):
        fields.extend(((53 + 19 * index, 5, code), (58 + 19 * index, 14, region)))
    return tuple(fields)


def frame(index=0, changes=(), at=None):
    """A real frame, optionally with changed fields, received ``at`` seconds after the first."""
    seconds = 20 * index if at is None else at
    return azarashi.decode(
        mutated(FRAMES[index], changes), timestamp=datetime.fromtimestamp(RECEIVED_MS / 1000 + seconds, UTC)
    )


def body_lines(text):
    return text.partition('\n---\n')[0].splitlines()


class MarineCollectorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'

    def open(self, wait=DEFAULT_MARINE_WAIT_SECONDS, **options):
        box = Outbox(self.path, 'account-a', **options)
        self.addCleanup(box.close)
        return box, MarineCollector(box, wait)

    def complete(self, collector, now, event_id='marine-event'):
        batch = collector.due(now)
        self.assertIsNotNone(batch)
        self.assertEqual(collector.complete(batch, [(batch.key, signed_note(event_id), event_id)], now), 'queued')
        return batch

    def test_the_six_real_messages_become_one_post_without_repeated_lines(self):
        box, collector = self.open()
        for index in range(6):
            self.assertEqual(collector.accept(frame(index), 20 * index), 'buffered')
        # Posted once no further message has come for the wait.
        self.assertIsNone(collector.due(100 + DEFAULT_MARINE_WAIT_SECONDS - 1))
        batch = collector.due(100 + DEFAULT_MARINE_WAIT_SECONDS)
        self.assertEqual(batch.entries, tuple((nmea, RECEIVED_MS + 20_000 * i) for i, nmea in enumerate(FRAMES)))
        self.assertEqual((batch.update, batch.classification, batch.created_at), (False, 3, 0))
        text = marine_summary(batch)
        self.assertEqual(text, EXPECTED_TEXT)
        lines = [line for line in body_lines(text) if line.startswith('・')]
        self.assertEqual(len(lines), 4)
        self.complete(collector, 160)
        self.assertEqual(collector.pending_count(), 0)
        self.assertEqual(box.pending_count(), 1)
        validate_storage(box.connection)

    def test_each_new_message_extends_the_wait_up_to_the_limit(self):
        _, collector = self.open(wait=60)
        regions = (1010, 1020, 1030, 1040, 1050, 1110, 1120, 1130)
        for step, region in enumerate(regions):
            collector.accept(frame(0, slots((21, region)), at=50 * step), 50 * step)
        # Messages every 50 s would extend the wait forever: the round closes 300 s after its first.
        self.assertIsNone(collector.due(MAX_COLLECTION_SECONDS - 1))
        batch = collector.due(MAX_COLLECTION_SECONDS)
        self.assertEqual(batch.deadline, MAX_COLLECTION_SECONDS)
        self.assertEqual(len(batch.entries), len(regions))

    def test_a_repeated_transmission_neither_extends_the_wait_nor_replaces_the_first_receipt(self):
        _, collector = self.open()
        collector.accept(frame(0), 0)
        repeated = frame(0, at=50)
        self.assertEqual(report_key(repeated), report_key(frame(0)))
        self.assertEqual(collector.accept(repeated, 50), 'duplicate')
        batch = collector.due(DEFAULT_MARINE_WAIT_SECONDS)
        self.assertEqual(batch.entries, ((FRAMES[0], RECEIVED_MS),))

    def test_a_restart_in_the_middle_keeps_collecting_into_one_post(self):
        box, collector = self.open()
        for index in range(3):
            collector.accept(frame(index), 20 * index)
        box.close()
        box, collector = self.open()
        self.assertEqual(collector.pending_count(), 3)
        self.assertEqual(collector.accept(frame(2), 41), 'duplicate')
        for index in range(3, 6):
            self.assertEqual(collector.accept(frame(index), 20 * index), 'buffered')
        before = collector.due(160)
        box.close()
        box, collector = self.open()
        after = collector.due(161)
        self.assertEqual((before.key, before.entries), (after.key, after.entries))
        self.assertEqual(marine_summary(after), EXPECTED_TEXT)
        self.complete(collector, 161)
        # The signed post survives the next restart; a repeat of any message is not posted again.
        box.close()
        box, collector = self.open()
        self.assertEqual(box.pending_count(), 1)
        for index in range(6):
            self.assertEqual(collector.accept(frame(index, at=200 + index), 200 + index), 'duplicate')
        self.assertIsNone(collector.due(400))

    def test_a_later_message_with_only_posted_pairs_is_dropped(self):
        box, collector = self.open()
        for index in range(6):
            collector.accept(frame(index), 20 * index)
        self.complete(collector, 160)
        # The same pairs in another arrangement, later: nothing new to post.
        rearranged = frame(0, slots((20, 5110), (11, 5130), (11, 5110)), at=3000)
        self.assertNotEqual(report_key(rearranged), report_key(frame(0)))
        self.assertEqual(collector.accept(rearranged, 3000), 'duplicate')
        self.assertEqual(collector.pending_count(), 0)
        self.assertIsNone(collector.due(3500))
        self.assertEqual(box.pending_count(), 1)

    def test_a_later_message_with_a_new_pair_is_an_addendum_listing_only_that_pair(self):
        box, collector = self.open()
        for index in range(6):
            collector.accept(frame(index), 20 * index)
        first = self.complete(collector, 160)
        late = frame(0, slots((11, 5110), (20, 5120)), at=600)
        self.assertEqual(collector.accept(late, 600), 'buffered')
        # Messages of the addendum with only posted pairs join it.
        covered = frame(1, slots((11, 5130), (11, 5120)), at=620)
        self.assertEqual(collector.accept(covered, 620), 'buffered')
        batch = collector.due(620 + DEFAULT_MARINE_WAIT_SECONDS)
        self.assertTrue(batch.update)
        self.assertNotEqual(batch.key, first.key)
        self.assertEqual(batch.entries, ((late.nmea, RECEIVED_MS + 600_000), (covered.nmea, RECEIVED_MS + 620_000)))
        text = marine_summary(batch)
        self.assertEqual(
            body_lines(text)[:6],
            [
                '【追加】【海上警報】発表（通常）',
                '発表時刻：12月7日 11:35 JST',
                '同じ発表のうち、先の投稿になかった警報・海域です。',
                '',
                '■ 海上風警報',
                '・長崎西海上',
            ],
        )
        self.assertEqual(sum(line.startswith('・') for line in body_lines(text)), 1)
        self.assertEqual(text.partition('\n---\n')[2].splitlines(), ['NMEA: ' + late.nmea, 'NMEA: ' + covered.nmea])
        self.complete(collector, 680, 'addendum')
        self.assertEqual(box.pending_count(), 2)
        validate_storage(box.connection)

    def test_a_correction_supersedes_the_collected_issue_and_later_issue_messages(self):
        box, collector = self.open()
        collector.accept(frame(0), 0)
        collector.accept(frame(1), 20)
        corrected = frame(2, (CORRECTION,))
        self.assertEqual(collector.accept(corrected, 40), 'buffered')
        self.assertEqual(collector.accept(frame(3), 60), 'duplicate')  # The issue is obsolete now.
        batch = collector.due(100)
        self.assertEqual(batch.entries, ((corrected.nmea, RECEIVED_MS + 40_000),))
        self.assertTrue(body_lines(marine_summary(batch))[0].startswith('【海上警報】訂正'))
        self.assertIsNone(collector.due(10_000) if self.complete(collector, 100) else None)
        validate_storage(box.connection)

    def test_a_cancellation_after_the_post_is_posted_and_suppresses_late_issue_messages(self):
        box, collector = self.open()
        for index in range(6):
            collector.accept(frame(index), 20 * index)
        self.complete(collector, 160)
        cancel = frame(0, (CANCELLATION,), at=300)
        self.assertEqual(collector.accept(cancel, 300), 'buffered')
        batch = collector.due(360)
        self.assertEqual(body_lines(marine_summary(batch))[0], '【取消】海上警報（通常）')
        self.complete(collector, 360, 'cancel')
        self.assertEqual(collector.accept(frame(0, slots((10, 1010)), at=400), 400), 'duplicate')
        self.assertEqual(box.pending_count(), 2)

    def test_a_newer_issuance_makes_late_messages_of_the_older_one_obsolete(self):
        _, collector = self.open()
        collector.accept(frame(0), 0)
        self.complete(collector, 60)
        newer = frame(0, ((MINUTE, 6, 36),), at=3600)
        self.assertEqual(collector.accept(newer, 3600), 'buffered')
        self.assertEqual(collector.accept(frame(5, at=3601), 3601), 'duplicate')
        batch = collector.due(3660)
        self.assertEqual(batch.entries, ((newer.nmea, RECEIVED_MS + 3_600_000),))

    def test_a_training_issuance_is_collected_apart_from_the_regular_one(self):
        _, collector = self.open()
        collector.accept(frame(0), 0)
        drill = frame(1, (TRAINING,))
        self.assertEqual(collector.accept(drill, 1), 'buffered')
        self.assertEqual(collector.accept(frame(2, (TRAINING,)), 2), 'buffered')
        regular = self.complete(collector, 60)
        training = self.complete(collector, 62)
        self.assertEqual((regular.classification, training.classification), (3, 7))
        self.assertEqual(len(training.entries), 2)
        self.assertEqual(body_lines(marine_summary(training))[0], '【訓練・試験】海上警報（発表）')
        self.assertIn('#訓練', marine_summary(training))

    def test_the_shared_capacity_is_respected(self):
        box, collector = self.open(max_pending=2)
        self.assertEqual(collector.accept(frame(0), 0), 'buffered')
        self.assertEqual(collector.accept(frame(1), 1), 'buffered')
        self.assertEqual(collector.accept(frame(2), 2), 'full')
        self.assertEqual(box.pending_count(), 2)
        self.complete(collector, 61)
        self.assertEqual(box.pending_count(), 1)

    def test_one_issuance_holds_at_most_one_image_of_messages(self):
        _, collector = self.open(max_pending=100)
        for index in range(MAX_BATCH_REPORTS):
            self.assertEqual(collector.accept(frame(0, slots((21, 1000 + index)), at=index), index), 'buffered')
        self.assertEqual(collector.accept(frame(0, slots((21, 1000)), at=40), 40), 'duplicate')
        self.assertEqual(collector.accept(frame(0, slots((21, 2000)), at=41), 41), 'immediate')

    def test_messages_that_are_not_collected_are_left_to_the_caller(self):
        _, collector = self.open()
        weather = azarashi.decode(WEATHER_NMEA, timestamp=datetime(2026, 11, 8, tzinfo=UTC))
        self.assertEqual(collector.accept(weather, 0), 'immediate')
        unknown = frame(0, slots((21, 1010)))
        unknown.marine_forecast_regions_raw = unknown.marine_forecast_regions_raw[:-1]
        self.assertEqual(collector.accept(unknown, 0), 'immediate')

    def test_wait_settings_are_bounded(self):
        box, _ = self.open()
        for value in (0, -1, 301, float('nan'), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MarineCollector(box, value)
        box.max_age_seconds = 60
        with self.assertRaises(ValueError):
            MarineCollector(box, 60)
        # A short delivery lifetime: the round closes at the wait, before its messages expire.
        self.assertEqual(MarineCollector(box, 30).limit_seconds, 30)

    def test_pending_messages_expire_with_the_delivery_lifetime(self):
        box, collector = self.open(max_age_seconds=3600)
        collector.accept(frame(0), 0)
        collector.maintain(3600)
        self.assertEqual(collector.pending_count(), 0)
        self.assertIsNone(collector.due(3600))
        validate_storage(box.connection)

    def test_a_backup_copy_holds_the_collection_and_can_resume(self):
        box, collector = self.open()
        for index in range(3):
            collector.accept(frame(index), index)
        copy = Path(self.directory.name) / 'copy.sqlite3'
        with sqlite3.connect(copy) as destination:
            box.connection.backup(destination)
            destination.row_factory = sqlite3.Row
            validate_storage(destination)
        restored = Outbox(copy, 'account-a')
        self.addCleanup(restored.close)
        self.assertEqual(len(MarineCollector(restored).due(70).entries), 3)

    def test_validation_rejects_damaged_collections(self):
        box, collector = self.open()
        collector.accept(frame(0), 0)
        validate_storage(box.connection)
        for statement in (
            "UPDATE marine_reports SET nmea = 'invalid'",
            "UPDATE marine_reports SET report_key = 'incorrect'",
            'UPDATE marine_groups SET deadline = NULL',
            'UPDATE marine_groups SET opened_at = NULL',
            "UPDATE marine_groups SET stream_key = '7'",
            "UPDATE marine_groups SET state = 'superseded'",
            'UPDATE marine_groups SET batches = -1',
            "UPDATE metadata SET value = '9' WHERE name = 'marine_schema_version'",
            'DROP TABLE marine_reports',
        ):
            with self.subTest(statement=statement):
                box.connection.execute('SAVEPOINT bad_copy')
                box.connection.execute(statement)
                with self.assertRaises(ValueError):
                    validate_storage(box.connection)
                box.connection.execute('ROLLBACK TO bad_copy')
                box.connection.execute('RELEASE bad_copy')
        with box.connection:
            box.connection.execute("UPDATE metadata SET value = '9' WHERE name = 'marine_schema_version'")
        with self.assertRaises(RuntimeError):
            MarineCollector(box)

    def test_an_outbox_without_collections_still_validates(self):
        box = Outbox(self.path, 'account-a')
        self.addCleanup(box.close)
        validate_storage(box.connection)


class MarineServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.clock = Clock()
        self.clock.now = 0.0
        # Real local signing (with channel copies), mocked transport.
        self.nostr = main.Nostr(Keys.generate().secret_key().to_hex(), 'wss://relay.example.test')
        self.nostr.send = AsyncMock()
        self.enterContext(patch.object(main, 'logger'))
        self.images = ImagePublisher('https://images.example.test', 'k1', IMAGE_KEY)
        self.open()

    def open(self, *, images=True, channel=None):
        if getattr(self, 'outbox', None) is not None:
            self.outbox.close()
        self.outbox = Outbox(self.path, self.nostr.identity)
        self.addCleanup(self.outbox.close)
        self.service = main.Service(
            self.nostr,
            self.outbox,
            asyncio.Event(),
            clock=self.clock,
            images=self.images if images else None,
            channel=channel,
        )

    async def receive_all(self, indexes=range(6), changes=()):
        for index in indexes:
            self.clock.now = 20 * index
            self.assertEqual(self.service.accept(frame(index, changes)), 'buffered')
            self.assertFalse(await self.service.publish_one())

    async def sent(self):
        events = []
        while await self.service.publish_one():
            events.append(self.nostr.send.await_args.args[0])
        return events

    async def test_the_real_issuance_is_one_post_with_its_image_tags_and_all_messages(self):
        await self.receive_all()
        self.clock.now = 100 + DEFAULT_MARINE_WAIT_SECONDS - 1
        self.assertFalse(await self.service.publish_one())
        self.clock.now += 1
        (event,) = await self.sent()
        self.assertTrue(event.verify())
        (url,) = [value.removeprefix('url ') for value in image_tags(event)[0] if value.startswith('url ')]
        self.assertEqual(event.content(), url + '\n\n' + EXPECTED_TEXT)
        entries = parse_path(urlsplit(url).path, {'k1': IMAGE_KEY})
        self.assertEqual(entries, tuple((nmea, RECEIVED_MS + 20_000 * i) for i, nmea in enumerate(FRAMES)))
        # The image input names every pair of the issuance.
        pairs = {
            pair for nmea, ms in entries for pair in marine_pairs(azarashi.decode(nmea, timestamp=frame(0).timestamp))
        }
        self.assertEqual(pairs, {(11, 5110), (11, 5120), (11, 5130), (20, 5110)})
        self.assertEqual(display_tags(event), [*hashtag_tags(event), *image_tags(event)])
        self.assertEqual(machine_tags(event), report_tags(tuple(frame(i) for i in range(6))))
        # Every message and its repeats stay deduplicated afterwards.
        for index in range(6):
            self.assertEqual(self.service.accept(frame(index, at=500)), 'duplicate')
        self.assertEqual(await self.sent(), [])

    async def test_without_images_the_issuance_is_still_one_text_post(self):
        self.open(images=False)
        await self.receive_all()
        self.clock.now = 1000
        (event,) = await self.sent()
        self.assertEqual(event.content(), EXPECTED_TEXT)
        self.assertEqual(image_tags(event), [])

    async def test_a_restart_in_the_middle_of_collection_posts_once(self):
        await self.receive_all(range(3))
        self.open()
        self.service.save_status()
        self.assertEqual(read_status(self.path, now=self.clock())['status']['marine_buffered_reports'], 3)
        await self.receive_all(range(3, 6))
        self.open()
        self.clock.now = 1000
        (event,) = await self.sent()
        self.assertTrue(event.content().endswith(EXPECTED_TEXT))
        self.open()
        self.clock.now = 2000
        self.assertEqual(await self.sent(), [])

    async def test_a_training_issuance_goes_to_the_channel_only(self):
        self.open(channel=Channel('ab' * 32, 'wss://relay.example.test'))
        await self.receive_all(range(3), (TRAINING,))
        self.clock.now = 1000
        (copy,) = await self.sent()
        self.assertEqual(copy.kind().as_u16(), 42)
        self.assertTrue(copy.content().split('\n\n', 1)[1].startswith('【訓練・試験】海上警報（発表）'))
        self.assertIn(['t', '訓練'], [tag.to_vec() for tag in copy.tags()])

    async def test_a_regular_issuance_goes_to_kind_1_and_the_channel(self):
        self.open(channel=Channel('ab' * 32, 'wss://relay.example.test'))
        await self.receive_all()
        self.clock.now = 1000
        post, copy = await self.sent()
        self.assertEqual((post.kind().as_u16(), copy.kind().as_u16()), (1, 42))
        self.assertEqual(post.content(), copy.content())

    async def test_a_summary_that_cannot_be_made_posts_each_message_as_text(self):
        await self.receive_all(range(2))
        self.clock.now = 1000
        with patch.object(main, 'marine_summary', side_effect=ValueError('broken')):
            events = await self.sent()
        self.assertEqual([event.content() for event in events], [main.report_message(frame(i)) for i in range(2)])
        # Later messages of that issuance are posted on their own, without an image.
        self.assertEqual(self.service.accept(frame(2, at=1001)), 'queued')
        (event,) = await self.sent()
        self.assertEqual(image_tags(event), [])
        self.assertEqual(sum(line.startswith('・') for line in event.content().splitlines()), 1)

    async def test_backups_verify_with_a_collection_in_progress(self):
        await self.receive_all(range(2))
        archive = Path(self.directory.name) / 'backup.sqlite3'
        create_backup(self.path, archive)
        verify_backup(archive)
        with Outbox(archive, self.nostr.identity) as restored:
            self.assertEqual(restored.pending_count(), 2)
            self.assertEqual(len(MarineCollector(restored).due(1000).entries), 2)

    async def test_status_shows_the_messages_waiting(self):
        await self.receive_all(range(2))
        self.service.save_status()
        status = read_status(self.path, now=self.clock())['status']
        self.assertEqual(status['marine_buffered_reports'], 2)


if __name__ == '__main__':
    unittest.main()
