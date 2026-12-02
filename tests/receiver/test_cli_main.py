"""Call the command-line functions in this process.

test_cli.py and friends run the CLI in a guarded child process; these tests
call the same functions directly so each branch is checked (and measured).
"""

import argparse
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nostr_sdk import EventBuilder, Keys, Kind

from shirasu import cli
from shirasu.outbox import Outbox


DCR_NMEA = '$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05'


class ArgumentTests(unittest.TestCase):
    def test_show_id_accepts_a_prefix_and_explains_a_bad_one(self):
        self.assertEqual(cli.show_id('ABCDEF012345'), 'abcdef012345')
        for value in ('abc', 'not-hex-value', 'g' * 64, 'a' * 65):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                cli.show_id(value)

    def test_backup_path_must_not_be_empty(self):
        self.assertEqual(cli.backup_path('backup.sqlite3'), 'backup.sqlite3')
        with self.assertRaisesRegex(argparse.ArgumentTypeError, 'ファイルパス'):
            cli.backup_path('')

    def test_received_at_needs_a_timezone_and_is_returned_in_utc(self):
        self.assertEqual(cli.received_at('2026-11-08T12:00:00+09:00').isoformat(), '2026-11-08T03:00:00+00:00')
        self.assertEqual(cli.received_at('2026-11-08T03:00:00Z').isoformat(), '2026-11-08T03:00:00+00:00')
        for value in ('2026-11-08T12:00:00', 'yesterday', '', '0001-01-01T00:00:00+09:00'):
            with self.subTest(value=value), self.assertRaisesRegex(argparse.ArgumentTypeError, 'ISO 8601'):
                cli.received_at(value)

    def test_input_error_text_is_one_printable_line(self):
        self.assertEqual(cli.input_error_text(OSError('a\nb\t c\x1b[2Jd')), 'a b c[2Jd')
        self.assertEqual(cli.input_error_text(ValueError('  ')), '')


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='shirasu-cli-main-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'state.sqlite3'
        self.enterContext(patch.dict(os.environ, {'SHIRASU_STATE_PATH': str(self.path)}))
        # main() configures logging for the daemon; keep the test process's own.
        self.enterContext(patch.object(cli.logging, 'basicConfig'))

    def run_cli(self, *argv, stdin=b''):
        """Run main() with argv; stdin is bytes or an already prepared text stream."""
        if isinstance(stdin, bytes):
            stdin = io.TextIOWrapper(io.BytesIO(stdin))
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, 'stdout', stdout),
            patch.object(sys, 'stderr', stderr),
            patch.object(sys, 'stdin', stdin),
        ):
            try:
                code = cli.main(list(argv))
            except SystemExit as exit:
                code = exit.code
        return code, stdout.getvalue(), stderr.getvalue()


class OptionTests(CliTestCase):
    def test_option_combinations_are_refused_before_any_work(self):
        for argv in (
            ('--format', 'json'),
            ('--preview', 'a', '--format', 'text'),
            ('--health', '--format', 'json'),
            ('--state', 'sent'),
            ('--limit', '5'),
            ('--status', '--limit', '5'),
            ('--history', '--limit', '0'),
            ('--history', '--limit', '1001'),
            ('--input-format', 'ubx'),
            ('--status', '--received-at', '2026-11-08T00:00:00Z'),
            ('--preview', '-', '-'),
            ('--status', '--history'),
            ('--show', 'abc'),
            ('--backup', ''),
        ):
            with self.subTest(argv=argv):
                code, stdout, stderr = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, '')
                self.assertIn('error:', stderr)
        self.assertFalse(self.path.exists())

    def test_history_limit_boundaries_are_accepted(self):
        Outbox(self.path, 'account').close()
        for limit in ('1', '1000'):
            with self.subTest(limit=limit):
                code, stdout, stderr = self.run_cli('--history', '--limit', limit, '--format', 'json')
                self.assertEqual((code, stderr), (0, ''))
                self.assertEqual(json.loads(stdout)['total'], 0)


class InspectionTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.keys = Keys.generate()
        self.box = Outbox(self.path, self.keys.public_key().to_hex())
        self.addCleanup(self.box.close)
        self.now = time.time()
        event = EventBuilder(Kind(1), f'テスト通報\n---\nNMEA: {DCR_NMEA}').finalize(self.keys)
        self.event_id = event.id().to_hex()
        self.box.enqueue('sent', event.as_json(), self.event_id, self.now - 10)
        self.box.mark_sent('sent', self.now - 9)
        self.save_status(heartbeat=self.now, last_received=self.now - 1)

    def save_status(self, **values):
        status = {'running': True, 'gpsd_connected': True, 'relay_connected': True}
        status.update(values)
        self.box.set_status_many(status, self.now)

    def test_status_is_json_by_default_and_text_on_request(self):
        code, stdout, stderr = self.run_cli('--status')
        self.assertEqual((code, stderr), (0, ''))
        status = json.loads(stdout)
        self.assertIs(status['healthy'], True)
        self.assertEqual(status['counts']['sent'], 1)
        code, stdout, _ = self.run_cli('--status', '--format', 'text')
        self.assertEqual(code, 0)
        self.assertIn('正常', stdout)
        code, stdout, _ = self.run_cli('--status', '--format', 'json')
        self.assertEqual(json.loads(stdout)['healthy'], True)

    def test_status_succeeds_even_when_unhealthy_but_health_fails(self):
        code, stdout, stderr = self.run_cli('--health')
        self.assertEqual((code, stdout, stderr), (0, '', ''))
        self.save_status(gpsd_connected=False)
        code, stdout, stderr = self.run_cli('--health')
        self.assertEqual((code, stdout, stderr), (1, '', ''))
        code, stdout, _ = self.run_cli('--status')
        self.assertEqual(code, 0)
        self.assertIs(json.loads(stdout)['healthy'], False)

    def test_history_as_text_and_json_with_a_state_filter(self):
        code, stdout, stderr = self.run_cli('--history')
        self.assertEqual((code, stderr), (0, ''))
        self.assertIn('送信済み', stdout)
        self.assertIn(self.event_id[:12], stdout)
        code, stdout, _ = self.run_cli('--history', '--state', 'pending', '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)['total'], 0)
        code, stdout, _ = self.run_cli('--history', '--state', 'sent', '--format', 'json', '--limit', '1')
        self.assertEqual([event['event_id'] for event in json.loads(stdout)['events']], [self.event_id])

    def test_show_as_text_and_json(self):
        code, stdout, stderr = self.run_cli('--show', self.event_id[:12])
        self.assertEqual((code, stderr), (0, ''))
        self.assertIn('テスト通報', stdout)
        code, stdout, _ = self.run_cli('--show', self.event_id.upper(), '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)['event']['event_id'], self.event_id)

    def test_unknown_event_and_unreadable_state_are_brief_failures(self):
        code, stdout, stderr = self.run_cli('--show', '0' * 64)
        self.assertEqual((code, stdout), (1, ''))
        self.assertTrue(stderr.startswith('保存状態を読み取れません: '))
        self.assertEqual(len(stderr.splitlines()), 1)
        missing = self.root / 'missing' / 'state.sqlite3'
        with patch.dict(os.environ, {'SHIRASU_STATE_PATH': str(missing)}):
            for argv in (('--status',), ('--health',), ('--history',)):
                with self.subTest(argv=argv):
                    code, stdout, stderr = self.run_cli(*argv)
                    self.assertEqual((code, stdout), (1, ''))
                    self.assertTrue(stderr.startswith('保存状態を読み取れません: '))
        self.assertFalse(missing.parent.exists())


class BackupTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.box = Outbox(self.path, Keys.generate().public_key().to_hex())
        self.addCleanup(self.box.close)
        self.box.set_status('running', True, time.time())

    def test_create_then_verify_in_text_and_json(self):
        archive = self.root / 'backup.sqlite3'
        code, stdout, stderr = self.run_cli('--backup', str(archive))
        self.assertEqual((code, stderr), (0, ''))
        self.assertTrue(stdout.startswith('バックアップを作成しました。'))
        self.assertTrue(archive.is_file())
        code, stdout, stderr = self.run_cli('--verify-backup', str(archive))
        self.assertEqual((code, stderr), (0, ''))
        self.assertTrue(stdout.startswith('バックアップを検証しました。'))
        code, stdout, _ = self.run_cli('--verify-backup', str(archive), '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)['identity'], self.box.identity)
        second = self.root / 'second.sqlite3'
        code, stdout, _ = self.run_cli('--backup', str(second), '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)['path'], str(second))

    def test_failures_name_the_operation_on_one_line(self):
        archive = self.root / 'backup.sqlite3'
        archive.write_bytes(b'existing file')
        code, stdout, stderr = self.run_cli('--backup', str(archive))
        self.assertEqual((code, stdout), (1, ''))
        self.assertTrue(stderr.startswith('バックアップを作成できません: '))
        self.assertEqual(archive.read_bytes(), b'existing file')
        code, stdout, stderr = self.run_cli('--verify-backup', str(self.root / 'missing.sqlite3'))
        self.assertEqual((code, stdout), (1, ''))
        self.assertTrue(stderr.startswith('バックアップを検証できません: '))
        self.assertEqual(len(stderr.splitlines()), 1)


class PreviewTests(CliTestCase):
    def test_standard_input_is_previewed_and_counted(self):
        code, stdout, stderr = self.run_cli(
            '--preview', '-', '--received-at', '2026-11-08T12:00:00+09:00', stdin=(DCR_NMEA + '\n').encode()
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn('NMEA: ' + DCR_NMEA, stdout)
        self.assertIn('プレビュー: 読取 1件 / 表示 1件 / 除外 0件 / エラー 0件', stderr)
        self.assertFalse(self.path.exists())

    def test_unreadable_file_is_counted_and_later_files_are_still_read(self):
        source = self.root / 'reports.nmea'
        source.write_text(DCR_NMEA + '\n', encoding='ascii')
        code, stdout, stderr = self.run_cli('--preview', str(self.root / 'missing.nmea'), str(source))
        self.assertEqual(code, 1)
        self.assertIn('NMEA: ' + DCR_NMEA, stdout)
        self.assertIn('入力を読み取れません: ', stderr)
        self.assertIn('読取 1件 / 表示 1件 / 除外 0件 / エラー 1件', stderr)

    def test_input_without_reports_is_a_failure(self):
        code, stdout, stderr = self.run_cli('--preview', '-', stdin=b'no reports here\n')
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn('通報データが見つかりません。', stderr)

    def test_standard_input_is_not_closed(self):
        stdin = io.TextIOWrapper(io.BytesIO((DCR_NMEA + '\n').encode()))
        self.assertEqual(self.run_cli('--preview', '-', stdin=stdin)[0], 0)
        self.assertFalse(stdin.closed)


class DaemonTests(CliTestCase):
    def test_without_a_command_the_receiver_runs_with_the_deployment_settings(self):
        settings = object()
        with (
            patch.object(cli.service.Settings, 'load', return_value=settings) as load,
            patch.object(cli.service, 'run', new=AsyncMock()) as run,
        ):
            code, stdout, stderr = self.run_cli()
        self.assertEqual((code, stdout, stderr), (0, '', ''))
        load.assert_called_once_with()
        run.assert_awaited_once_with(settings)

    def test_a_receiver_failure_is_logged_and_exits_with_status_1(self):
        with (
            patch.object(cli.service.Settings, 'load', return_value=object()),
            patch.object(cli.service, 'run', new=AsyncMock(side_effect=RuntimeError('relay key'))),
            patch.object(cli.service, 'logger') as logger,
        ):
            code, _, _ = self.run_cli()
        self.assertEqual(code, 1)
        logger.exception.assert_called_once_with('Shirasu stopped with an error')

    def test_missing_settings_are_a_logged_failure(self):
        with (
            patch.object(cli.service.configuration, 'legacy_config', return_value=None),
            patch.object(cli.service.configuration, 'SECRETS_DIR', Path('/nonexistent')),
            patch.dict(os.environ, {}, clear=True),
            patch.object(cli.service, 'logger') as logger,
            patch.object(cli.service, 'run', new=Mock()) as run,
        ):
            code, _, _ = self.run_cli()
        self.assertEqual(code, 1)
        run.assert_not_called()
        logger.exception.assert_called_once()

    def test_module_entry_point_exits_with_the_cli_status(self):
        modules = {key: value for key, value in sys.modules.items() if key != 'shirasu.__main__'}
        with (
            patch('shirasu.cli.main', return_value=3) as main,
            patch.dict(sys.modules, modules, clear=True),
            self.assertRaises(SystemExit) as raised,
        ):
            runpy.run_module('shirasu', run_name='__main__')
        self.assertEqual(raised.exception.code, 3)
        main.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
