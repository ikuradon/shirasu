"""Repeated marine and weather issuances go to the channel only (docs/design/post-volume.md 2章, D1-D6)."""

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import azarashi
from azarashi.reports import dcr
from nostr_sdk import Keys

from shirasu import service as main
from shirasu.backup import create_backup, verify_backup
from shirasu.channel import Channel
from shirasu.outbox import MAX_ATTEMPTS, VOLUME_MAX_AGE_SECONDS, Outbox, channel_key
from shirasu.reports.tags import WEATHER_REPEAT_SECONDS
from tests.receiver.test_channel import CHANNEL_ID, RELAY
from tests.receiver.test_follow_ups import (
    CLEAR,
    ISSUE,
    OSAKA,
    TOKYO,
    decoded,
    reply_root,
    vectors,
)
from tests.receiver.test_main import WEATHER_NMEA, Clock
from tests.receiver.test_marine import CORRECTION, TRAINING, frame, minute, slots
from tests.receiver.test_nankai_publication import isolate_assembly


FIXTURES = Path(__file__).resolve().parent.parent / 'fixtures' / 'post_volume_2026_12.json'
WIND, FOG, STORM, TYPHOON_WARNING = 20, 11, 22, 23
WEST, SOUTH, EAST = 5110, 5120, 5130
CANCEL = (41, 2, 2)
FLAG = ['l', 'channel-only', 'shirasu.flag']
# The frames' issue time is 7 December 02:35 UTC (11:35 JST); these move it within that day or past midnight JST.
HOUR, DAY = 30, 25


def marine(*pairs, issue=0, index=0, extra=()):
    """One marine message of the issuance ``issue`` minutes after the frames' time."""
    return frame(index, (*slots(*pairs), minute(35 + issue), *extra), at=issue * 60 + index)


def weather(issue=0, state=ISSUE, areas=((TOKYO, 22),), classification=2, information=0):
    """A weather message of the issuance ``issue`` minutes after the captured one."""
    changes = [(14, 3, classification), (35, 6, issue), (41, 2, information), (53, 3, state)]
    for index in range(6):
        region, sub = areas[index] if index < len(areas) else (0, 0)
        changes += [(56 + 24 * index, 5, sub), (61 + 24 * index, 19, region)]
    return decoded(WEATHER_NMEA, changes)


class VolumeCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / 'state.sqlite3'
        self.nostr = main.Nostr(Keys.generate().secret_key().to_hex(), RELAY)
        self.nostr.send = AsyncMock()
        self.clock = Clock()
        self.enterContext(patch.object(main, 'logger'))
        isolate_assembly(self)
        self.outbox = None
        self.start()

    def start(self, channel=True, path=None, **options):
        """A receiver (again) on the state database: what a restart does."""
        if self.outbox is not None:
            self.outbox.close()
        outbox_options = {name: options.pop(name) for name in ('max_pending',) if name in options}
        self.outbox = Outbox(path or self.path, self.nostr.identity, **outbox_options)
        self.addCleanup(self.outbox.close)
        self.service = main.Service(
            self.nostr,
            self.outbox,
            asyncio.Event(),
            clock=self.clock,
            channel=Channel(CHANNEL_ID, RELAY) if channel else None,
            **options,
        )

    def saved(self):
        rows = self.outbox.connection.execute('SELECT key, event_json FROM events ORDER BY rowid')
        return [(row['key'], main.Event.from_json(row['event_json'])) for row in rows]

    def rows(self, table):
        return [dict(row) for row in self.outbox.connection.execute(f'SELECT * FROM {table} ORDER BY 1, 2, 3, 4')]

    def queued(self, act):
        """The (key, event) pairs ``act`` adds to the outbox."""
        before = len(self.saved())
        act()
        return self.saved()[before:]

    def destination(self, added):
        """'kind1' or 'channel' for the events one post added."""
        kinds = [event.kind().as_u16() for _, event in added]
        self.assertIn(kinds, ([1, 42], [1], [42]))
        return 'kind1' if 1 in kinds else 'channel'

    def post(self, report):
        """Accept a report posted on its own; return its destination."""
        return self.destination(self.queued(lambda: self.assertEqual(self.service.accept(report), 'queued')))

    def summarize(self, *reports):
        """Buffer marine messages and sign their summary; return the events it added."""
        for report in reports:
            self.assertEqual(self.service.accept(report), 'buffered')
        self.clock.now += 400
        added = self.queued(self.service._summarize_marine)
        self.assertTrue(added)
        return added

    def round(self, *reports):
        return self.destination(self.summarize(*reports))

    def arrive(self):
        """Every queued event reaches the relay: a pending one would count as failed past its deadline."""
        for key, _ in self.saved():
            self.outbox.mark_sent(key, self.clock())

    def deliver(self):
        """Send everything queued, as the publisher would."""

        async def drain():
            while await self.service.publish_one():
                pass

        return drain()


