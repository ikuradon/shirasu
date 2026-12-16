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
from shirasu.images import protocol
from shirasu.images.protocol import MAX_REPORTS, MAX_SPAN_MS, parse_path
from shirasu.images.publication import ImagePublisher
from shirasu.outbox import Outbox, read_status, report_key
from shirasu.reports.format import marine_pairs, report_message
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
MINUTE = 35


def minute(value):
    """Another issue time of the same day (as another office's issuance would have)."""
    return (MINUTE, 6, value)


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


def marine_areas(event):
    """The (warning, region) pairs of an event's marine area tags."""
    return {(tag[2], code) for tag in machine_tags(event) if tag[:2] == ['area', 'marine'] for code in tag[3:]}


def region_name(code):
    return frame(0, slots((21, code))).marine_forecast_regions[0]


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
        # A message with only posted pairs adds nothing to the addendum.
        covered = frame(1, slots((11, 5130), (11, 5120)), at=620)
        self.assertEqual(collector.accept(covered, 620), 'duplicate')
        batch = collector.due(600 + DEFAULT_MARINE_WAIT_SECONDS)
        self.assertTrue(batch.update)
        self.assertNotEqual(batch.key, first.key)
        self.assertEqual(batch.entries, ((late.nmea, RECEIVED_MS + 600_000),))
        self.assertEqual(batch.pairs, ((20, 5120),))
        text = marine_summary(batch)
        self.assertEqual(
            body_lines(text)[:6],
            [
                '【追加】【海上警報】発表（通常）',
                '発表時刻：12月7日 11:35 JST',
                '同じ発表のうち、先の投稿になかった警報・解除と海域です。',
                '',
                '■ 海上風警報',
                '・長崎西海上',
            ],
        )
        self.assertEqual(sum(line.startswith('・') for line in body_lines(text)), 1)
        self.assertEqual(text.partition('\n---\n')[2].splitlines(), ['NMEA: ' + late.nmea])
        self.complete(collector, 680, 'addendum')
        self.assertEqual(box.pending_count(), 2)
        validate_storage(box.connection)

    def test_a_correction_supersedes_only_the_regions_it_names(self):
        box, collector = self.open()
        collector.accept(frame(0), 0)  # 濃霧 5110
        collector.accept(frame(1), 20)  # 濃霧 5110, 5120
        corrected = frame(2, (CORRECTION,))  # 濃霧 5120, corrected
        self.assertEqual(collector.accept(corrected, 40), 'buffered')
        # A later issue message of another region is still collected and posted.
        self.assertEqual(collector.accept(frame(3), 60), 'buffered')  # 濃霧 5130
        # One whose only region the correction names is not.
        self.assertEqual(collector.accept(frame(0, slots((20, 5120)), at=61), 61), 'duplicate')
        correction = self.complete(collector, 100)
        self.assertEqual(correction.entries, ((corrected.nmea, RECEIVED_MS + 40_000),))
        self.assertTrue(body_lines(marine_summary(correction))[0].startswith('【海上警報】訂正'))
        issue = collector.due(120)
        self.assertEqual(issue.pairs, ((11, 5110), (11, 5130)))
        self.assertEqual(issue.entries, tuple((FRAMES[i], RECEIVED_MS + 20_000 * i) for i in (0, 1, 3)))
        self.assertEqual(
            [line for line in body_lines(marine_summary(issue)) if line.startswith('・')],
            ['・済州島西海上', '・女島南西海上'],
        )
        self.complete(collector, 120, 'issue')
        self.assertEqual(box.pending_count(), 2)
        validate_storage(box.connection)

    def test_a_newer_issuance_supersedes_only_late_older_pairs_of_its_regions(self):
        _, collector = self.open()
        collector.accept(frame(0), 0)
        self.complete(collector, 60)
        newer = frame(0, (minute(36),), at=3000)  # 濃霧 5110 at 11:36
        self.assertEqual(collector.accept(newer, 3000), 'buffered')
        self.assertEqual(collector.accept(frame(5, at=3001), 3001), 'duplicate')  # 風 5110 of 11:35
        self.assertEqual(collector.accept(frame(3, at=3002), 3002), 'buffered')  # 濃霧 5130 of 11:35
        self.assertEqual(self.complete(collector, 3060).entries, ((newer.nmea, RECEIVED_MS + 3_000_000),))
        late = self.complete(collector, 3062, 'late')
        self.assertEqual((late.update, late.pairs), (True, ((11, 5130),)))

    def test_interleaved_issuances_of_other_offices_lose_no_pair(self):
        box, collector = self.open()
        # Two offices' issuances, a minute apart, for other regions, arrive interleaved.
        west = [frame(index) for index in range(3)]  # 11:35: 5110, 5120
        east = [
            frame(0, (minute(36), *slots(*pairs)), at=index)
            for index, pairs in enumerate((((21, 1010), (21, 1020)), ((11, 1030),), ((0, 1040),)))
        ]
        for step, message in enumerate((west[0], east[0], west[1], east[1], west[2], east[2])):
            self.assertEqual(collector.accept(message, step), 'buffered')
        box.close()
        box, collector = self.open()  # A restart in between loses nothing either.
        first, second = self.complete(collector, 70, 'west'), self.complete(collector, 70, 'east')
        self.assertEqual(first.pairs, ((11, 5110), (11, 5120)))
        self.assertEqual(second.pairs, ((21, 1010), (21, 1020), (11, 1030), (0, 1040)))
        self.assertEqual(len(first.entries) + len(second.entries), 6)
        self.assertEqual(collector.pending_count(), 0)
        validate_storage(box.connection)

    def test_a_clear_is_shown_apart_from_the_warnings(self):
        _, collector = self.open()
        for index in range(6):
            collector.accept(frame(index), 20 * index)
        self.complete(collector, 160)
        # The next issuance clears 済州島西海上 (Dw=0) and keeps 長崎西海上.
        clear = frame(0, (minute(40), *slots((11, 5120), (0, 5110))), at=600)
        self.assertEqual(clear.marine_warning_codes[:2], ['海上濃霧警報', '海上警報解除'])
        self.assertEqual(collector.accept(clear, 600), 'buffered')
        # A late message of the older issuance for the cleared region is not posted.
        self.assertEqual(collector.accept(frame(5, at=601), 601), 'duplicate')
        batch = self.complete(collector, 700)
        self.assertEqual(
            body_lines(marine_summary(batch))[2:-2],
            ['', '■ 海上濃霧警報', '・長崎西海上', '', '■ 海上警報解除', '・済州島西海上'],
        )

    def test_a_warning_and_a_clear_of_one_region_in_one_issuance_are_both_listed_in_any_order(self):
        # Nothing tells which of two messages of one issuance is newer: both are shown.
        expected = ['', '■ 海上濃霧警報', '・済州島西海上', '', '■ 海上警報解除', '・済州島西海上']
        for order in (((11, 5110), (0, 5110)), ((0, 5110), (11, 5110))):
            with self.subTest(order=order):
                self.path.unlink(missing_ok=True)
                box, collector = self.open()
                for step, pair in enumerate(order):
                    collector.accept(frame(0, slots(pair), at=step), step)
                batch = self.complete(collector, 61)
                self.assertEqual(set(batch.pairs), {(11, 5110), (0, 5110)})
                self.assertEqual(body_lines(marine_summary(batch))[2:-2], expected)
                box.close()

    def test_a_warning_and_a_clear_of_one_region_in_one_message_are_both_listed(self):
        message = frame(0, slots((0, 5110), (11, 5110)))
        self.assertEqual(
            body_lines(report_message(message))[2:-2],
            ['', '■ 海上濃霧警報', '・済州島西海上', '', '■ 海上警報解除', '・済州島西海上'],
        )

    def test_a_pair_left_out_of_a_post_is_not_counted_as_posted(self):
        _, collector = self.open()
        # 11:35 濃霧 5110 and 5130 in one message; 11:36 names 5110 first and is posted.
        collector.accept(frame(0, slots((11, 5110), (11, 5130)), at=0), 0)
        collector.accept(frame(0, (minute(36), *slots((0, 5110))), at=1), 1)
        older = self.complete(collector, 60, 'older')
        self.assertEqual(older.pairs, ((11, 5130),))
        self.assertEqual(older.image_entries, ())  # The message also holds the cleared region.
        self.complete(collector, 61, 'newer')
        shown = collector.connection.execute(
            'SELECT shown FROM marine_reports WHERE nmea = ?', (mutated(FRAMES[0], slots((11, 5110), (11, 5130))),)
        ).fetchone()
        self.assertEqual(shown['shown'], '[[11,5130]]')

    def test_a_round_wholly_superseded_closes_without_a_post(self):
        _, collector = self.open()
        collector.accept(frame(0), 0)
        collector.accept(frame(0, (minute(36),), at=1), 1)
        # The 11:35 round is due first, but 11:36 names its only region: it closes unposted.
        self.assertIsNone(collector.due(60))
        self.assertEqual(collector.pending_count(), 1)
        newer = self.complete(collector, 61)
        self.assertEqual(newer.entries, ((mutated(FRAMES[0], (minute(36),)), RECEIVED_MS + 1000),))
        self.assertIsNone(collector.due(1000))
        self.assertEqual(collector.pending_count(), 0)

    def test_the_cancellation_information_type_is_not_a_marine_issuance(self):
        _, collector = self.open()
        # Information type 2 is not defined for marine warnings: posted as received.
        self.assertEqual(collector.accept(frame(0, ((41, 2, 2),)), 0), 'immediate')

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
        alone = frame(0, slots((21, 2000)), at=41)
        self.assertEqual(collector.accept(alone, 41), 'immediate')
        # Once posted on its own, its pairs are known: another message with them is not posted again.
        self.assertEqual(collector.alone_pairs(alone), ((21, 2000),))
        collector.posted_alone(alone, 41, ((21, 2000),))
        self.assertEqual(collector.accept(frame(0, slots((21, 2000), (21, 1000)), at=42), 42), 'duplicate')
        self.assertEqual(len(collector.due(1000).entries), MAX_BATCH_REPORTS)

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
        # A short delivery lifetime does not shorten the round: collected messages do not expire.
        self.assertEqual(MarineCollector(box, 30).limit_seconds, MAX_COLLECTION_SECONDS)

    def test_the_deadline_is_the_wait_after_the_last_message_and_inclusive(self):
        _, collector = self.open(wait=30)
        collector.accept(frame(0), 0)
        collector.accept(frame(1), 25)
        self.assertIsNone(collector.due(54.999))
        self.assertEqual(collector.due(55).deadline, 55)

    def test_a_clock_set_back_never_puts_the_deadline_before_the_round_opened(self):
        box, collector = self.open(wait=30)
        collector.accept(frame(0), 100)
        collector.accept(frame(1), 10)  # The clock went back 90 s.
        # Due at the wait after the new message, but never before the round opened.
        self.assertIsNone(collector.due(99))
        self.assertEqual(collector.due(100).deadline, 100)
        validate_storage(box.connection)

    def test_collected_messages_never_expire_before_they_are_posted(self):
        box, collector = self.open(wait=60, max_age_seconds=120)
        for index in range(6):
            collector.accept(frame(index), 20 * index)
        box.close()
        # Stopped long past the deadline and the delivery lifetime: posted on restart.
        box, collector = self.open(wait=60, max_age_seconds=120)
        collector.maintain(10_000)
        self.assertEqual(collector.pending_count(), 6)
        batch = collector.due(10_000)
        self.assertEqual(marine_summary(batch), EXPECTED_TEXT)
        self.complete(collector, 10_000)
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
            "UPDATE marine_reports SET pairs = '[[11,5120]]'",
            "UPDATE marine_reports SET shown = '[[11,5110]]'",
            'UPDATE marine_groups SET deadline = opened_at + 301',
            'UPDATE marine_groups SET deadline = opened_at - 1',
            'UPDATE marine_groups SET information_type = 2',
            'UPDATE marine_groups SET deadline = NULL',
            'UPDATE marine_groups SET opened_at = NULL',
            "UPDATE marine_groups SET stream_key = '7'",
            "UPDATE marine_reports SET state = 'done'",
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

    async def receive_newer_clear(self):
        """The real 11:35 issuance, then an 11:36 message that clears 済州島西海上."""
        for index in range(6):
            self.clock.now = index
            self.assertEqual(self.service.accept(frame(index, at=index)), 'buffered')
        self.clock.now = 6
        self.assertEqual(self.service.accept(frame(0, (minute(36), *slots((0, 5110))), at=6)), 'buffered')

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
        # Later messages of that issuance with a new pair are posted on their own, without an image.
        self.assertEqual(self.service.accept(frame(2, at=1001)), 'duplicate')  # Its pair was posted.
        self.assertEqual(self.service.accept(frame(3, at=1002)), 'queued')
        (event,) = await self.sent()
        self.assertEqual(image_tags(event), [])
        self.assertEqual(sum(line.startswith('・') for line in event.content().splitlines()), 1)
        # Its pair is known now: the same pair in another message is not posted again.
        self.assertEqual(self.service.accept(frame(0, slots((11, 5130), (11, 5110)), at=1003)), 'duplicate')
        self.assertEqual(await self.sent(), [])

    async def test_a_newer_clear_keeps_the_cleared_area_out_of_an_older_post_its_image_and_tags(self):
        # 11:36 clears 済州島西海上 while 11:35 is still collected.
        await self.receive_newer_clear()
        self.clock.now = 1000
        older, clear = await self.sent()
        self.assertIn('■ 海上警報解除', clear.content())
        self.assertEqual(body_lines(older.content())[2:-2], ['', '■ 海上濃霧警報', '・長崎西海上', '・女島南西海上'])
        # Its messages also name 済州島西海上: no image, and no area tag for it.
        self.assertEqual(image_tags(older), [])
        self.assertEqual(marine_areas(older), {('11', '5120'), ('11', '5130')})
        self.assertNotIn(['l', 'marine:5110', 'shirasu.area'], machine_tags(older))

    async def test_the_fallback_posts_only_unsuperseded_pairs_and_unposted_pairs_stay_new(self):
        await self.receive_newer_clear()
        self.clock.now = 65  # Only 11:35 is due.
        with patch.object(main, 'marine_summary', side_effect=ValueError('broken')):
            events = await self.sent()
        # Frames 1 to 4 hold 長崎西海上 or 女島南西海上; frames 0 and 5 name only the cleared area.
        self.assertEqual(len(events), 4)
        for event in events:
            self.assertNotIn('済州島西海上', body_lines(event.content()))
            self.assertNotIn(('11', '5110'), marine_areas(event))
            self.assertNotIn(('20', '5110'), marine_areas(event))

    async def test_a_message_that_cannot_be_posted_in_the_fallback_leaves_its_pairs_unposted(self):
        await self.receive_all(range(3, 4))  # 女島南西海上
        self.clock.now = 1000
        with (
            patch.object(main, 'marine_summary', side_effect=ValueError('broken')),
            patch.object(main, 'marine_message', side_effect=ValueError('broken')),
        ):
            self.assertEqual(await self.sent(), [])
        # The pair was never shown: another message with it is posted.
        self.assertEqual(self.service.accept(frame(4, at=1001)), 'queued')
        (event,) = await self.sent()
        self.assertIn('・女島南西海上', event.content())

    async def test_a_training_fallback_goes_to_the_channel_only(self):
        self.open(channel=Channel('ab' * 32, 'wss://relay.example.test'))
        await self.receive_all(range(2), (TRAINING,))
        self.clock.now = 1000
        with patch.object(main, 'marine_summary', side_effect=ValueError('broken')):
            events = await self.sent()
        self.assertEqual([event.kind().as_u16() for event in events], [42, 42])

    async def test_the_33rd_message_is_posted_alone_with_only_its_new_pairs(self):
        self.outbox.max_pending = 100
        for index in range(MAX_BATCH_REPORTS):
            self.clock.now = index
            self.assertEqual(self.service.accept(frame(0, slots((21, 1000 + index)), at=index)), 'buffered')
        self.clock.now = 40
        self.assertEqual(self.service.accept(frame(0, slots((21, 1000), (21, 2000)), at=40)), 'queued')
        (alone,) = await self.sent()
        self.assertEqual(
            [line for line in body_lines(alone.content()) if line.startswith('・')], ['・' + region_name(2000)]
        )
        self.assertEqual(marine_areas(alone), {('21', '2000')})
        self.assertEqual(image_tags(alone), [])  # Its message also holds a collected pair.
        self.assertEqual(self.service.accept(frame(0, slots((21, 2000)), at=41)), 'duplicate')

    async def test_a_stored_message_that_no_longer_decodes_falls_back_without_stopping_posting(self):
        await self.receive_all(range(3))  # 5110 / 5110+5120 / 5120
        # Damage the middle message as stored: the decoder rejects it from now on.
        with self.outbox.connection:
            self.outbox.connection.execute(
                'UPDATE marine_reports SET nmea = ? WHERE nmea = ?', (FRAMES[1][:-2] + '00', FRAMES[1])
            )
        self.clock.now = 1000
        events = await self.sent()  # No exception escapes publish_one.
        # Its valid siblings are posted one by one, and its pairs with them.
        self.assertEqual([event.content() for event in events], [main.report_message(frame(i)) for i in (0, 2)])
        self.assertEqual(image_tags(events[0]), [])
        self.assertEqual(self.outbox.connection.execute('SELECT COUNT(*) FROM marine_reports').fetchone()[0], 2)
        # A restart does not fail on it again, and other reports keep posting.
        self.open()
        self.clock.now = 1100
        self.assertEqual(await self.sent(), [])
        weather = azarashi.decode(WEATHER_NMEA, timestamp=datetime(2026, 11, 8, tzinfo=UTC))
        self.assertEqual(self.service.accept(weather), 'queued')
        self.assertEqual(len(await self.sent()), 1)
        # A later message of that issuance with a new pair is posted on its own.
        self.assertEqual(self.service.accept(frame(3, at=1200)), 'queued')
        (later,) = await self.sent()
        self.assertIn('・女島南西海上', later.content())
        verify_backup_copy = Path(self.directory.name) / 'after.sqlite3'
        create_backup(self.path, verify_backup_copy)
        verify_backup(verify_backup_copy)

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


