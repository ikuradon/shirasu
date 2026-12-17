"""The metrics exporter's and backup worker's main() and their remaining edges, in this process."""

import http.client
import json
import os
from pathlib import Path
import signal
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from shirasu import backup_worker, metrics
from shirasu.outbox import Outbox


ARCHIVE = 'auto-20261109T123653016941Z-4c2fd024113a48cfbf27b388fc4525bd.sqlite3'


class TemporaryState(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='shirasu-entry-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'state.sqlite3'
        self.backups = self.root / 'backups'
        # Fix every setting main() reads, whatever the environment running the tests holds.
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    'SHIRASU_STATE_PATH': str(self.path),
                    'SHIRASU_BACKUP_DIR': str(self.backups),
                    'SHIRASU_BACKUP_INTERVAL_SECONDS': '3600',
                    'SHIRASU_BACKUP_KEEP_COUNT': '168',
                    'SHIRASU_LOG_LEVEL': 'INFO',
                },
            )
        )
        self.enterContext(patch('logging.basicConfig'))

    def save_backup_status(self, now, **values):
        self.backups.mkdir(exist_ok=True)
        state = {
            'version': 1,
            'running': True,
            'heartbeat': now,
            'last_attempt': now - 20,
            'last_success': now - 10,
            'last_file': ARCHIVE,
            'last_error': None,
            'retention_error': None,
            'interval_seconds': 3600,
            'keep_count': 168,
            'next_attempt_at': now + 3590,
        }
        state.update(values)
        (self.backups / 'status.json').write_text(json.dumps(state), encoding='utf-8')
        (self.backups / ARCHIVE).write_bytes(b'archive')
        return state


class MetricsValueTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.now = 5000.0
        self.collector = metrics.Collector(self.path, clock=lambda: self.now, backup_dir=self.backups)
        self.box = Outbox(self.path, 'account')
        self.addCleanup(self.box.close)
        self.box.set_status_many(
            {
                'running': True,
                'gpsd_connected': True,
                'relay_connected': True,
                'heartbeat': self.now - 1,
                'last_received': self.now - 2,
                'last_published': self.now - 3,
            },
            self.now,
        )

    def test_number_accepts_only_finite_nonnegative_values(self):
        self.assertEqual(metrics.number(0), 0.0)
        self.assertEqual(metrics.number('2.5'), 2.5)
        for value in (-0.001, float('nan'), float('inf'), float('-inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                metrics.number(value)
        with self.assertRaises(OverflowError):
            metrics.number(10**400)

    def test_every_described_metric_is_exported_once_with_its_type(self):
        self.save_backup_status(self.now)
        text = self.collector.render().decode()
        samples = [line.split()[0] for line in text.splitlines() if not line.startswith('#')]
        self.assertEqual(sorted(samples), sorted('shirasu_' + name for name in metrics.METRICS))
        for name, (kind, description) in metrics.METRICS.items():
            with self.subTest(name=name):
                self.assertIn(f'# HELP shirasu_{name} {description}\n# TYPE shirasu_{name} {kind}\n', text)
                self.assertIn(kind, ('gauge', 'counter'))

    def test_healthy_state_values(self):
        self.save_backup_status(self.now)
        values = self.collector.collect()
        self.assertEqual(
            {
                name: values[name]
                for name in (
                    'state_readable',
                    'healthy',
                    'process_running',
                    'gpsd_connected',
                    'relay_connected',
                    'pending_reports',
                    'oldest_pending_age_seconds',
                    'retrying_head_age_seconds',
                    'delivery_failed',
                    'dropped_reports_total',
                    'expired_reports',
                    'expired_reports_total',
                    'rejected_reports',
                    'corrupt_reports',
                    'signing_failed',
                    'fallback_reports_total',
                    'discarded_reports_total',
                    'tag_failures_total',
                    'thread_failures_total',
                    'volume_failures_total',
                    'channel_only_reports_total',
                )
            },
            {
                'state_readable': 1,
                'healthy': 1,
                'process_running': 1,
                'gpsd_connected': 1,
                'relay_connected': 1,
                'pending_reports': 0,
                'oldest_pending_age_seconds': 0,
                'retrying_head_age_seconds': 0,
                'delivery_failed': 0,
                'dropped_reports_total': 0,
                'expired_reports': 0,
                'expired_reports_total': 0,
                'rejected_reports': 0,
                'corrupt_reports': 0,
                'signing_failed': 0,
                'fallback_reports_total': 0,
                'discarded_reports_total': 0,
                'tag_failures_total': 0,
                'thread_failures_total': 0,
                'volume_failures_total': 0,
                'channel_only_reports_total': 0,
            },
        )
        self.assertEqual(
            (
                values['heartbeat_timestamp_seconds'],
                values['last_received_timestamp_seconds'],
                values['last_published_timestamp_seconds'],
            ),
            (self.now - 1, self.now - 2, self.now - 3),
        )
        self.assertEqual(
            {name: value for name, value in values.items() if name.startswith('backup_')},
            {
                'backup_state_readable': 1,
                'backup_healthy': 1,
                'backup_process_running': 1,
                'backup_heartbeat_timestamp_seconds': self.now,
                'backup_last_attempt_timestamp_seconds': self.now - 20,
                'backup_last_success_timestamp_seconds': self.now - 10,
                'backup_has_success': 1,
                'backup_interval_seconds': 3600,
                'backup_failed': 0,
                'backup_retention_failed': 0,
                'backup_last_file_present': 1,
            },
        )

    def test_negative_or_unrepresentable_saved_values_make_state_unreadable(self):
        for name, value in (('dropped_full', -1), ('text_fallbacks', 10**400), ('heartbeat', -5)):
            with self.subTest(name=name):
                self.box.set_status(name, value, self.now)
                with self.assertLogs('shirasu.metrics', level='WARNING'):
                    self.assertEqual(self.collector.collect_delivery(), {'state_readable': 0, 'healthy': 0})
                self.box.set_status(name, 0 if name != 'heartbeat' else self.now, self.now)
                with self.assertLogs('shirasu.metrics', level='INFO'):
                    self.assertEqual(self.collector.collect_delivery()['state_readable'], 1)

    def test_bad_backup_numbers_make_backup_state_unreadable(self):
        for values in ({'next_attempt_at': -1}, {'keep_count': 10**400}, {'last_attempt': -1}, {'last_success': -1}):
            with self.subTest(values=values):
                self.save_backup_status(self.now, **values)
                with self.assertLogs('shirasu.metrics', level='WARNING'):
                    self.assertEqual(self.collector.collect_backup(), {'backup_state_readable': 0, 'backup_healthy': 0})
                self.save_backup_status(self.now)
                with self.assertLogs('shirasu.metrics', level='INFO'):
                    self.assertEqual(self.collector.collect_backup()['backup_state_readable'], 1)
        self.save_backup_status(self.now, next_attempt_at=None, last_attempt=None, last_success=None)
        values = self.collector.collect_backup()
        self.assertEqual(
            (
                values['backup_last_attempt_timestamp_seconds'],
                values['backup_last_success_timestamp_seconds'],
                values['backup_has_success'],
                values['backup_healthy'],
            ),
            (0, 0, 0, 0),
        )

    def test_unknown_http_path_is_not_found_and_not_cached(self):
        with metrics.MetricsServer(('127.0.0.1', 0), self.collector) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                self.addCleanup(connection.close)
                connection.request('GET', '/metrics/extra')
                response = connection.getresponse()
                self.assertEqual((response.status, response.read()), (404, b'not found\n'))
                self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                connection.request('GET', '/healthz?probe=1')
                response = connection.getresponse()
                self.assertEqual((response.status, response.read()), (200, b'ok\n'))
            finally:
                server.shutdown()
                thread.join(5)


class MetricsMainTests(TemporaryState):
    def test_main_serves_the_configured_paths_until_stopped(self):
        started = threading.Event()
        handlers = {}
        server_holder = {}
        original = metrics.MetricsServer

        class Server(original):
            def serve_forever(self, poll_interval=0.05):
                server_holder['server'] = self
                started.set()
                super().serve_forever(poll_interval)

        def install(signum, handler):
            handlers[signum] = handler

        result = {}
        with (
            patch.object(metrics, 'MetricsServer', Server),
            patch.object(metrics.signal, 'signal', install),
            patch('sys.argv', ['metrics', '--host', '127.0.0.1', '--port', '0']),
            self.assertLogs('shirasu.metrics', level='INFO') as logs,
        ):
            thread = threading.Thread(target=lambda: result.update(code=metrics.main()), daemon=True)
            thread.start()
            self.assertTrue(started.wait(5))
            server = server_holder['server']
            try:
                self.assertEqual(server.collector.path, str(self.path))
                self.assertEqual(server.collector.backup_dir, str(self.backups))
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                self.addCleanup(connection.close)
                connection.request('GET', '/healthz')
                self.assertEqual(connection.getresponse().read(), b'ok\n')
                self.assertIn(signal.SIGTERM, handlers)
                with self.assertRaises(KeyboardInterrupt):
                    handlers[signal.SIGTERM](signal.SIGTERM, None)
            finally:
                server.shutdown()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, {'code': 0})
        self.assertIn(f'Metrics listening on 127.0.0.1:{server.server_port}', logs.output[0])

    def test_keyboard_interrupt_ends_serving_with_status_0(self):
        server = Mock()
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock(return_value=False)
        server.serve_forever.side_effect = KeyboardInterrupt
        server.server_port = 9016
        with (
            patch.object(metrics, 'MetricsServer', return_value=server) as make,
            patch.object(metrics.signal, 'signal'),
            patch('sys.argv', ['metrics']),
            self.assertLogs('shirasu.metrics', level='INFO'),
        ):
            self.assertEqual(metrics.main(), 0)
        address, collector = make.call_args.args
        self.assertEqual(address, ('0.0.0.0', 9016))
        self.assertIsInstance(collector, metrics.Collector)
        server.__exit__.assert_called_once()


class BackupWorkerMainTests(TemporaryState):
    def test_health_is_silent_and_uses_the_saved_status(self):
        with self.assertNoLogs('shirasu.backup'):
            self.assertEqual(backup_worker.main(['--health']), 1)
        self.assertFalse(self.backups.exists())
        self.save_backup_status(time.time())
        self.assertEqual(backup_worker.main(['--health']), 0)
        self.save_backup_status(time.time(), last_error='OSError: disk full')
        self.assertEqual(backup_worker.main(['--health']), 1)

    def test_invalid_settings_fail_silently_for_health_and_loudly_for_the_worker(self):
        with patch.dict(os.environ, {'SHIRASU_BACKUP_INTERVAL_SECONDS': '0'}):
            with self.assertNoLogs('shirasu.backup'):
                self.assertEqual(backup_worker.main(['--health']), 1)
            with self.assertLogs('shirasu.backup', level='ERROR') as logs:
                self.assertEqual(backup_worker.main([]), 1)
        self.assertIn('Backup worker stopped with an error: ValueError: ', logs.output[0])

    def test_worker_runs_with_signal_handlers_that_stop_it(self):
        handlers = {}
        worker = Mock()
        worker.stop = threading.Event()

        def run():
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        worker.run.side_effect = run

        def install(signum, handler):
            handlers[signum] = handler

        with (
            patch.object(backup_worker, 'Worker', return_value=worker) as make,
            patch.object(backup_worker.signal, 'signal', install),
        ):
            self.assertEqual(backup_worker.main([]), 0)
        settings = make.call_args.args[0]
        self.assertEqual((settings.state_path, settings.backup_dir), (str(self.path), str(self.backups)))
        self.assertEqual(set(handlers), {signal.SIGTERM, signal.SIGINT})
        self.assertTrue(worker.stop.is_set())

    def test_worker_failure_is_logged_without_a_traceback_dump(self):
        worker = Mock()
        worker.run.side_effect = RuntimeError('Another backup worker is using\nthis directory')
        with (
            patch.object(backup_worker, 'Worker', return_value=worker),
            patch.object(backup_worker.signal, 'signal'),
            self.assertLogs('shirasu.backup', level='ERROR') as logs,
        ):
            self.assertEqual(backup_worker.main([]), 1)
        self.assertEqual(
            logs.output,
            [
                'ERROR:shirasu.backup:Backup worker stopped with an error: '
                'RuntimeError: Another backup worker is using this directory'
            ],
        )


class BackupWorkerEdgeTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.backups.mkdir()
        self.settings = backup_worker.Settings(str(self.path), str(self.backups), 3600, 1)

    def test_oversized_status_file_is_not_read(self):
        state = self.save_backup_status(1000)
        text = json.dumps(state)
        (self.backups / 'status.json').write_text(text + ' ' * (65536 - len(text)), encoding='utf-8')
        self.assertIsNotNone(backup_worker.read_status(self.backups))
        (self.backups / 'status.json').write_text(text + ' ' * (65537 - len(text)), encoding='utf-8')
        self.assertIsNone(backup_worker.read_status(self.backups))

    def test_saved_success_older_than_its_own_archive_is_not_trusted(self):
        now = time.time()
        self.save_backup_status(now - 10, last_success=now - 10, last_attempt=now - 10)
        instance = backup_worker.Worker(self.settings, clock=lambda: now, monotonic=lambda: 50.0)
        with patch.object(backup_worker, 'verify_backup', return_value={'backup_created_at': now - 5}):
            instance.recover_schedule()
        self.assertIsNone(instance.state['last_success'])
        self.assertEqual(instance.state['last_error'], 'ValueError: Saved backup timestamps are inconsistent')
        self.assertEqual(instance.deadline, 50.0)

    def test_archive_removed_by_someone_else_during_pruning_is_skipped(self):
        current = self.backups / 'auto-20261109T000000000000Z-00000000000000000000000000000002.sqlite3'
        older = self.backups / 'auto-20261108T000000000000Z-00000000000000000000000000000001.sqlite3'
        for path in (current, older):
            path.write_bytes(b'archive')
        instance = backup_worker.Worker(self.settings)
        original = backup_worker.archive_path
        calls = []

        def vanish(directory, name):
            calls.append(name)
            if name == older.name and calls.count(name) == 2:
                older.unlink()
            return original(directory, name)

        with patch.object(backup_worker, 'archive_path', vanish):
            self.assertEqual(instance.prune(current), 0)
        self.assertTrue(current.exists())
        self.assertEqual(calls.count(older.name), 2)


if __name__ == '__main__':
    unittest.main()