class MarineRuleTests(VolumeCase):
    """D1: each row of the table of 2.2."""

    def test_the_first_round_without_a_record_goes_to_kind1(self):
        self.assertEqual(self.round(marine((WIND, WEST))), 'kind1')

    def test_a_newer_issuance_with_nothing_new_goes_to_the_channel_only(self):
        self.round(marine((WIND, WEST), (FOG, SOUTH)))
        self.assertEqual(self.round(marine((WIND, EAST), issue=1)), 'channel')
        # Compared with the newest issuance, not the one before it: fog is new again.
        self.assertEqual(self.round(marine((WIND, WEST), (FOG, SOUTH), issue=2)), 'kind1')

    def test_a_new_warning_kind_goes_to_kind1(self):
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.round(marine((WIND, WEST), (FOG, SOUTH), issue=1)), 'kind1')

    def test_a_storm_spreading_while_one_stands_goes_to_the_channel_only(self):
        self.round(marine((STORM, WEST)))
        ((_, copy),) = self.summarize(marine((STORM, WEST), (STORM, SOUTH), issue=1))
        self.assertEqual(copy.kind().as_u16(), 42)
        self.assertIn(FLAG, vectors(copy))

    def test_a_storm_that_newly_appears_goes_to_kind1(self):
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.round(marine((WIND, WEST), (STORM, WEST), issue=1)), 'kind1')

    def test_a_storm_that_returns_after_ending_goes_to_kind1(self):
        self.round(marine((WIND, WEST), (STORM, SOUTH)))
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'channel')
        self.assertEqual(self.round(marine((WIND, WEST), (STORM, SOUTH), issue=2)), 'kind1')

    def test_a_typhoon_warning_added_to_a_region_goes_to_kind1(self):
        self.round(marine((TYPHOON_WARNING, WEST)))
        self.assertEqual(self.round(marine((TYPHOON_WARNING, WEST), issue=1)), 'channel')
        self.assertEqual(self.round(marine((TYPHOON_WARNING, WEST), (TYPHOON_WARNING, SOUTH), issue=2)), 'kind1')

    def test_an_all_clear_is_neither_a_new_kind_nor_a_new_storm_area(self):
        self.round(marine((WIND, WEST), (STORM, SOUTH)))
        self.assertEqual(self.round(marine((0, WEST), (0, SOUTH), issue=1)), 'channel')

    def test_the_first_issuance_of_a_jst_day_goes_to_kind1(self):
        self.round(marine((WIND, WEST), extra=((HOUR, 5, 14),)))
        # 14:36 UTC is still the same day in Japan; 15:36 UTC is the next.
        self.assertEqual(self.round(marine((WIND, WEST), issue=1, extra=((HOUR, 5, 14),))), 'channel')
        self.assertEqual(self.round(marine((WIND, WEST), issue=2, extra=((HOUR, 5, 15),))), 'kind1')

    def test_a_correction_goes_to_kind1(self):
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.round(marine((WIND, WEST), issue=1, extra=(CORRECTION,))), 'kind1')

    def test_a_record_older_than_seven_days_is_not_compared_with(self):
        self.round(marine((WIND, WEST)))
        self.arrive()
        self.clock.now += VOLUME_MAX_AGE_SECONDS + 1
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')

    def test_an_addendum_of_a_kind1_issuance_goes_to_kind1_as_a_reply(self):
        first = self.summarize(marine((WIND, WEST)))
        second = self.summarize(marine((WIND, SOUTH), index=1))
        self.assertEqual(self.destination(second), 'kind1')
        self.assertEqual(reply_root(second[0][1]), first[0][1].id().to_hex())

    def test_an_addendum_of_a_channel_only_issuance_follows_the_rule_again(self):
        self.round(marine((WIND, WEST), (FOG, EAST)))
        self.assertEqual(self.round(marine((WIND, SOUTH), issue=1)), 'channel')
        # Compared with the issuance before this one, not with its first round.
        self.assertEqual(self.round(marine((FOG, SOUTH), issue=1, index=1)), 'channel')
        added = self.summarize(marine((STORM, SOUTH), issue=1, index=2))
        self.assertEqual(self.destination(added), 'kind1')
        self.assertIsNone(reply_root(added[0][1]))  # The issuance has no kind 1 post to reply to.
        self.assertEqual(self.rows('marine_volume')[0]['kind1'], 0)

    def test_a_storm_spreading_in_an_addendum_of_a_channel_only_issuance_stays_there(self):
        self.round(marine((STORM, WEST)))
        self.assertEqual(self.round(marine((STORM, WEST), issue=1)), 'channel')
        self.assertEqual(self.round(marine((STORM, SOUTH), issue=1, index=1)), 'channel')

    def test_an_older_issuance_goes_to_the_channel_unless_it_corrects_and_changes_no_record(self):
        self.round(marine((WIND, WEST), issue=5))
        record = self.rows('marine_volume')
        self.assertEqual(self.round(marine((STORM, SOUTH), issue=1)), 'channel')
        self.assertEqual(self.round(marine((STORM, EAST), issue=2, extra=(CORRECTION,))), 'kind1')
        self.assertEqual(self.rows('marine_volume'), record)

    def test_streams_are_compared_separately_and_training_takes_no_part(self):
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.round(marine((WIND, WEST), issue=1, extra=((14, 3, 2),))), 'kind1')
        added = self.summarize(marine((WIND, WEST), issue=2, extra=(TRAINING,)))
        self.assertEqual(self.destination(added), 'channel')
        self.assertNotIn(FLAG, vectors(added[0][1]))
        self.assertEqual([row['stream_key'] for row in self.rows('marine_volume')], ['2', '3'])

    def test_a_cancellation_forgets_its_stream(self):
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.post(marine((WIND, WEST), issue=1, extra=(CANCEL,))), 'kind1')
        self.assertEqual(self.rows('marine_volume'), [])
        self.assertEqual(self.round(marine((WIND, WEST), issue=2)), 'kind1')

    def test_messages_posted_on_their_own_or_after_a_failed_summary_change_no_record(self):
        self.round(marine((WIND, WEST)))
        record = self.rows('marine_volume')
        with patch.object(self.service.marine, 'accept', return_value='immediate'):
            self.assertEqual(self.post(marine((STORM, SOUTH), issue=1)), 'kind1')
        with patch.object(self.service.marine, 'accept', return_value='text'):
            self.assertEqual(self.post(marine((STORM, EAST), issue=2)), 'kind1')
        with patch.object(main, 'marine_summary', side_effect=ValueError('broken')):
            added = self.summarize(marine((STORM, EAST), issue=3))
        self.assertEqual(self.destination(added), 'kind1')
        self.assertEqual(self.rows('marine_volume'), record)


