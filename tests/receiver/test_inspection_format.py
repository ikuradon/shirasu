"""Backup summaries and column clipping in the inspection views."""

from datetime import UTC, datetime
import unittest

from shirasu.inspection import _clip, _width, format_backup, format_history, format_status


CREATED = datetime(2026, 11, 8, 3, 4, 5, tzinfo=UTC).timestamp()


def summary(**values):
    result = {
        'path': '/backups/manual.sqlite3',
        'schema_version': 2,
        'backup_created_at': CREATED,
        'status_updated_at': CREATED - 60,
        'identity': 'a' * 64,
        'counts': {'pending': 1, 'sent': 20, 'expired': 3, 'rejected': 4, 'corrupt': 5},
        'accounts': [{'identity': 'a' * 64}, {'identity': 'b' * 64}],
        'events_verified': 28,
    }
    result.update(values)
    return result


class StatusFormatTests(unittest.TestCase):
    def test_status_lists_the_follow_ups_posted_without_their_thread(self):
        status = {
            'status': {'thread_failures': 3},
            'status_updated_at': {},
            'counts': dict.fromkeys(('pending', 'sent', 'expired'), 0),
            'oldest_pending_age_seconds': None,
            'expired_total': 0,
            'identity': 'a' * 64,
        }
        rows = [line.split() for line in format_status(status, now=CREATED).splitlines()]
        self.assertIn(['返信にできず投稿', '3件'], rows)


class BackupFormatTests(unittest.TestCase):
    def rows(self, text):
        return {line.split()[0]: line.split(maxsplit=1)[1] for line in text.splitlines()[1:-1]}

    def test_verified_backup_lists_counts_and_jst_times(self):
        text = format_backup(summary())
        lines = text.splitlines()
        self.assertEqual(lines[0], 'バックアップを検証しました。')
        self.assertTrue(lines[-1].startswith('復元時は'))
        rows = self.rows(text)
        self.assertEqual(rows['ファイル'], '/backups/manual.sqlite3')
        self.assertEqual(rows['作成日時(JST)'], '2026-11-08 12:04:05')
        self.assertEqual(rows['状態記録の最終更新(JST)'], '2026-11-08 12:03:05')
        self.assertEqual(rows['保存アカウント数'], '2')
        self.assertEqual(rows['送信待ち（全体）'], '1件')
        self.assertEqual(rows['破損（全体）'], '5件')
        self.assertEqual(rows['署名検証'], '28件 正常')
        # Values line up in one column, counting wide characters as two.
        columns = set()
        for line in lines[1:-1]:
            label = line.split(' ')[0]
            rest = line[len(label) :]
            columns.add(_width(label) + len(rest) - len(rest.lstrip(' ')))
        self.assertEqual(len(columns), 1)

    def test_created_backup_and_missing_status_time(self):
        text = format_backup(summary(status_updated_at=None), created=True)
        self.assertEqual(text.splitlines()[0], 'バックアップを作成しました。')
        self.assertEqual(self.rows(text)['状態記録の最終更新(JST)'], '未記録')

    def test_unrepresentable_times_and_terminal_controls_stay_on_one_line(self):
        text = format_backup(
            summary(backup_created_at=float('inf'), status_updated_at=1e300, path='/backups/a\nfake\x1b[2Jrow.sqlite3')
        )
        rows = self.rows(text)
        self.assertEqual(rows['作成日時(JST)'], '不明')
        self.assertEqual(rows['状態記録の最終更新(JST)'], '不明')
        self.assertEqual(rows['ファイル'], '/backups/a fake [2Jrow.sqlite3')
        self.assertNotIn('\x1b', text)
        self.assertEqual(len(text.splitlines()), 14)


class ClipTests(unittest.TestCase):
    def test_text_that_fits_is_unchanged(self):
        self.assertEqual(_clip('abc', 3), 'abc')
        self.assertEqual(_clip('津波', 4), '津波')

    def test_long_text_is_cut_within_the_width_with_an_ellipsis(self):
        self.assertEqual(_clip('abcdef', 4), 'abc…')
        # A wide character that would cross the limit is left out entirely.
        self.assertEqual(_clip('津波警報', 6), '津波…')
        self.assertEqual(_clip('a津波警報', 6), 'a津波…')
        for text, width in (('津波警報', 5), ('abcdef', 2), ('a津波', 3)):
            with self.subTest(text=text, width=width):
                self.assertLessEqual(_width(_clip(text, width)), width)

    def test_combining_characters_take_no_width_and_controls_are_spaced(self):
        self.assertEqual(_width('é'), 1)
        self.assertEqual(_clip('éé', 2), 'éé')
        self.assertEqual(_clip('a\nb\tc', 10), 'a b c')

    def test_history_clips_long_errors_to_their_column(self):
        record = {
            'created_at': CREATED,
            'report_type': 'Report',
            'state': 'pending',
            'attempts': 3,
            'event_id': 'f' * 64,
            'last_error': 'x' * 100,
        }
        text = format_history({'total': 1, 'events': [record]})
        row = text.splitlines()[3]
        self.assertTrue(row.endswith('x' * 47 + '…'))
        self.assertIn('f' * 12 + '  ', row)
        self.assertNotIn('f' * 13, row)


if __name__ == '__main__':
    unittest.main()