class MarinePreviousIssuanceTests(unittest.IsolatedAsyncioTestCase):
    """Image v7 also gets the previous issuance's messages, to draw what changed."""

    def setUp(self):
        # v7 is not registered in this checkout; the older candidates are not either.
        self.enterContext(patch.object(protocol, 'SUPPORTED_VERSIONS', ('v1', 'v4', 'v5', 'v6', 'v7')))
        MarineServiceTests.setUp(self)
        self.use_version('v7')

    open = MarineServiceTests.open
    sent = MarineServiceTests.sent

    def use_version(self, version):
        self.images = ImagePublisher('https://images.example.test', 'k1', IMAGE_KEY, version=version)
        self.open()

    async def issuance(self, at, messages):
        """Receive (issue minute, extra fields) messages one second apart, then post them."""
        reports = []
        for offset, (issued, fields) in enumerate(messages):
            self.clock.now = at + offset
            reports.append(frame(0, (minute(issued), *fields), at=at + offset))
            self.assertEqual(self.service.accept(reports[-1]), 'buffered')
        self.clock.now = at + 500
        (event,) = await self.sent()
        return [(report.nmea, RECEIVED_MS + (at + i) * 1000) for i, report in enumerate(reports)], event

    async def previous(self, at=0, issued=35):
        entries, _ = await self.issuance(at, [(issued, slots((21, 5110))), (issued, slots((11, 5120)))])
        return entries

    def image_records(self, event):
        (tag,) = image_tags(event)
        url = next(value for value in tag if value.startswith('url '))[4:]
        return list(parse_path(urlsplit(url).path, {'k1': IMAGE_KEY}))

    def alt(self, event):
        (tag,) = image_tags(event)
        return next(value for value in tag if value.startswith('alt '))

    async def test_v7_gets_the_whole_previous_issuance_before_the_current_one(self):
        older = await self.previous(issued=30)
        previous = await self.previous(1000, issued=35)
        current, event = await self.issuance(2000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), previous + current)
        self.assertNotIn(older[0], self.image_records(event))
        # The text, tags and ALT are those of the current issuance.
        self.assertEqual(marine_areas(event), {('22', '5110')})
        self.assertEqual(event.content().count('NMEA: '), 1)
        self.assertIn('発表日時：2026年12月07日11時41分', self.alt(event))

    async def test_messages_of_the_previous_issuance_that_its_posts_did_not_list_are_included(self):
        previous = await self.previous()
        # An addendum of the previous issuance: still the same issuance.
        addendum, event = await self.issuance(1000, [(35, slots((20, 5130)))])
        self.assertEqual(self.image_records(event), addendum)
        current, event = await self.issuance(2000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), previous + addendum + current)

    async def test_older_image_versions_get_only_the_current_messages(self):
        for version in ('v1', 'v4', 'v5', 'v6'):
            with self.subTest(version=version):
                self.path = Path(self.directory.name) / (version + '.sqlite3')
                self.use_version(version)
                await self.previous()
                current, event = await self.issuance(1000, [(41, slots((22, 5110)))])
                self.assertEqual(self.image_records(event), current)

    async def test_an_addendum_gets_no_previous_issuance(self):
        await self.previous()
        await self.issuance(1000, [(41, slots((22, 5110)))])
        addendum, event = await self.issuance(2000, [(41, slots((20, 5130)))])
        self.assertIn('【追加】', event.content())
        self.assertEqual(self.image_records(event), addendum)

    async def test_training_and_regular_issuances_are_not_compared_with_each_other(self):
        await self.issuance(0, [(30, (TRAINING, *slots((21, 5110))))])
        current, event = await self.issuance(1000, [(35, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)
        training, event = await self.issuance(2000, [(41, (TRAINING, *slots((22, 5110))))])
        self.assertEqual(len(self.image_records(event)), 2)  # With the training one only.
        self.assertNotIn(current[0], self.image_records(event))
        self.assertIn(training[0], self.image_records(event))

    async def test_corrections_are_neither_compared_nor_compared_with(self):
        await self.previous(issued=30)
        await self.previous(1000)
        corrected, event = await self.issuance(2000, [(35, (CORRECTION, *slots((22, 5110))))])
        self.assertEqual(self.image_records(event), corrected)
        # The previous time now holds a correction too.
        current, event = await self.issuance(3000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)

    async def test_a_round_that_lists_part_of_its_issuance_is_not_compared(self):
        await self.previous(issued=30)
        messages = [(35, 5110), (35, 5120), (41, 5110)]
        reports = []
        for offset, (issued, region) in enumerate(messages):
            self.clock.now = 1000 + offset
            reports.append(frame(0, (minute(issued), *slots((22, region))), at=1000 + offset))
            self.assertEqual(self.service.accept(reports[-1]), 'buffered')
        self.clock.now = 1500
        events = await self.sent()
        # 11:41 names 5110, so the 11:35 post lists only 5120: no difference for a partial list.
        self.assertEqual(marine_areas(events[0]), {('22', '5120')})
        self.assertEqual([record[0] for record in self.image_records(events[0])], [reports[1].nmea])

    async def test_a_stored_message_that_no_longer_decodes_leaves_the_difference_out(self):
        previous = await self.previous()
        with self.outbox.connection:
            self.outbox.connection.execute(
                'UPDATE marine_reports SET nmea = ? WHERE nmea = ?', (previous[0][0][:-2] + '00', previous[0][0])
            )
        current, event = await self.issuance(1000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)

    async def test_a_url_beyond_the_protocol_limits_leaves_the_difference_out(self):
        self.outbox.max_pending = 100
        await self.issuance(0, [(35, slots((21, 1000 + i))) for i in range(MAX_REPORTS)])
        current, event = await self.issuance(1000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)

    async def test_a_failure_to_read_the_previous_issuance_still_posts_the_current_image(self):
        await self.previous()
        with patch.object(self.service.marine, 'previous_entries', side_effect=RuntimeError('broken')):
            current, event = await self.issuance(1000, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)

    async def test_a_database_failure_while_reading_the_previous_issuance_is_not_hidden(self):
        await self.previous()
        self.clock.now = 1000
        self.service.accept(frame(0, (minute(41), *slots((22, 5110))), at=1000))
        self.clock.now = 1500
        broken = patch.object(self.service.marine, 'previous_entries', side_effect=sqlite3.OperationalError)
        with broken, self.assertRaises(sqlite3.OperationalError):
            await self.service.publish_one()

    async def test_a_previous_issuance_with_waiting_messages_is_not_compared(self):
        await self.previous()
        self.clock.now = 1000
        current = frame(0, (minute(41), *slots((22, 5110))), at=1000)
        self.assertEqual(self.service.accept(current), 'buffered')
        self.clock.now = 1001
        self.assertEqual(self.service.accept(frame(0, slots((20, 5130)), at=1001)), 'buffered')
        # The 11:41 round is due; the 11:35 addendum is not yet.
        self.clock.now = 1000 + DEFAULT_MARINE_WAIT_SECONDS
        (event,) = await self.sent()
        self.assertEqual([record[0] for record in self.image_records(event)], [current.nmea])

    async def test_issuances_received_more_than_the_url_span_apart_are_not_compared(self):
        # Kept longer than one URL's receipt times may span.
        self.outbox.dedup_seconds = 3 * MAX_SPAN_MS / 1000
        await self.previous()
        at = MAX_SPAN_MS // 1000 + 3600
        current, event = await self.issuance(at, [(41, slots((22, 5110)))])
        stored = self.outbox.connection.execute('SELECT COUNT(*) FROM marine_reports').fetchone()[0]
        self.assertEqual(stored, 3)  # The previous issuance is still there; only the span rules it out.
        self.assertEqual(self.image_records(event), current)

    async def test_an_issuance_older_than_the_retention_is_not_compared(self):
        self.outbox.dedup_seconds = 3600
        await self.previous()
        current, event = await self.issuance(7200, [(41, slots((22, 5110)))])
        self.assertEqual(self.image_records(event), current)


if __name__ == '__main__':
    unittest.main()
