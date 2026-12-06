"""Argument checks and capacity edges of the durable outbox."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from shirasu.outbox import SCHEMA_VERSION, Outbox


def signed_note(event_id):
    return json.dumps({'id': event_id, 'content': '通報', 'sig': 'test-signature'})


class OutboxBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state' / 'shirasu.sqlite3'

    def open(self, identity='account-a', **options):
        box = Outbox(self.path, identity, **options)
        self.addCleanup(box.close)
        return box

    def enqueue(self, box, key, now, event_id=None):
        event_id = event_id or key + '-event'
        return box.enqueue(key, signed_note(event_id), event_id, now)

    def test_invalid_settings_are_refused_before_creating_storage(self):
        invalid = (
            {'identity': ''},
            {'identity': None},
            {'identity': b'account'},
            {'dedup_seconds': 0},
            {'dedup_seconds': -1},
            {'dedup_seconds': float('nan')},
            {'dedup_seconds': float('inf')},
            {'dedup_seconds': 'day'},
            {'max_age_seconds': -0.001},
            {'max_age_seconds': float('inf')},
            {'max_pending': 0},
            {'max_pending': -1},
            {'max_pending': True},
            {'max_pending': 1.0},
            {'max_pending': '10'},
        )
        for options in invalid:
            with self.subTest(options=options):
                options = {'identity': 'account-a', **options}
                with self.assertRaises((ValueError, TypeError)):
                    Outbox(self.path, **options)
        self.assertFalse(self.path.parent.exists())

    def test_smallest_valid_settings_are_accepted(self):
        box = self.open(dedup_seconds=0.001, max_age_seconds=0, max_pending=1)
        self.assertEqual((box.dedup_seconds, box.max_age_seconds, box.max_pending), (0.001, 0.0, 1))

    def test_unsupported_schema_version_is_refused_and_left_unchanged(self):
        self.path.parent.mkdir(parents=True)
        connection = sqlite3.connect(self.path)
        connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION + 1}')
        connection.close()
        with self.assertRaisesRegex(RuntimeError, 'Unsupported outbox database version'):
            Outbox(self.path, 'account-a')
        connection = sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION + 1)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0], 0)

    def test_enqueue_refuses_empty_or_non_text_values_and_bad_times(self):
        box = self.open()
        for key, event_json, event_id in (
            ('', '{}', 'id'),
            ('key', '', 'id'),
            ('key', '{}', ''),
            (None, '{}', 'id'),
            ('key', b'{}', 'id'),
            ('key', '{}', 1),
        ):
            with self.subTest(values=(key, event_json, event_id)), self.assertRaises(ValueError):
                box.enqueue(key, event_json, event_id, 10)
        for now in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(now=now), self.assertRaises(ValueError):
                box.enqueue('key', '{}', 'id', now)
        self.assertEqual(box.pending_count(), 0)

    def test_retry_delay_must_be_finite_and_not_negative(self):
        box = self.open()
        self.enqueue(box, 'warning', 10)
        for delay in (-0.001, float('nan'), float('inf')):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                box.mark_failed('warning', 'timeout', 11, delay)
        # Nothing was recorded for the refused calls.
        self.assertEqual(box.next_due(10)['attempts'], 0)
        box.mark_failed('warning', 'timeout', 11, 0)
        record = box.next_due(11)
        self.assertEqual((record['attempts'], record['next_attempt_at']), (1, 11))

    def test_capacity_counts_exactly_max_pending_events(self):
        box = self.open(max_pending=3)
        self.assertEqual([self.enqueue(box, f'report-{index}', index) for index in range(3)], ['queued'] * 3)
        self.assertEqual(box.pending_count(), 3)
        self.assertEqual(self.enqueue(box, 'report-3', 3), 'full')
        # A rejected or corrupt event no longer waits, so it frees its place.
        box.mark_rejected('report-0', 'blocked: banned', 4)
        self.assertEqual(self.enqueue(box, 'report-3', 4), 'queued')
        self.assertEqual(self.enqueue(box, 'report-4', 4), 'full')
        box.mark_corrupt('report-1', 5)
        self.assertEqual(self.enqueue(box, 'report-4', 5), 'queued')
        self.assertEqual(box.pending_count(), 3)

    def test_saving_a_collected_report_skips_the_capacity_check_and_keeps_an_existing_event(self):
        box = self.open(max_pending=1)
        self.enqueue(box, 'first', 10)
        with box.connection:
            # The buffered report already counted towards capacity.
            box.save_in_transaction('collected', [('collected', signed_note('collected-event'), 'collected-event')], 11)
        self.assertEqual(box.pending_count(), 2)
        with box.connection:
            box.save_in_transaction('first', [('first', signed_note('replacement'), 'replacement')], 12)
        rows = {row['key']: dict(row) for row in box.connection.execute('SELECT * FROM events')}
        self.assertEqual(rows['first']['event_id'], 'first-event')
        self.assertEqual((rows['first']['created_at'], rows['first']['last_seen']), (10, 12))
        with box.connection:
            # An older receipt never moves last_seen backwards.
            box.save_in_transaction('first', [('first', signed_note('replacement'), 'replacement')], 5)
        self.assertEqual(box.connection.execute("SELECT last_seen FROM events WHERE key='first'").fetchone()[0], 12)

    def test_in_transaction_writes_are_rolled_back_with_the_callers_transaction(self):
        box = self.open()
        self.enqueue(box, 'first', 10)
        with self.assertRaises(RuntimeError), box.connection:
            box.save_in_transaction('collected', [('collected', signed_note('collected-event'), 'collected-event')], 11)
            box.refresh_in_transaction('first', 12)
            self.assertTrue(box.has_event('collected'))
            raise RuntimeError('the caller fails after saving')
        rows = {row['key']: dict(row) for row in box.connection.execute('SELECT * FROM events')}
        self.assertEqual(set(rows), {'first'})
        self.assertEqual(rows['first']['last_seen'], 10)
        self.assertFalse(box.connection.in_transaction)


if __name__ == '__main__':
    unittest.main()