class WeatherRuleTests(VolumeCase):
    """D2: a repeat is every area issued within six hours."""

    def test_a_repeat_within_six_hours_goes_to_the_channel_only(self):
        self.assertEqual(self.post(weather()), 'kind1')
        self.arrive()
        self.clock.now += WEATHER_REPEAT_SECONDS
        self.assertEqual(self.post(weather(1)), 'channel')
        self.arrive()
        # The window runs from the last post, whatever its destination.
        self.clock.now += WEATHER_REPEAT_SECONDS
        self.assertEqual(self.post(weather(2)), 'channel')
        self.arrive()
        self.clock.now += WEATHER_REPEAT_SECONDS + 1
        self.assertEqual(self.post(weather(3)), 'kind1')

    def test_a_new_area_or_sub_category_goes_to_kind1(self):
        self.post(weather(areas=((TOKYO, 22),)))
        self.assertEqual(self.post(weather(1, areas=((TOKYO, 22), (OSAKA, 22)))), 'kind1')
        self.assertEqual(self.post(weather(2, areas=((TOKYO, 21),))), 'kind1')
        self.assertEqual(self.post(weather(3, areas=((OSAKA, 22), (TOKYO, 21)))), 'channel')

    def test_after_a_clear_a_cancellation_or_a_correction_it_goes_to_kind1(self):
        self.post(weather())
        self.assertEqual(self.post(weather(1, state=CLEAR)), 'kind1')
        self.assertEqual(self.post(weather(2)), 'kind1')
        self.assertEqual(self.post(weather(3, information=2)), 'kind1')
        self.assertEqual(self.rows('weather_volume'), [])
        self.assertEqual(self.post(weather(4)), 'kind1')
        self.assertEqual(self.post(weather(5, information=1)), 'kind1')
        # A correction is recorded: the next issue repeats it.
        self.assertEqual(self.post(weather(6)), 'channel')

    def test_classifications_are_compared_separately_and_training_takes_no_part(self):
        self.post(weather())
        self.assertEqual(self.post(weather(1, classification=1)), 'kind1')
        added = self.queued(lambda: self.service.accept(weather(2, classification=7)))
        self.assertEqual(self.destination(added), 'channel')
        self.assertNotIn(FLAG, vectors(added[0][1]))
        self.assertEqual({row['classification'] for row in self.rows('weather_volume')}, {1, 2})


