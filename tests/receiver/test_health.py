"""Boundaries of the shared health checks: the receiver's (<) and the backup worker's (<=)."""

import unittest

from shirasu import backup_worker
from shirasu.health import HEARTBEAT_STALE_SECONDS, delivery_error_active, healthy


NOW = 10_000.0
STALE = HEARTBEAT_STALE_SECONDS


def snapshot(pending_age=None, **status):
    state = {'running': True, 'gpsd_connected': True, 'relay_connected': True, 'heartbeat': NOW, 'last_received': NOW}
    state.update(status)
    return {
        'status': state,
        'counts': {'pending': 0 if pending_age is None else 1},
        'oldest_pending_age_seconds': pending_age,
    }


class ReceiverHealthTests(unittest.TestCase):
    def test_fresh_state_is_healthy(self):
        self.assertIs(healthy(snapshot(), NOW), True)

    def test_heartbeat_and_receipt_are_stale_exactly_at_the_limit(self):
        for name in ('heartbeat', 'last_received'):
            with self.subTest(name=name):
                self.assertTrue(healthy(snapshot(**{name: NOW - STALE + 0.001}), NOW))
                self.assertFalse(healthy(snapshot(**{name: NOW - STALE}), NOW))

    def test_timestamps_in_the_future_are_unhealthy(self):
        for name in ('heartbeat', 'last_received'):
            with self.subTest(name=name):
                self.assertTrue(healthy(snapshot(**{name: NOW}), NOW))
                self.assertFalse(healthy(snapshot(**{name: NOW + 0.001}), NOW))

    def test_missing_timestamps_count_as_epoch_zero(self):
        state = snapshot()
        del state['status']['heartbeat']
        self.assertFalse(healthy(state, NOW))

    def test_pending_report_is_stale_exactly_at_the_limit(self):
        self.assertTrue(healthy(snapshot(pending_age=0), NOW))
        self.assertTrue(healthy(snapshot(pending_age=STALE - 0.001), NOW))
        self.assertFalse(healthy(snapshot(pending_age=STALE), NOW))

    def test_each_connection_flag_is_required(self):
        for name in ('running', 'gpsd_connected', 'relay_connected'):
            with self.subTest(name=name):
                self.assertFalse(healthy(snapshot(**{name: False}), NOW))
                state = snapshot()
                del state['status'][name]
                self.assertFalse(healthy(state, NOW))


class DeliveryErrorTests(unittest.TestCase):
    def error(self, **status):
        values = {
            'last_delivery_error': 'relay unavailable',
            'last_delivery_error_at': NOW - 10,
            'relay_confirmed_at': NOW - 5,
        }
        return snapshot(**{**values, **status})

    def test_no_error_is_never_active(self):
        self.assertFalse(delivery_error_active(snapshot()))
        self.assertFalse(delivery_error_active(snapshot(last_delivery_error='')))
        self.assertFalse(delivery_error_active(snapshot(last_delivery_error=None)))

    def test_error_clears_only_after_a_later_confirmed_connection_with_nothing_waiting(self):
        self.assertFalse(delivery_error_active(self.error()))
        self.assertTrue(healthy(self.error(), NOW))
        # The confirmation must be strictly after the failure.
        self.assertTrue(delivery_error_active(self.error(relay_confirmed_at=NOW - 10)))
        self.assertTrue(delivery_error_active(self.error(relay_confirmed_at=NOW - 11)))
        self.assertTrue(delivery_error_active(self.error(relay_connected=False)))
        state = self.error()
        del state['status']['relay_confirmed_at']
        self.assertTrue(delivery_error_active(state))

    def test_a_waiting_report_keeps_the_error(self):
        state = self.error()
        state['counts']['pending'] = 1
        self.assertTrue(delivery_error_active(state))
        self.assertFalse(healthy(state, NOW))
        # Without counts the error cannot be shown to be resolved.
        del state['counts']
        self.assertTrue(delivery_error_active(state))


class BackupHealthTests(unittest.TestCase):
    INTERVAL = 3600

    def state(self, **values):
        state = {
            'running': True,
            'heartbeat': NOW,
            'last_success': NOW - 60,
            'last_attempt': NOW - 60,
            'last_error': None,
            'retention_error': None,
        }
        state.update(values)
        return state

    def check(self, file_present=True, **values):
        return backup_worker.state_healthy(self.state(**values), NOW, self.INTERVAL, file_present)

    def test_fresh_success_is_healthy(self):
        self.assertIs(self.check(), True)

    def test_heartbeat_is_still_fresh_exactly_at_the_limit(self):
        self.assertTrue(self.check(heartbeat=NOW - STALE))
        self.assertFalse(self.check(heartbeat=NOW - STALE - 0.001))
        self.assertFalse(self.check(heartbeat=NOW + 0.001))

    def test_success_is_still_fresh_at_interval_plus_two_minutes(self):
        limit = self.INTERVAL + 120
        self.assertTrue(self.check(last_success=NOW - limit, last_attempt=NOW - limit))
        self.assertFalse(self.check(last_success=NOW - limit - 0.001, last_attempt=NOW - limit))
        self.assertFalse(self.check(last_success=NOW + 0.001, last_attempt=None))

    def test_success_must_be_a_real_timestamp(self):
        for value in (None, True, float('nan'), float('inf'), -1, '100'):
            with self.subTest(value=value):
                self.assertFalse(self.check(last_success=value))
        self.assertTrue(self.check(last_success=NOW, last_attempt=None))

    def test_attempt_in_the_future_is_unhealthy(self):
        self.assertTrue(self.check(last_attempt=NOW))
        self.assertFalse(self.check(last_attempt=NOW + 0.001))

    def test_recorded_errors_stopped_worker_and_missing_file_are_unhealthy(self):
        self.assertFalse(self.check(last_error='OSError: disk full'))
        self.assertFalse(self.check(retention_error='PermissionError: denied'))
        self.assertFalse(self.check(running=False))
        self.assertFalse(self.check(file_present=False))
        self.assertTrue(self.check(last_error='', retention_error=''))


if __name__ == '__main__':
    unittest.main()
