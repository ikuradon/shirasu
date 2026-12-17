"""Follow-up posts as NIP-10 replies (docs/design/post-volume.md 1章, success criteria C1-C7)."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import azarashi
from nostr_sdk import Event, Keys

from shirasu import service as main
from shirasu.backup import create_backup, verify_backup
from shirasu.channel import Channel
from shirasu.images.publication import ImagePublisher
from shirasu.outbox import MAX_ATTEMPTS, THREAD_MAX_AGE_SECONDS, Outbox, PostThread, ThreadRoot, channel_key
from tests.receiver.test_channel import CHANNEL_ID, DCX_TEST_V0, JALERT_TEST, RELAY
from tests.receiver.test_main import IMAGE_KEY, WEATHER_NMEA, Clock
from tests.receiver.test_marine import CORRECTION, frame, minute, slots
from tests.receiver.test_nankai_publication import isolate_assembly, nankai_page
from tests.receiver.test_outbox import signed_note
from tests.receiver.test_typhoon import FRAMES as TYPHOON_FRAMES
from tests.receiver.test_typhoon import mutated


RECEIVED_AT = datetime(2026, 11, 9, 12, tzinfo=UTC)
HINT = 'wss://hint.example.test'
# Weather: two warnings, (region 12000, sub 22) and (region 16000, sub 22).
TOKYO, OSAKA = 12000, 16000
ISSUE, CLEAR = 1, 2
# Marine warnings and regions (test_marine).
WIND, FOG, STORM, TYPHOON_WARNING = 20, 11, 22, 23
WEST, SOUTH, EAST = 5110, 5120, 5130


def decoded(nmea, changes=()):
    return azarashi.decode(mutated(nmea, changes), timestamp=RECEIVED_AT)


def weather(state=ISSUE, areas=((TOKYO, 22),), classification=2, information=0):
    """A real weather message with its state, areas and metadata replaced."""
    changes = [(14, 3, classification), (41, 2, information), (53, 3, state)]
    for index in range(6):
        region, sub = areas[index] if index < len(areas) else (0, 0)
        changes += [(56 + 24 * index, 5, sub), (61 + 24 * index, 19, region)]
    return decoded(WEATHER_NMEA, changes)


def lalert(a1, ex1=1101, a3=1, a4=1, version=None):
    changes = [(24, 2, a1), (35, 5, a3), (40, 7, a4), (146, 16, ex1)]
    if version is not None:
        changes.append((214, 6, version))
    return decoded(DCX_TEST_V0, changes)


def jalert(a1, mode=0, bits=1 << 29, a4=95):
    return decoded(JALERT_TEST, [(24, 2, a1), (40, 7, a4), (146, 1, mode), (147, 64, bits)])


def municipalities(*codes):
    """EX9 of a J-Alert in municipality mode (EX8=1): four 16-bit codes."""
    codes = [*codes, 0, 0, 0, 0][:4]
    return sum(code << shift for code, shift in zip(codes, (48, 32, 16, 0), strict=True))


def marine(*pairs, index=0, at=0, extra=()):
    return frame(index, (*slots(*pairs), *extra), at=at)


def vectors(event):
    return [tag.to_vec() for tag in event.tags()]


def reply_root(event):
    """The root a kind 1 event replies to, or None."""
    for tag in vectors(event):
        if tag[0] == 'e' and tag[3:4] == ['root'] and event.kind().as_u16() == 1:
            return tag[1]
    return None


def without_reply_tags(event):
    return [tag for tag in vectors(event) if tag[0] not in ('e', 'p')]


class FollowUpCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / 'state.sqlite3'
        self.nostr = main.Nostr(Keys.generate().secret_key().to_hex(), RELAY)
        self.nostr.send = AsyncMock()
        self.clock = Clock()
        self.images = ImagePublisher('https://images.example.test', 'k1', IMAGE_KEY)
        self.enterContext(patch.object(main, 'logger'))
        isolate_assembly(self)
        self.outbox = None
        self.start()

    def start(self, path=None, **options):
        """A receiver (again) on the state database: what a restart does."""
        if self.outbox is not None:
            self.outbox.close()
        channel = options.pop('channel', None)
        images = options.pop('images', None)
        follow_up_replies = options.pop('follow_up_replies', True)
        self.outbox = Outbox(path or self.path, self.nostr.identity, **options)
        self.addCleanup(self.outbox.close)
        self.service = main.Service(
            self.nostr,
            self.outbox,
            asyncio.Event(),
            clock=self.clock,
            channel=channel,
            images=images,
            reply_relay=HINT,
            follow_up_replies=follow_up_replies,
        )

    def saved(self):
        rows = self.outbox.connection.execute('SELECT key, event_json FROM events ORDER BY rowid')
        return [(row['key'], Event.from_json(row['event_json'])) for row in rows]

    def records(self):
        rows = self.outbox.connection.execute('SELECT thread_key, event_id FROM post_threads ORDER BY thread_key')
        return {row['thread_key']: row['event_id'] for row in rows}

    def post(self, report):
        """Accept a report posted on its own; return its newest saved event."""
        self.assertEqual(self.service.accept(report), 'queued')
        return self.saved()[-1][1]

    def collect(self, *reports):
        """Buffer reports and sign their summary once the collection is due; return it."""
        before = len(self.saved())
        for report in reports:
            self.assertEqual(self.service.accept(report), 'buffered')
        self.clock.now += 400
        self.service._summarize_nankai(self.clock())
        if self.service.typhoons is not None:
            self.service._summarize_typhoons(self.service.typhoons)
        self.service._summarize_marine()
        ((_, event), *_) = self.saved()[before:]
        return event

    def head_key(self, event):
        return next(key for key, saved in self.saved() if saved.id() == event.id())

    def assertReply(self, event, root):
        author = self.nostr.identity
        self.assertEqual(
            vectors(event)[:2], [['e', root.id().to_hex(), HINT, 'root', author], ['p', author]], 'not a reply'
        )
        self.assertEqual([tag[0] for tag in vectors(event)].count('e'), 1)
        self.assertTrue(event.verify())

    def assertTopLevel(self, event):
        self.assertEqual([tag for tag in vectors(event) if tag[0] in ('e', 'p')], [])


class FollowUpKindTests(FollowUpCase):
    """C1: each of F1-F6 replies to its recorded original, and only to it."""

    def test_f1_a_marine_addendum_replies_to_the_first_post_of_its_issuance(self):
        first = self.collect(marine((WIND, WEST)))
        second = self.collect(marine((WIND, SOUTH), index=1))
        third = self.collect(marine((FOG, EAST), index=2))
        self.assertTopLevel(first)
        self.assertReply(second, first)
        self.assertReply(third, first)
        self.assertIn('【追加】', second.content())

    def test_f1_another_issuance_is_not_a_reply(self):
        self.collect(marine((WIND, WEST)))
        self.assertTopLevel(self.collect(marine((WIND, SOUTH), extra=(minute(36),))))
        # A correction is its own issuance.
        self.assertTopLevel(self.collect(marine((WIND, EAST), extra=(CORRECTION,))))

    def test_f2_an_all_clear_replies_to_the_newest_post_that_warned_every_region(self):
        first = self.collect(marine((WIND, WEST)))
        newer = self.collect(marine((WIND, SOUTH), extra=(minute(36),)))
        cleared = self.collect(marine((0, WEST), (0, SOUTH), extra=(minute(37),)))
        self.assertReply(cleared, newer)
        self.assertNotEqual(first.id(), newer.id())

    def test_f2_a_clear_of_an_unwarned_region_or_another_classification_is_not_a_reply(self):
        self.collect(marine((WIND, WEST)))
        self.assertTopLevel(self.collect(marine((0, WEST), (0, SOUTH), extra=(minute(36),))))
        self.assertTopLevel(self.collect(marine((0, WEST), extra=(minute(37), (14, 3, 2)))))
        # A post that also warns is not a clear.
        self.assertTopLevel(self.collect(marine((0, WEST), (WIND, SOUTH), extra=(minute(38),))))

    def test_f2_a_marine_message_posted_on_its_own_uses_areas_only(self):
        root = self.collect(marine((WIND, WEST)))
        with patch.object(self.service.marine, 'accept', return_value='immediate'):
            with patch.object(self.service.marine, 'alone_pairs', return_value=((0, WEST),)):
                clear = self.post(marine((0, WEST), at=5))
            with patch.object(self.service.marine, 'alone_pairs', return_value=((FOG, SOUTH),)):
                addendum = self.post(marine((FOG, SOUTH), at=10))
        self.assertReply(clear, root)
        self.assertTopLevel(addendum)
        self.assertEqual(self.records()['marine-warning:3:5120'], addendum.id().to_hex())

    def test_f3_a_typhoon_update_replies_to_the_first_summary(self):
        self.start(images=self.images)
        frames = [
            azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC)) for ms, nmea in TYPHOON_FRAMES
        ]
        first = self.collect(*frames[:2])
        second = self.collect(*frames[2:4])
        self.assertTopLevel(first)
        self.assertReply(second, first)
        other = mutated(TYPHOON_FRAMES[4][1], ((35, 6, 59),))
        another = azarashi.decode(other, timestamp=datetime.fromtimestamp(TYPHOON_FRAMES[4][0] / 1000, UTC))
        self.assertTopLevel(self.collect(another))

    def test_f4_a_nankai_update_replies_to_the_first_body(self):
        first = self.collect(nankai_page(b'first', classification=3))
        key = next(iter(self.records()))
        self.assertTrue(key.startswith('nankai-group:'))
        second = self.collect(nankai_page(b'changed', classification=3))
        self.assertTopLevel(first)
        self.assertIn('【追加更新】', second.content())
        self.assertReply(second, first)
        self.assertTopLevel(self.collect(nankai_page(b'other', classification=3, serial=3)))

    def test_f5_a_weather_clear_replies_to_the_newest_issue_of_every_area(self):
        self.post(weather(areas=((TOKYO, 22), (OSAKA, 22))))
        self.clock.now += 1
        newer = self.post(weather(areas=((OSAKA, 22),)))
        self.assertReply(self.post(weather(CLEAR, areas=((TOKYO, 22), (OSAKA, 22)))), newer)

    def test_f5_another_area_subcategory_or_classification_is_not_a_reply(self):
        self.post(weather(areas=((TOKYO, 22),)))
        for report in (
            weather(CLEAR, areas=((OSAKA, 22),)),
            weather(CLEAR, areas=((TOKYO, 6),)),
            weather(CLEAR, areas=((TOKYO, 22),), classification=3),
        ):
            with self.subTest(report=str(report)):
                self.assertTopLevel(self.post(report))

    def test_f6_an_all_clear_replies_to_the_alert_or_update_of_the_same_areas(self):
        cases = (
            (lalert(1), lalert(3)),
            (jalert(1), jalert(3)),
            (lalert(2, ex1=13000), lalert(3, ex1=13000)),
            (
                jalert(1, mode=1, bits=municipalities(1101, 1102)),
                jalert(3, mode=1, bits=municipalities(1102, 1101)),
            ),
        )
        for index, (original, clear) in enumerate(cases):
            with self.subTest(index=index):
                self.start(self.directory / f'f6-{index}.sqlite3')
                root = self.post(original)
                self.assertTopLevel(root)
                self.assertReply(self.post(clear), root)

    def test_f6_another_area_provider_hazard_or_type_is_not_a_reply(self):
        self.post(lalert(1))
        self.post(jalert(1, bits=(1 << 29) | (1 << 30)))
        for report in (
            lalert(3, ex1=1102),
            lalert(3, a3=2),
            lalert(3, a4=2),
            jalert(3),
            jalert(3, mode=1, bits=municipalities(13101)),
        ):
            with self.subTest(report=str(report)):
                self.assertTopLevel(self.post(report))


class UnusableTargetTests(FollowUpCase):
    """C2: without a usable original the post is the same as before."""

    def original(self):
        return self.post(weather())

    def clear(self):
        return self.post(weather(CLEAR))

    def test_nothing_recorded(self):
        self.assertTopLevel(self.clear())

    def test_a_channel_only_training_post_is_not_recorded_and_does_not_reply(self):
        self.start(channel=Channel(CHANNEL_ID, RELAY))
        self.assertEqual(self.service.accept(weather(classification=7)), 'queued')
        self.assertEqual(self.records(), {})
        self.assertEqual(self.service.accept(weather(CLEAR, classification=7)), 'queued')
        self.assertEqual([event.kind().as_u16() for _, event in self.saved()], [42, 42])

    def test_without_a_channel_training_posts_thread_only_among_themselves(self):
        drill = self.post(weather(classification=7))
        self.assertTopLevel(self.post(weather(CLEAR)))
        self.assertReply(self.post(weather(CLEAR, classification=7)), drill)

    def test_a_rejected_original(self):
        root = self.original()
        self.outbox.mark_rejected(self.head_key(root), 'blocked: no', self.clock())
        self.assertEqual(self.records(), {})
        self.assertTopLevel(self.clear())

    def test_an_original_expired_by_maintenance(self):
        self.original()
        self.clock.now += 3601
        self.outbox.maintain(self.clock())
        self.assertEqual(self.records(), {})
        self.assertTopLevel(self.clear())

    def test_an_original_expired_by_a_failed_delivery(self):
        root = self.original()
        self.outbox.mark_failed(self.head_key(root), 'timeout', self.clock.now + 3600, 1)
        self.assertEqual(self.records(), {})

    def test_an_original_given_up_after_the_attempt_limit(self):
        self.start(max_age_seconds=0)
        root = self.original()
        for _ in range(MAX_ATTEMPTS):
            self.outbox.mark_failed(self.head_key(root), 'timeout', self.clock(), 0)
        self.assertEqual(self.records(), {})

    def test_a_pending_original_past_its_deadline_before_maintenance(self):
        self.original()
        self.assertIsNotNone(self.outbox.thread_root(('weather:2:12000:22',), self.clock.now + 3599))
        self.assertIsNone(self.outbox.thread_root(('weather:2:12000:22',), self.clock.now + 3600))

    def test_a_row_in_another_state_left_by_an_older_receiver(self):
        self.original()
        self.outbox.connection.execute("UPDATE events SET state = 'rejected'")
        self.outbox.connection.commit()
        self.assertTopLevel(self.clear())

    def test_a_corrupt_original(self):
        root = self.original()
        self.outbox.mark_corrupt(self.head_key(root), self.clock())
        self.assertEqual(self.records(), {})

    def test_an_original_replaced_by_its_channel_copy(self):
        self.post(weather(classification=7))
        self.start(channel=Channel(CHANNEL_ID, RELAY))
        with patch.object(main, 'is_training_post', return_value=True):
            self.assertEqual(self.service.adopt_channel(), (0, 1))
        self.assertEqual(self.records(), {})

    async def test_a_sent_original_is_a_target_for_seven_days_even_after_its_row_is_purged(self):
        root = self.original()
        self.assertTrue(await self.service.publish_one())
        self.clock.now += THREAD_MAX_AGE_SECONDS
        self.outbox.maintain(self.clock())
        self.assertEqual(self.saved(), [])  # The dedup window purged the row.
        self.assertReply(self.clear(), root)

    async def test_an_original_older_than_seven_days(self):
        self.original()
        self.assertTrue(await self.service.publish_one())
        self.clock.now += THREAD_MAX_AGE_SECONDS + 1
        self.assertTopLevel(self.clear())
        self.assertEqual(self.records(), {})

    def test_the_setting_off_records_nothing_and_replies_to_nothing(self):
        self.original()
        self.start(follow_up_replies=False)
        self.assertTopLevel(self.clear())
        self.outbox.connection.execute('DELETE FROM post_threads')
        self.outbox.connection.commit()
        self.post(weather(areas=((OSAKA, 22),)))
        self.collect(marine((WIND, WEST)))
        self.assertEqual(self.records(), {})


class UnreliableOriginalTests(FollowUpCase):
    """C2b: posts that must stay at the top level."""

    def test_dcx_alerts_without_a_usable_area_neither_record_nor_reply(self):
        unusable = (
            lalert(1, ex1=0),
            lalert(1, ex1=65000),
            jalert(1, bits=0),
            jalert(1, bits=(1 << 29) | 1),
            jalert(1, mode=1, bits=municipalities(1101, 13000)),
            jalert(1, mode=1, bits=municipalities()),
        )
        for report in unusable:
            with self.subTest(report=str(report)):
                self.post(report)
        self.assertEqual(self.records(), {})
        self.assertTopLevel(self.post(lalert(3, ex1=0)))

    def test_two_areas_free_alerts_do_not_give_a_clear_a_target(self):
        self.post(lalert(1, ex1=0))
        self.post(lalert(1, ex1=0, a4=2))
        self.assertTopLevel(self.post(lalert(3, ex1=0)))

    def test_an_unknown_or_mismatched_camf_version(self):
        mismatched = lalert(1, ex1=1102)
        mismatched.camf.vn = 1  # The DCX version stays 0.
        self.post(lalert(1, version=5))
        self.post(mismatched)
        self.assertEqual(self.records(), {})
        self.post(lalert(1))
        clear = lalert(3)
        clear.camf.vn = 1
        self.assertTopLevel(self.post(clear))

    def test_the_full_text_after_a_missing_page_notice_is_top_level_and_becomes_the_original(self):
        notice = self.collect(nankai_page(b'a', number=1, total=2, classification=3))
        self.assertIn('【本文未受信】', notice.content())
        self.assertEqual(self.records(), {})
        full = self.collect(nankai_page(b'b', number=2, total=2, classification=3))
        self.assertTopLevel(full)
        self.assertEqual(list(self.records().values()), [full.id().to_hex()])

    def test_an_addendum_with_a_storm_or_typhoon_warning_is_top_level(self):
        first = self.collect(marine((WIND, WEST)))
        for index, code in enumerate((STORM, TYPHOON_WARNING), 1):
            with self.subTest(code=code):
                self.assertTopLevel(self.collect(marine((code, WEST), index=index)))
        # The issuance's first post stays the root of later addenda.
        self.assertReply(self.collect(marine((FOG, EAST), index=3)), first)

    def test_a_clear_with_records_for_only_some_areas(self):
        self.post(weather(areas=((TOKYO, 22),)))
        self.assertTopLevel(self.post(weather(CLEAR, areas=((TOKYO, 22), (OSAKA, 22)))))


class RecordTests(FollowUpCase):
    """C2c: a record exists only for a saved kind 1 post, and key failures never stop a post."""

    def test_a_duplicate_or_full_outbox_records_nothing(self):
        self.post(weather())
        records = self.records()
        self.assertEqual(self.service.accept(weather()), 'duplicate')
        self.assertEqual(self.records(), records)
        self.start(self.directory / 'full.sqlite3', max_pending=1)
        self.post(weather())
        with patch.object(self.service, '_count'):
            self.assertEqual(self.service.accept(weather(areas=((OSAKA, 22),))), 'full')
        self.assertEqual(list(self.records()), ['weather:2:12000:22'])

    def test_a_stale_or_full_summary_records_nothing(self):
        for result, options in (('stale', {}), ('full', {'max_pending': 1})):
            with self.subTest(result=result):
                self.start(self.directory / f'{result}.sqlite3', **options)
                self.assertEqual(self.service.accept(marine((WIND, WEST))), 'buffered')
                batch = self.service.marine.due(self.clock.now + 400)
                events = [(batch.key, signed_note('x'), 'ab' * 32)]
                if result == 'stale':
                    self.assertEqual(self.service.accept(marine((WIND, SOUTH), index=1)), 'buffered')
                else:
                    # Something else took the only place.
                    with self.outbox.connection:
                        self.outbox.insert_in_transaction('other', signed_note('y'), 'cd' * 32, self.clock())
                thread = PostThread(('marine-group:x', 'marine-warning:3:5110'))
                completed = self.service.marine.complete(batch, events, self.clock(), thread)
                self.assertEqual(completed, result)
                self.assertEqual(self.records(), {})

    def test_an_error_while_saving_records_nothing(self):
        with (
            patch.object(self.outbox, '_record_thread', side_effect=sqlite3.OperationalError('disk')),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.service.accept(weather())
        self.assertEqual((self.records(), self.saved()), ({}, []))

    def test_a_failure_making_or_looking_up_keys_posts_at_the_top_level(self):
        self.post(weather())
        for target, name in ((main, 'report_thread_keys'), (self.outbox, 'thread_root')):
            with (
                self.subTest(name=name),
                patch.object(target, name, side_effect=ValueError('keys')),
            ):
                area = ((TOKYO, 22), (OSAKA, 6 if name == 'thread_root' else 22))
                self.assertTopLevel(self.post(weather(CLEAR, areas=area)))
        self.assertEqual(self.service.state['thread_failures'], 2)

    def test_a_failed_first_key_lookup_still_saves_the_summary_at_the_top_level(self):
        with patch.object(self.outbox, 'thread_root', side_effect=ValueError('record')):
            event = self.collect(marine((WIND, WEST)))
        self.assertTopLevel(event)
        self.assertEqual(self.records(), {})
        self.assertEqual(self.service.state['thread_failures'], 1)

    def test_a_database_failure_during_lookup_is_not_swallowed(self):
        with (
            patch.object(self.outbox, 'thread_root', side_effect=sqlite3.OperationalError('disk')),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.service.accept(weather(CLEAR))

    def test_a_failed_collection_posts_its_reports_without_records(self):
        with patch.object(main, 'marine_summary', side_effect=ValueError('summary')):
            event = self.collect(marine((WIND, WEST)))
        self.assertTopLevel(event)
        self.assertEqual(self.records(), {})


class RootTests(FollowUpCase):
    """C2d: every record points at the root, and every version of a follow-up carries the reply."""

    def test_an_area_added_by_an_addendum_is_cleared_in_the_same_thread(self):
        root = self.collect(marine((WIND, WEST)))
        self.assertReply(self.collect(marine((WIND, SOUTH), index=1)), root)
        self.assertEqual(self.records()['marine-warning:3:5120'], root.id().to_hex())
        row = self.outbox.connection.execute(
            "SELECT outbox_key, created_at FROM post_threads WHERE thread_key = 'marine-warning:3:5120'"
        ).fetchone()
        self.assertEqual(row['outbox_key'], self.head_key(root))
        self.assertLess(row['created_at'], self.clock.now)  # The root's time, not the reply's.
        self.assertReply(self.collect(marine((0, SOUTH), extra=(minute(36),))), root)

    def test_newest_means_the_newest_warning_post_not_the_newest_thread(self):
        first = self.collect(marine((WIND, WEST)))
        later = self.collect(marine((WIND, SOUTH), extra=(minute(36),)))
        self.assertReply(self.collect(marine((WIND, EAST), index=1)), first)
        cleared = self.collect(marine((0, EAST), (0, SOUTH), extra=(minute(37),)))
        self.assertNotEqual(first.id(), later.id())
        self.assertReply(cleared, first)

    def test_a_first_post_that_replies_records_its_issuance_under_the_root(self):
        root = self.collect(marine((WIND, WEST)))
        clear = self.collect(marine((0, WEST), extra=(minute(36),)))
        self.assertReply(clear, root)
        self.assertReply(self.collect(marine((0, EAST), index=1, extra=(minute(36),))), root)

    def test_an_all_clear_addendum_falls_back_from_its_issuance_to_its_areas(self):
        root = self.collect(marine((WIND, WEST), extra=(minute(34),)))
        with self.outbox.connection:
            self.outbox.connection.execute("DELETE FROM post_threads WHERE thread_key LIKE 'marine-group:%'")
        first = self.collect(marine((WIND, SOUTH)))
        with self.outbox.connection:
            self.outbox.connection.execute("DELETE FROM post_threads WHERE thread_key LIKE 'marine-group:%'")
        self.assertTopLevel(first)
        self.assertReply(self.collect(marine((0, WEST), index=1)), root)

    def test_a_root_that_is_rejected_expired_or_too_old_leaves_the_follow_up_at_the_top_level(self):
        for how in ('rejected', 'expired', 'old'):
            with self.subTest(how=how):
                self.start(self.directory / f'{how}.sqlite3', max_age_seconds=0 if how == 'old' else 3600)
                self.clock.now = 1000
                root = self.collect(marine((WIND, WEST)))
                self.assertReply(self.collect(marine((WIND, SOUTH), index=1)), root)
                if how == 'rejected':
                    self.outbox.mark_rejected(self.head_key(root), 'blocked: no', self.clock())
                elif how == 'expired':
                    self.clock.now += 3600
                    self.outbox.maintain(self.clock())
                else:
                    self.clock.now += THREAD_MAX_AGE_SECONDS
                self.assertTopLevel(self.collect(marine((0, SOUTH), extra=(minute(36),))))

    def test_a_follow_up_published_as_text_after_an_image_failure_is_still_a_reply(self):
        root = self.collect(marine((WIND, WEST)))
        self.start(images=self.images)
        build = self.service._build_event

        def failing(*args, **kwargs):
            build(*args, **kwargs)
            raise ValueError('image')

        with patch.object(self.service, '_build_event', side_effect=failing):
            self.assertReply(self.collect(marine((WIND, SOUTH), index=1)), root)
        self.assertEqual(self.service.state['text_fallbacks'], 1)

    def test_a_report_whose_formatting_fails_is_still_a_reply(self):
        root = self.post(weather())
        with patch.object(main, 'report_message', side_effect=ValueError('format')):
            self.assertReply(self.post(weather(CLEAR)), root)


class UnchangedTests(FollowUpCase):
    """C3, C4, C7."""

    def test_a_reply_differs_from_the_same_post_only_by_the_reply_tags(self):
        self.start(images=self.images)
        self.post(weather())
        reply = self.post(weather(CLEAR))
        self.start(self.directory / 'plain.sqlite3', images=self.images, follow_up_replies=False)
        self.post(weather())
        plain = self.post(weather(CLEAR))
        self.assertIsNotNone(reply_root(reply))
        self.assertEqual(reply.content(), plain.content())
        self.assertEqual(without_reply_tags(reply), vectors(plain))

    def test_channel_copies_carry_only_the_channel_root(self):
        channel = Channel(CHANNEL_ID, RELAY)
        self.start(channel=channel)
        self.service.accept(weather())
        self.service.accept(weather(CLEAR))
        (_, post), (_, copy), (_, reply), (_, reply_copy) = self.saved()
        self.assertReply(reply, post)
        for kind1, kind42 in ((post, copy), (reply, reply_copy)):
            self.assertEqual(vectors(kind42), [['e', CHANNEL_ID, RELAY, 'root'], *without_reply_tags(kind1)])

    def test_copies_made_for_events_saved_before_the_channel_drop_the_reply_tags(self):
        self.post(weather())
        reply = self.post(weather(CLEAR))
        self.start(channel=Channel(CHANNEL_ID, RELAY))
        self.assertEqual(self.service.adopt_channel(), (2, 0))
        copy = dict(self.saved())[channel_key(self.head_key(reply))]
        self.assertEqual(vectors(copy), [['e', CHANNEL_ID, RELAY, 'root'], *without_reply_tags(reply)])

    def test_cancellations_and_dcx_updates_do_not_reply(self):
        self.post(weather())
        self.post(lalert(1))
        self.collect(marine((WIND, WEST)))
        self.assertTopLevel(self.post(weather(CLEAR, information=2)))
        self.assertTopLevel(self.post(lalert(2)))
        self.assertTopLevel(self.post(marine((0, WEST), extra=((41, 2, 2), minute(36)))))

    def test_a_cancelled_weather_message_is_not_recorded(self):
        self.post(weather(information=2))
        self.assertEqual(self.records(), {})


class RestartAndBackupTests(FollowUpCase):
    """C5 and C6."""

    def test_replies_survive_a_restart_for_single_and_collected_posts(self):
        alone = self.post(weather())
        collected = self.collect(marine((WIND, WEST)))
        self.start()
        self.assertReply(self.post(weather(CLEAR)), alone)
        self.assertReply(self.collect(marine((WIND, SOUTH), index=1)), collected)

    def test_backups_with_and_without_the_table_verify_and_restore(self):
        root = self.post(weather())
        first = self.directory / 'with.sqlite3'
        create_backup(self.path, first)
        verify_backup(first)
        self.start(first)  # Restored: the reply still finds its root.
        self.assertReply(self.post(weather(CLEAR)), root)
        self.outbox.connection.execute('DROP TABLE post_threads')
        self.outbox.connection.commit()
        self.outbox.close()
        second = self.directory / 'without.sqlite3'
        create_backup(first, second)
        verify_backup(second)
        self.start(second)
        self.assertEqual(self.records(), {})

    def test_a_backup_whose_post_threads_is_not_a_table_is_refused(self):
        with self.outbox.connection:
            self.outbox.connection.execute('DROP TABLE post_threads')
            self.outbox.connection.execute(
                "CREATE VIEW post_threads AS SELECT '' AS identity, '' AS thread_key, '' AS event_id, "
                "'' AS outbox_key, 0 AS created_at, 0 AS recorded_at WHERE 0"
            )
        with self.assertRaisesRegex(ValueError, 'テーブル構造'):
            create_backup(self.path, self.directory / 'view.sqlite3')

    def test_a_backup_with_a_damaged_record_is_refused(self):
        self.post(weather())
        damaged = (('event_id', 'x'), ('outbox_key', ''), ('thread_key', ''), ('created_at', 'soon'))
        for column, value in (*damaged, ('recorded_at', 'soon')):
            with self.subTest(column=column):
                with self.outbox.connection:
                    self.outbox.connection.execute('DELETE FROM post_threads')
                    self.outbox._record_thread(PostThread(('k',)), ThreadRoot('ab' * 32, 'key', 1.0), 1.0)
                    self.outbox.connection.execute(f'UPDATE post_threads SET {column} = ?', (value,))
                with self.assertRaises(ValueError):
                    create_backup(self.path, self.directory / f'{column}.sqlite3')


class SettingTests(unittest.TestCase):
    ENVIRONMENT = {
        'SHIRASU_NOSTR_SECRET_KEY': Keys.generate().secret_key().to_hex(),
        'SHIRASU_RELAY_URLS': RELAY,
        'SHIRASU_GPSD_HOST': '127.0.0.1',
        'SHIRASU_GPSD_PORT': '2947',
    }

    def load(self, **values):
        with tempfile.TemporaryDirectory() as secrets:
            return main.Settings.load(None, environ=self.ENVIRONMENT | values, secrets_dir=Path(secrets))

    def test_follow_up_replies_are_on_by_default_and_named_in_the_fingerprint(self):
        for values, expected in (({}, True), ({'SHIRASU_FOLLOW_UP_REPLIES': ''}, True)):
            self.assertEqual(self.load(**values).follow_up_replies, expected)
        off = self.load(SHIRASU_FOLLOW_UP_REPLIES='0')
        self.assertFalse(off.follow_up_replies)
        self.assertIn('follow_up_replies=disabled', main.settings_fingerprint(off))
        self.assertIn('follow_up_replies=enabled', main.settings_fingerprint(self.load()))
        with self.assertRaisesRegex(ValueError, 'SHIRASU_FOLLOW_UP_REPLIES'):
            self.load(SHIRASU_FOLLOW_UP_REPLIES='maybe')

    def test_reply_hint_is_the_channel_relay_when_a_channel_is_configured(self):
        self.assertEqual(self.load(SHIRASU_CHANNEL_ID=CHANNEL_ID).reply_relay, RELAY)
        self.assertEqual(self.load(SHIRASU_CHANNEL_ID=CHANNEL_ID, SHIRASU_CHANNEL_RELAY=HINT).reply_relay, HINT)

    def test_reply_hint_without_a_channel_is_the_relay_named_for_publication(self):
        self.assertEqual(self.load(SHIRASU_CHANNEL_RELAY=HINT).reply_relay, HINT)

    def test_reply_hint_without_either_is_empty_whatever_the_relays(self):
        for values in ({}, {'SHIRASU_CHANNEL_RELAY': ' '}, {'SHIRASU_RELAY_URLS': 'ws://relay-internal:7777'}):
            with self.subTest(values=values):
                self.assertEqual(self.load(**values).reply_relay, '')


if __name__ == '__main__':
    unittest.main()