class FailedDeliveryTests(VolumeCase):
    """D2b: what was on a kind 1 post that never arrived counts as not posted."""

    def fail(self, how, key):
        if how == 'rejected':
            self.outbox.mark_rejected(key, 'blocked: no', self.clock())
        elif how == 'expired':
            self.clock.now += self.outbox.max_age_seconds
            self.outbox.maintain(self.clock())
        elif how == 'attempts':
            for _ in range(MAX_ATTEMPTS):
                self.outbox.mark_failed(key, 'down', self.clock(), 0)
        elif how == 'not yet maintained':
            self.clock.now += self.outbox.max_age_seconds
        else:
            self.outbox.mark_corrupt(key, self.clock())

    def test_the_same_again_goes_to_kind1(self):
        for index, how in enumerate(('rejected', 'expired', 'attempts', 'not yet maintained', 'corrupt')):
            with self.subTest(how=how):
                self.start(path=self.directory / f'{index}.sqlite3')
                self.clock.now = Clock().now
                ((key, _), *_) = self.queued(lambda: self.service.accept(weather()))
                ((marine_key, _), *_) = self.summarize(marine((WIND, WEST)))
                for failed in (key, marine_key):
                    self.fail(how, failed)
                if how != 'not yet maintained':
                    self.assertEqual(self.rows('weather_volume') + self.rows('marine_volume'), [])
                self.assertEqual(self.post(weather(1)), 'kind1')
                self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')

    def test_a_record_keeps_naming_the_kind1_post_after_a_channel_only_repeat(self):
        ((key, _), *_) = self.queued(lambda: self.service.accept(weather()))
        self.assertEqual(self.post(weather(1)), 'channel')
        self.assertEqual([row['kind1_key'] for row in self.rows('weather_volume')], [key])
        self.outbox.mark_rejected(key, 'blocked: no', self.clock())
        self.assertEqual(self.post(weather(2)), 'kind1')

    def test_a_sent_post_stays_on_record_after_its_row_is_purged(self):
        ((key, _), *_) = self.queued(lambda: self.service.accept(weather()))
        self.outbox.mark_sent(key, self.clock())
        self.outbox.mark_sent(channel_key(key), self.clock())
        self.clock.now += self.outbox.dedup_seconds + 1
        self.outbox.maintain(self.clock())
        self.assertEqual(self.saved(), [])
        self.clock.now = Clock().now + WEATHER_REPEAT_SECONDS
        self.assertEqual(self.post(weather(1)), 'channel')


