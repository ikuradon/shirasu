"""Consistent, standalone SQLite backups without changing delivery state."""

from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from nostr_sdk import Event

from shirasu.outbox import read_connection


BACKUP_FORMAT_VERSION = '1'
BACKUP_TIMEOUT_SECONDS = 60
STATES = ('pending', 'sent', 'expired', 'rejected', 'corrupt')
REQUIRED_COLUMNS = {
    'events': {
        'identity',
        'key',
        'event_json',
        'event_id',
        'state',
        'attempts',
        'created_at',
        'last_seen',
        'next_attempt_at',
        'sent_at',
        'last_error',
    },
    'status': {'identity', 'name', 'value', 'updated_at'},
    'metadata': {'name', 'value'},
}
PRIMARY_KEYS = {'events': ('identity', 'key'), 'status': ('identity', 'name'), 'metadata': ('name',)}


def _sidecars(path):
    return [Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')]


def _check_destination(path):
    if os.path.lexists(path) or any(os.path.lexists(item) for item in _sidecars(path)):
        raise FileExistsError('保存先または付随ファイルが既に存在します。別のファイル名を指定してください')
    if not path.parent.is_dir():
        raise FileNotFoundError('バックアップ先のディレクトリがありません')


def _finite(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{label}が不正です')
    return value


def _identity(value):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('保存された投稿アカウントが不正です')
    return value


def _reject_json_constant(value):
    raise ValueError('状態JSONに有限でない数値があります')


def _validate_schema(connection):
    for table, expected in REQUIRED_COLUMNS.items():
        kind = connection.execute('SELECT type FROM sqlite_master WHERE name = ?', (table,)).fetchone()
        if kind is None or kind['type'] != 'table':
            raise ValueError('状態DBのテーブル構造が不正です')
        columns = connection.execute(f'PRAGMA table_info({table})').fetchall()
        if not expected.issubset({row['name'] for row in columns}):
            raise ValueError('状態DBに必要な列がありません')
        primary = tuple(row['name'] for row in sorted(columns, key=lambda row: row['pk']) if row['pk'])
        if primary != PRIMARY_KEYS[table]:
            raise ValueError('状態DBの主キーが不正です')


def _check_file(path):
    if not path.is_file():
        raise FileNotFoundError('バックアップファイルがありません')
    if any(os.path.lexists(item) for item in _sidecars(path)):
        raise ValueError('付随ファイルがあります。単独のバックアップファイルを指定してください')
    # Refuse WAL format before SQLite can create shared-memory sidecars. The
    # backup writer switches its copy to DELETE mode before publishing it.
    with path.open('rb') as handle:
        header = handle.read(20)
    if len(header) != 20 or header[:16] != b'SQLite format 3\x00':
        raise ValueError('SQLiteのバックアップファイルではありません')
    if header[18:20] != b'\x01\x01':
        raise ValueError('WALに依存しない単独のバックアップファイルを指定してください')


def _created_at(connection):
    """Check the archive's integrity and format; return when it was made."""
    result = connection.execute('PRAGMA integrity_check').fetchall()
    if [row[0] for row in result] != ['ok']:
        raise ValueError('バックアップのSQLite整合性検査に失敗しました')
    metadata = dict(connection.execute('SELECT name, value FROM metadata').fetchall())
    if metadata.get('backup_format_version') != BACKUP_FORMAT_VERSION:
        raise ValueError('この形式のバックアップには対応していません')
    try:
        created_at = float(metadata['backup_created_at'])
        _finite(created_at, 'バックアップ作成日時')
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError('バックアップ作成日時が不正です') from error
    return created_at


def _check_event(row):
    state = row['state']
    if state not in STATES:
        raise ValueError('保存された配送状態が不正です')
    if not isinstance(row['key'], str) or not row['key']:
        raise ValueError('保存された通報キーが不正です')
    if not isinstance(row['attempts'], int) or row['attempts'] < 0:
        raise ValueError('保存された失敗回数が不正です')
    if not isinstance(row['last_error'], str):
        raise ValueError('保存された失敗理由が不正です')
    for name in ('created_at', 'last_seen', 'next_attempt_at'):
        _finite(row[name], '配送日時')
    if state == 'sent':
        _finite(row['sent_at'], '送信日時')
    elif row['sent_at'] is not None:
        raise ValueError('未送信の記録に送信日時があります')
    if state != 'corrupt':  # A corrupt event was quarantined by the daemon: its signature is damaged.
        _check_signature(row)


def _check_signature(row):
    try:
        event = Event.from_json(row['event_json'])
        valid = event.verify() and event.id().to_hex() == row['event_id'] and event.author().to_hex() == row['identity']
    except Exception as error:
        raise ValueError('保存された署名イベントを読み取れません') from error
    if not valid:
        raise ValueError('保存された署名イベントの署名・ID・投稿アカウントが一致しません')


def _check_threads(connection):
    """Check the reply targets (post_threads); a backup made before they existed has none."""
    expected = {'identity', 'thread_key', 'event_id', 'outbox_key', 'created_at', 'recorded_at'}
    if not _table_columns(connection, 'post_threads', expected, ('identity', 'thread_key')):
        return
    for row in connection.execute('SELECT * FROM post_threads'):
        _identity(row['identity'])
        if not isinstance(row['event_id'], str) or re.fullmatch('[0-9a-f]{64}', row['event_id']) is None:
            raise ValueError('保存された返信先のイベントIDが不正です')
        if any(not isinstance(row[name], str) or not row[name] for name in ('thread_key', 'outbox_key')):
            raise ValueError('保存された返信先のキーが不正です')
        for name in ('created_at', 'recorded_at'):
            _finite(row[name], '返信先の日時')


def _table_columns(connection, table, expected, primary):
    """Whether an optional table exists; raise when it is not a table with these columns and key."""
    kind = connection.execute('SELECT type FROM sqlite_master WHERE name = ?', (table,)).fetchone()
    if kind is None:
        return False
    if kind['type'] != 'table':
        raise ValueError('状態DBのテーブル構造が不正です')
    columns = connection.execute(f'PRAGMA table_info({table})').fetchall()
    if not expected.issubset({row['name'] for row in columns}):
        raise ValueError('状態DBに必要な列がありません')
    if tuple(row['name'] for row in sorted(columns, key=lambda row: row['pk']) if row['pk']) != primary:
        raise ValueError('状態DBの主キーが不正です')
    return True


def _check_pairs(value):
    try:
        pairs = json.loads(value)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('保存された海上警報の組が不正です') from error
    if not isinstance(pairs, list) or not all(
        isinstance(pair, list) and len(pair) == 2 and all(type(item) is int for item in pair) for pair in pairs
    ):
        raise ValueError('保存された海上警報の組が不正です')


def _check_marine_volume(row):
    _identity(row['identity'])
    keys = ('stream_key', 'group_key', 'kind1_key')
    if any(not isinstance(row[name], str) or not row[name] for name in keys):
        raise ValueError('保存された海上警報の記録のキーが不正です')
    if type(row['information_type']) is not int or row['kind1'] not in (0, 1):
        raise ValueError('保存された海上警報の記録が不正です')
    _check_pairs(row['pairs'])
    if row['previous_pairs'] is not None:
        _check_pairs(row['previous_pairs'])
    for name in ('issued_at', 'updated_at'):
        _finite(row[name], '海上警報の記録の日時')


def _check_weather_volume(row):
    _identity(row['identity'])
    if any(type(row[name]) is not int for name in ('classification', 'region', 'sub_category', 'state')):
        raise ValueError('保存された気象の記録が不正です')
    if not isinstance(row['kind1_key'], str) or not row['kind1_key']:
        raise ValueError('保存された気象の記録のキーが不正です')
    _finite(row['seen_at'], '気象の記録の日時')


# Each volume table: its columns, primary key and row check.
_VOLUME_SCHEMAS = {
    'marine_volume': (
        'identity stream_key group_key issued_at information_type pairs kind1 previous_pairs kind1_key updated_at',
        ('identity', 'stream_key'),
        _check_marine_volume,
    ),
    'weather_volume': (
        'identity classification region sub_category state seen_at kind1_key',
        ('identity', 'classification', 'region', 'sub_category'),
        _check_weather_volume,
    ),
}


def _check_volumes(connection):
    """Check the volume records; a backup made before they existed has none."""
    for table, (columns, primary, check) in _VOLUME_SCHEMAS.items():
        if _table_columns(connection, table, set(columns.split()), primary):
            for row in connection.execute(f'SELECT * FROM {table}'):
                check(row)


def _count_events(connection, account):
    total = dict.fromkeys(STATES, 0)
    for row in connection.execute('SELECT * FROM events'):
        owner = account(row['identity'])
        _check_event(row)
        owner['counts'][row['state']] += 1
        total[row['state']] += 1
    return total


def _status_updated_at(connection, account):
    """Check every saved status value; return the latest update time, or None."""
    updated_at = None
    for row in connection.execute('SELECT identity, name, value, updated_at FROM status'):
        owner = account(row['identity'])
        if not isinstance(row['name'], str) or not row['name']:
            raise ValueError('保存された状態項目が不正です')
        try:
            json.loads(row['value'], parse_constant=_reject_json_constant)
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError('保存された状態JSONが不正です') from error
        timestamp = _finite(row['updated_at'], '状態更新日時')
        previous = owner['status_updated_at']
        owner['status_updated_at'] = timestamp if previous is None else max(previous, timestamp)
        updated_at = timestamp if updated_at is None else max(updated_at, timestamp)
    return updated_at


def verify_backup(path):
    """Validate a standalone archive; success does not establish relay history freshness."""
    path = Path(path).absolute()
    _check_file(path)
    with read_connection(path, None) as (connection, identity):
        _validate_schema(connection)
        # Collections share this database and must survive a restore too.
        # Imported here, not at the top: the backup worker's --health and the
        # metrics exporter import this module and must stay free of the decoder.
        from shirasu.reports.marine import validate_storage as validate_marine_storage
        from shirasu.reports.nankai import validate_storage as validate_nankai_storage
        from shirasu.reports.typhoon import validate_storage as validate_typhoon_storage

        validate_typhoon_storage(connection)
        validate_marine_storage(connection)
        validate_nankai_storage(connection)
        _check_threads(connection)
        _check_volumes(connection)
        created_at = _created_at(connection)
        identity = _identity(identity)
        accounts: dict[str, dict] = {}

        def account(value):
            value = _identity(value)
            return accounts.setdefault(
                value, {'identity': value, 'counts': dict.fromkeys(STATES, 0), 'status_updated_at': None}
            )

        account(identity)
        total = _count_events(connection, account)
        updated_at = _status_updated_at(connection, account)
        # An archive made before rejected events existed keeps version 1.
        schema_version = connection.execute('PRAGMA user_version').fetchone()[0]
        return {
            'path': str(path),
            'schema_version': schema_version,
            'backup_created_at': created_at,
            'status_updated_at': updated_at,
            'identity': identity,
            'counts': total,
            'accounts': [accounts[key] for key in sorted(accounts)],
            'events_verified': sum(total.values()) - total['corrupt'],
        }


def create_backup(source_path, destination_path):
    """Create a verified archive at a new path without overwriting any file."""
    destination = Path(destination_path).absolute()
    _check_destination(destination)
    source_file = Path(source_path).resolve()
    if destination.resolve() in (source_file, *_sidecars(source_file)):
        raise ValueError('元DBまたはその付随ファイルをバックアップ先には指定できません')
    temporary = None
    try:
        deadline = time.monotonic() + BACKUP_TIMEOUT_SECONDS

        def progress(status, remaining, total):
            if time.monotonic() >= deadline:
                raise TimeoutError('バックアップの待機時間が上限を超えました')

        # Opening and reading this transaction fixes the source snapshot. WAL
        # writers remain free to commit; the source transaction ends immediately
        # after copying, before validation or fsync of the resulting archive.
        with read_connection(source_path, None) as (source, _):
            descriptor, name = tempfile.mkstemp(prefix=f'.{destination.name}.tmp-', dir=destination.parent)
            os.close(descriptor)
            temporary = Path(name)
            with closing(sqlite3.connect(temporary, timeout=5)) as target:
                source.backup(target, pages=256, progress=progress, sleep=0.05)
        with closing(sqlite3.connect(temporary, timeout=5)) as target:
            if target.execute('PRAGMA journal_mode = DELETE').fetchone()[0] != 'delete':
                raise RuntimeError('バックアップを単独ファイルに変換できません')
            target.execute('PRAGMA synchronous = FULL')
            with target:
                target.executemany(
                    """
                    INSERT INTO metadata (name, value) VALUES (?, ?)
                    ON CONFLICT(name) DO UPDATE SET value = excluded.value
                """,
                    [('backup_format_version', BACKUP_FORMAT_VERSION), ('backup_created_at', str(time.time()))],
                )

        summary = verify_backup(temporary)
        with temporary.open('rb') as handle:
            os.fsync(handle.fileno())
        _check_destination(destination)
        # link() atomically refuses an existing name, including a raced symlink.
        # Both files are in the same directory, so this stays on one filesystem.
        os.link(temporary, destination)
        temporary.unlink()
        temporary = None
        descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return dict(summary, path=str(destination))
    finally:
        if temporary is not None:
            for item in [*_sidecars(temporary), temporary]:
                item.unlink(missing_ok=True)