class ChannelOnlyEventTests(VolumeCase):
    """D2c, D3: the channel copy alone, flagged, otherwise what the kind 1 copy would be."""

    def test_the_copy_differs_from_the_usual_one_only_by_the_flag(self):
        self.post(weather())
        ((key, repeat),) = self.queued(lambda: self.service.accept(weather(1)))
        self.assertTrue(key.endswith(':channel'))
        self.assertTrue(repeat.verify())
        self.start(path=self.directory / 'usual.sqlite3', channel_only_repeats=False)
        _, (_, usual) = self.queued(lambda: self.service.accept(weather(1)))
        self.assertEqual(repeat.content(), usual.content())
        flags = [['L', 'shirasu.flag'], FLAG]
        self.assertEqual(
            [tag for tag in vectors(repeat) if tag not in flags], [tag for tag in vectors(usual) if tag not in flags]
        )
        self.assertIn(FLAG, vectors(repeat))
        self.assertEqual(vectors(repeat).count(['L', 'shirasu.flag']), 1)
        self.assertNotIn(['t', '訓練'], vectors(repeat))
        self.assertEqual(self.service.state.get('channel_only_reports', 0), 0)

    def test_the_flag_is_there_without_machine_tags_and_the_post_is_counted(self):
        self.post(weather())
        with patch.object(main, 'report_tags', side_effect=ValueError('broken')):
            ((_, event),) = self.queued(lambda: self.service.accept(weather(1)))
        self.assertIn(FLAG, vectors(event))
        self.assertIn(['L', 'shirasu.flag'], vectors(event))
        self.round(marine((WIND, WEST)))
        ((_, copy),) = self.summarize(marine((WIND, WEST), issue=1))
        self.assertIn(FLAG, vectors(copy))
        self.assertEqual(self.service.state['channel_only_reports'], 2)

    def test_a_channel_only_post_records_no_thread_and_does_not_reply(self):
        self.round(marine((WIND, WEST)))
        threads = self.rows('post_threads')
        with patch.object(self.service, '_thread', wraps=self.service._thread) as lookup:
            # An all clear of a warned region would reply to it on kind 1.
            self.assertEqual(self.destination(self.summarize(marine((0, WEST), issue=1))), 'channel')
        lookup.assert_not_called()
        self.assertEqual(self.rows('post_threads'), threads)


class SwitchTests(VolumeCase):
    """D4: without a channel or with the switch off, everything is on kind 1."""

    async def test_without_a_channel_everything_is_on_kind1_and_still_recorded(self):
        self.start(channel=False)
        self.assertEqual(self.post(weather()), 'kind1')
        self.assertEqual(self.post(weather(1)), 'kind1')
        self.assertEqual(self.round(marine((WIND, WEST))), 'kind1')
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')
        self.assertEqual(self.rows('marine_volume')[0]['kind1'], 1)
        await self.deliver()
        # The records carry over once a channel is set.
        self.start()
        self.assertEqual(self.post(weather(2)), 'channel')
        self.assertEqual(self.round(marine((WIND, WEST), issue=2)), 'channel')

    def test_the_switch_off_posts_to_kind1_and_records_nothing(self):
        self.start(channel_only_repeats=False)
        self.assertEqual(self.post(weather()), 'kind1')
        self.assertEqual(self.post(weather(1)), 'kind1')
        self.round(marine((WIND, WEST)))
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')
        self.assertEqual(self.rows('weather_volume') + self.rows('marine_volume'), [])

    def test_starting_with_the_switch_off_forgets_the_records(self):
        self.post(weather())
        self.round(marine((WIND, WEST)))
        self.arrive()
        self.start(channel_only_repeats=False)
        self.assertEqual(self.rows('weather_volume') + self.rows('marine_volume'), [])
        self.start()
        self.assertEqual(self.post(weather(1)), 'kind1')
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')


class RestartAndBackupTests(VolumeCase):
    """D5."""

    async def test_the_same_decisions_after_a_restart(self):
        self.post(weather())
        self.round(marine((WIND, WEST)))
        await self.deliver()
        self.start()
        self.assertEqual(self.post(weather(1)), 'channel')
        self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'channel')

    def test_backups_with_and_without_the_tables_verify_and_restore(self):
        self.post(weather())
        self.round(marine((WIND, WEST)))
        self.round(marine((WIND, WEST), issue=1))
        with_tables = self.directory / 'with.sqlite3'
        create_backup(self.path, with_tables)
        verify_backup(with_tables)
        self.start(path=with_tables)
        self.assertEqual(self.post(weather(1)), 'channel')
        self.outbox.connection.execute('DROP TABLE marine_volume')
        self.outbox.connection.execute('DROP TABLE weather_volume')
        self.outbox.connection.commit()
        without = self.directory / 'without.sqlite3'
        create_backup(with_tables, without)
        verify_backup(without)
        self.start(path=without)
        self.assertEqual(self.post(weather(2)), 'kind1')

    def test_a_backup_with_a_damaged_record_is_refused(self):
        self.post(weather())
        self.round(marine((WIND, WEST)))
        for index, statement in enumerate(
            (
                "UPDATE marine_volume SET pairs = '[[1]]'",
                'UPDATE marine_volume SET kind1 = 2',
                "UPDATE marine_volume SET kind1_key = ''",
                "UPDATE weather_volume SET region = 'x'",
                "UPDATE weather_volume SET seen_at = 'x'",
                'DROP TABLE weather_volume; CREATE VIEW weather_volume AS SELECT 1',
            )
        ):
            with self.subTest(statement=statement):
                damaged = self.directory / f'damaged-{index}.sqlite3'
                create_backup(self.path, damaged)
                connection = sqlite3.connect(damaged)
                connection.executescript(statement)
                connection.commit()
                connection.close()
                with self.assertRaises(ValueError):
                    verify_backup(damaged)


class FailureTests(VolumeCase):
    """D6."""

    def test_a_failed_check_posts_to_kind1_and_is_counted(self):
        self.post(weather())
        self.round(marine((WIND, WEST)))
        with patch.object(main, 'weather_volume', side_effect=ValueError('broken')):
            self.assertEqual(self.post(weather(1)), 'kind1')
        with patch.object(main, 'marine_volume', side_effect=ValueError('broken')):
            self.assertEqual(self.round(marine((WIND, WEST), issue=1)), 'kind1')
        self.assertEqual(self.service.state['volume_failures'], 2)

    def test_a_database_failure_is_not_swallowed(self):
        with (
            patch.object(self.outbox, 'weather_seen', side_effect=sqlite3.OperationalError('disk')),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.service.accept(weather())

    def test_only_a_queued_post_is_recorded(self):
        self.post(weather())
        record = self.rows('weather_volume')
        self.clock.now += 10
        self.assertEqual(self.service.accept(weather()), 'duplicate')
        self.start(max_pending=1)
        self.assertEqual(self.service.accept(weather(1, areas=((OSAKA, 22),))), 'full')
        self.assertEqual(self.rows('weather_volume'), record)

    def test_a_marine_summary_without_room_records_nothing(self):
        self.assertEqual(self.service.accept(marine((WIND, WEST))), 'buffered')
        self.clock.now += 400
        with patch.object(self.outbox, 'pending_count', return_value=self.outbox.max_pending + 1):
            self.service._summarize_marine()
        self.assertEqual(self.rows('marine_volume'), [])


class ReplayTests(VolumeCase):
    """2.5: the week of posts from 2026-12-10 gives 9 of 29 marine and 2 of 10 weather on kind 1."""

    async def test_the_real_posts(self):
        destinations = {'marine': [], 'weather': []}
        sent = []
        self.nostr.send = AsyncMock(side_effect=sent.append)
        for item in json.loads(FIXTURES.read_text()):
            self.clock.now = item['posted_at'] - 100
            received = datetime.fromtimestamp(self.clock.now, UTC)
            reports = [azarashi.decode(nmea, timestamp=received) for nmea in item['nmea']]
            family = 'marine' if isinstance(reports[0], dcr.Marine) else 'weather'
            for report in reports:
                self.assertIn(self.service.accept(report), ('buffered', 'queued'))
            self.clock.now = item['posted_at']
            del sent[: len(sent)]
            await self.deliver()
            kinds = sorted(event.kind().as_u16() for event in sent)
            self.assertIn(kinds, ([1, 42], [42]), item['posted_at'])
            destinations[family].append(1 in kinds)
        self.assertEqual((len(destinations['marine']), sum(destinations['marine'])), (29, 9))
        self.assertEqual((len(destinations['weather']), sum(destinations['weather'])), (10, 2))


class SettingTests(unittest.TestCase):
    def load(self, **values):
        base = {
            'SHIRASU_NOSTR_SECRET_KEY': '1' * 64,
            'SHIRASU_RELAY_URLS': RELAY,
            'SHIRASU_GPSD_HOST': 'gpsd',
            'SHIRASU_GPSD_PORT': '2947',
        }
        return main.Settings.load(None, base | values)

    def test_channel_only_repeats_are_on_by_default_and_named_in_the_fingerprint(self):
        self.assertTrue(self.load().channel_only_repeats)
        off = self.load(SHIRASU_CHANNEL_ONLY_REPEATS='0')
        self.assertFalse(off.channel_only_repeats)
        self.assertIn('channel_only_repeats=disabled', main.settings_fingerprint(off))
        with self.assertRaises(ValueError):
            self.load(SHIRASU_CHANNEL_ONLY_REPEATS='maybe')


if __name__ == '__main__':
    unittest.main()
