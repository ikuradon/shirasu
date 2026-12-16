"""Durable delivery state for signed Nostr events.

Only the process owning the receiver should write this database.  An event is
committed before delivery and its signed JSON is never replaced by a duplicate
report, so a retry after a crash uses the same Nostr event ID.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time


SCHEMA_VERSION = 2
DEFAULT_RETRY_MAX_AGE_SECONDS = 3600
DEFAULT_DEDUP_SECONDS = 86400
DEFAULT_MAX_PENDING = 1000
# A failed event is retried until RETRY_MAX_AGE_SECONDS or this many failed
# attempts, whichever comes first, so the FIFO head is never held forever.
# With the backoff the 66th attempt comes 3603 seconds after the first when
# each fails at once, so the default hour ends retries first.  The limit still
# applies when the age limit is disabled (0) or set longer than an hour.
MAX_ATTEMPTS = 66
# Status row counting every expiry; kept out of the receiver's own status so
# its periodic saves cannot overwrite it, and it survives purging.
EXPIRED_TOTAL = 'expired_reports_total'
# How long a root post stays a target of follow-up replies (post_threads), counted from the root.
THREAD_MAX_AGE_SECONDS = 7 * 86400
# How long a record of what went to kind 1 (marine_volume, weather_volume) is compared with.
VOLUME_MAX_AGE_SECONDS = 7 * 86400
# Each volume table and its column holding when its row was last written.
VOLUME_TABLES = {'marine_volume': 'updated_at', 'weather_volume': 'seen_at'}
EVENTS_TABLE = """
    CREATE TABLE IF NOT EXISTS {} (
        identity TEXT NOT NULL,
        key TEXT NOT NULL,
        event_json TEXT NOT NULL,
        event_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'sent', 'expired', 'rejected', 'corrupt')),
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        last_seen REAL NOT NULL,
        next_attempt_at REAL NOT NULL,
        sent_at REAL,
        last_error TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (identity, key)
    )
"""


# The outbox row of a report's NIP-28 channel copy (kind 42) is saved under the
# report's key with this suffix; its kind 1 post keeps the bare key, so records
# saved before channels existed keep deduplicating as they did.
CHANNEL_SUFFIX = ':channel'


def channel_key(key):
    """The outbox key of the channel copy of the post saved under ``key``."""
    return key + CHANNEL_SUFFIX


def post_keys(key):
    """Every outbox key one post can be saved under: its kind 1 event and its channel copy."""
    return (key, channel_key(key))


def check_events(key, events):
    """Validate the signed events of one post: (row key, event JSON, event ID) for each, in sending order."""
    events = tuple(events)
    if not isinstance(key, str) or not key or not events:
        raise ValueError('A key and at least one signed event are required')
    keys = []
    for event in events:
        if not (
            isinstance(event, tuple)
            and len(event) == 3
            and all(isinstance(value, str) and value for value in event)
            and event[0] in post_keys(key)
        ):
            raise ValueError("Each event needs the post's key or its channel key, its JSON and its ID")
        keys.append(event[0])
    if len(set(keys)) != len(keys):
        raise ValueError('A post has at most one event under each key')
    return events


@dataclass(frozen=True)
class ThreadRoot:
    """The top-level kind 1 post a follow-up replies to, as post_threads holds it."""

    event_id: str
    outbox_key: str
    created_at: float


@dataclass(frozen=True)
class MarineState:
    """A stream's row of marine_volume: the newest issuance posted and the one before it."""

    stream_key: str
    group_key: str
    issued_at: float
    information_type: int
    # The (warning, region) pairs the issuance's posts listed.
    pairs: tuple[tuple[int, int], ...]
    # Whether its first round went to kind 1.
    kind1: bool
    previous_pairs: tuple[tuple[int, int], ...] | None = None


@dataclass(frozen=True)
class WeatherSeen:
    """A row of weather_volume: the state one (region, sub-category) was last posted with, and when."""

    state: int
    seen_at: float


@dataclass(frozen=True)
class VolumeRecord:
    """What one post writes to the volume tables when its events are saved.

    ``marine`` replaces its stream's row; ``cancelled_stream`` deletes one.
    ``weather_areas`` are written with ``weather_state`` under
    ``classification``, or deleted when the state is None (a cancellation).
    """

    marine: MarineState | None = None
    cancelled_stream: str | None = None
    classification: int = 0
    weather_areas: tuple[tuple[int, int], ...] = ()
    weather_state: int | None = None


@dataclass(frozen=True)
class PostThread:
    """What one post records in post_threads when its kind 1 event is saved.

    ``keys`` are all written, replacing what they held: the caller decides before
    signing which keys the post takes, so saving it makes no lookup that could
    fail. ``root`` is the post this one replies to: a reply records that root's
    values, never its own.
    """

    keys: tuple[str, ...] = ()
    root: ThreadRoot | None = None


def report_key(report):
    """Deduplication key matching decoder equality, independent of receipt time or satellite PRN."""
    prefix = f'{report.message_type}:{type(report).__name__}:'.encode()
    return hashlib.sha256(prefix + bytes(report.raw)).hexdigest()


def _timestamp(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('A finite timestamp is required')
    return value


def _snapshot(connection, identity, now):
    counts = {'pending': 0, 'sent': 0, 'expired': 0}
    for row in connection.execute(
        'SELECT state, COUNT(*) AS total FROM events WHERE identity = ? GROUP BY state',
        (identity,),
    ):
        counts[row['state']] = row['total']
    # Of those, the channel copies (kind 42), so a failing destination can be told apart.
    channel_counts = dict.fromkeys(('pending', 'expired', 'rejected'), 0)
    for row in connection.execute(
        f"""SELECT state, COUNT(*) AS total FROM events
            WHERE identity = ? AND key LIKE '%{CHANNEL_SUFFIX}' GROUP BY state""",
        (identity,),
    ):
        if row['state'] in channel_counts:
            channel_counts[row['state']] = row['total']
    pending = connection.execute(
        """SELECT created_at, next_attempt_at, attempts
           FROM events WHERE identity = ? AND state = 'pending'
           ORDER BY created_at, rowid LIMIT 1""",
        (identity,),
    ).fetchone()
    status = {}
    updated = {}
    expired_total = 0
    for row in connection.execute(
        'SELECT name, value, updated_at FROM status WHERE identity = ?',
        (identity,),
    ):
        if row['name'] == EXPIRED_TOTAL:
            expired_total = json.loads(row['value'])
            continue
        status[row['name']] = json.loads(row['value'])
        updated[row['name']] = row['updated_at']
    oldest = pending['created_at'] if pending is not None else None
    return {
        'identity': identity,
        'counts': counts,
        'channel_counts': channel_counts,
        'oldest_pending_at': oldest,
        'oldest_pending_age_seconds': None if oldest is None else max(0.0, now - oldest),
        'next_attempt_at': pending['next_attempt_at'] if pending is not None else None,
        # Age of the FIFO head while its delivery is being retried; later reports wait behind it.
        'retrying_head_age_seconds': max(0.0, now - oldest) if pending is not None and pending['attempts'] else 0,
        'expired_total': expired_total,
        'status': status,
        'status_updated_at': updated,
    }


@contextmanager
def read_connection(path, identity):
    """Open one read-only snapshot shared by all queries in an inspection."""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA query_only = ON')
        # Keep counts and rows from the same snapshot while the daemon writes.
        connection.execute('BEGIN')
        # Version 1 differs only by not allowing rejected events.
        if connection.execute('PRAGMA user_version').fetchone()[0] not in (1, SCHEMA_VERSION):
            raise RuntimeError('Unsupported outbox database version')
        if identity is None:
            row = connection.execute(
                "SELECT value FROM metadata WHERE name = 'current_identity'",
            ).fetchone()
            if row is None:
                raise RuntimeError('Outbox identity has not been initialized')
            identity = row['value']
        yield connection, identity
    finally:
        connection.close()


def read_status(path, now=None, identity=None):
    """Read saved state without creating a database or changing any records."""
    now = _timestamp(time.time() if now is None else now)
    with read_connection(path, identity) as (connection, identity):
        return _snapshot(connection, identity, now)


def read_history(path, *, state=None, limit=20, identity=None):
    """Inspect stored delivery records without expiring, purging or retrying them.

    total is the filtered count before limiting. Newest received records appear
    first, with reverse insertion order breaking ties in receipt timestamps.
    """
    if state not in (None, 'pending', 'sent', 'expired', 'rejected', 'corrupt'):
        raise ValueError('state must be pending, sent, expired, rejected, corrupt, or None')
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise ValueError('limit must be an integer between 1 and 1000')
    with read_connection(path, identity) as (connection, identity):
        condition = 'identity = ?'
        parameters = [identity]
        if state is not None:
            condition += ' AND state = ?'
            parameters.append(state)
        total = connection.execute(
            f'SELECT COUNT(*) FROM events WHERE {condition}',
            parameters,
        ).fetchone()[0]
        rows = connection.execute(
            f"""
            SELECT key, event_id, event_json, state, attempts, created_at,
                   last_seen, next_attempt_at, sent_at, last_error
            FROM events WHERE {condition}
            ORDER BY created_at DESC, rowid DESC LIMIT ?
        """,
            [*parameters, limit],
        )
        return {'identity': identity, 'total': total, 'events': [dict(row) for row in rows]}


def event_id_prefix(value):
    """Validate a complete event ID or the prefix displayed by history."""
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-fA-F]{12,64}', value) is None:
        raise ValueError('イベントIDは12〜64文字の16進数で指定してください')
    return value.lower()


def read_event(path, event_id, *, identity=None):
    """Read one saved event without changing delivery or retention state."""
    prefix = event_id_prefix(event_id)
    with read_connection(path, identity) as (connection, identity):
        # Prefixes are validated as hexadecimal, so LIKE has no caller-supplied
        # wildcard characters. A full ID always uses an exact comparison.
        comparison = 'event_id = ?' if len(prefix) == 64 else 'event_id LIKE ?'
        value = prefix if len(prefix) == 64 else prefix + '%'
        rows = connection.execute(
            f"""
            SELECT key, event_id, event_json, state, attempts, created_at,
                   last_seen, next_attempt_at, sent_at, last_error
            FROM events WHERE identity = ? AND {comparison} LIMIT 2
        """,
            (identity, value),
        ).fetchall()
        if not rows:
            raise ValueError('指定したイベントIDに一致する保存済みの記録がありません')
        if len(rows) != 1:
            raise ValueError('イベントIDが複数の記録に一致します。より長いIDまたは完全なイベントIDを指定してください')
        return {'identity': identity, 'event': dict(rows[0])}


class Outbox:
    def __init__(
        self,
        path,
        identity,
        dedup_seconds=DEFAULT_DEDUP_SECONDS,
        max_age_seconds=DEFAULT_RETRY_MAX_AGE_SECONDS,
        max_pending=DEFAULT_MAX_PENDING,
    ):
        if not isinstance(identity, str) or not identity:
            raise ValueError('An identity is required')
        self.identity = identity
        self.dedup_seconds = _timestamp(dedup_seconds)
        self.max_age_seconds = _timestamp(max_age_seconds)
        if self.dedup_seconds <= 0 or self.max_age_seconds < 0:
            raise ValueError('dedup_seconds must be positive and max_age_seconds nonnegative')
        if not isinstance(max_pending, int) or isinstance(max_pending, bool) or max_pending <= 0:
            raise ValueError('max_pending must be a positive integer')
        self.max_pending = max_pending
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=5)
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute('PRAGMA busy_timeout = 5000')
            version = self.connection.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, SCHEMA_VERSION):
                raise RuntimeError('Unsupported outbox database version')
            self.connection.execute('PRAGMA journal_mode = WAL')
            self.connection.execute('PRAGMA synchronous = FULL')
            with self.connection:
                self.connection.execute('BEGIN')
                if version == 1:
                    # SQLite cannot change a CHECK constraint in place.
                    self.connection.execute(EVENTS_TABLE.format('events_v2'))
                    self.connection.execute('INSERT INTO events_v2 SELECT * FROM events ORDER BY rowid')
                    self.connection.execute('DROP TABLE events')
                    self.connection.execute('ALTER TABLE events_v2 RENAME TO events')
                self.connection.execute(EVENTS_TABLE.format('events'))
                self.connection.execute("""
                    CREATE INDEX IF NOT EXISTS events_due
                    ON events (identity, state, next_attempt_at, created_at)
                """)
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS status (
                        identity TEXT NOT NULL,
                        name TEXT NOT NULL,
                        value TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (identity, name)
                    )
                """)
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS metadata (
                        name TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
                # An added table, not a schema version change: an older receiver ignores it.
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS post_threads (
                        identity TEXT NOT NULL,
                        thread_key TEXT NOT NULL,
                        event_id TEXT NOT NULL,
                        outbox_key TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        recorded_at REAL NOT NULL,
                        PRIMARY KEY (identity, thread_key)
                    )
                """)
                # What went to kind 1, to send repeats to the channel only (added tables, like post_threads).
                # kind1_key is the outbox row that last put the content on kind 1: if it fails, the row goes.
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS marine_volume (
                        identity TEXT NOT NULL,
                        stream_key TEXT NOT NULL,
                        group_key TEXT NOT NULL,
                        issued_at REAL NOT NULL,
                        information_type INTEGER NOT NULL,
                        pairs TEXT NOT NULL,
                        kind1 INTEGER NOT NULL,
                        previous_pairs TEXT,
                        kind1_key TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (identity, stream_key)
                    )
                """)
                self.connection.execute("""
                    CREATE TABLE IF NOT EXISTS weather_volume (
                        identity TEXT NOT NULL,
                        classification INTEGER NOT NULL,
                        region INTEGER NOT NULL,
                        sub_category INTEGER NOT NULL,
                        state INTEGER NOT NULL,
                        seen_at REAL NOT NULL,
                        kind1_key TEXT NOT NULL,
                        PRIMARY KEY (identity, classification, region, sub_category)
                    )
                """)
                self.connection.execute(
                    """
                    INSERT INTO metadata (name, value) VALUES ('current_identity', ?)
                    ON CONFLICT(name) DO UPDATE SET value = excluded.value
                """,
                    (identity,),
                )
                self.connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        except BaseException:
            self.connection.close()
            raise

    def _count_expired(self, count, now):
        if count:
            self.connection.execute(
                """
                INSERT INTO status (identity, name, value, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(identity, name) DO UPDATE
                SET value = CAST(value AS INTEGER) + excluded.value, updated_at = excluded.updated_at
            """,
                (self.identity, EXPIRED_TOTAL, count, now),
            )

    # Contract of the *_in_transaction methods: the caller owns the transaction
    # on this same connection and commits or rolls back, normally with
    # ``with outbox.connection:``. The methods issue no BEGIN, COMMIT or
    # ROLLBACK. Python's sqlite3 opens an implicit transaction on the first
    # write, so a call outside such a block leaves its write uncommitted until
    # someone else commits. The collectors (reports.nankai, reports.typhoon, reports.marine)
    # share this connection and use them to save a collection and its event
    # atomically: an exception in the caller's block discards both.
    def maintain_in_transaction(self, now):
        """In the caller's transaction, expire old pending events and purge old records."""
        expired = 0
        if self.max_age_seconds:
            for table, column in (('post_threads', 'outbox_key'), *((name, 'kind1_key') for name in VOLUME_TABLES)):
                self.connection.execute(
                    f"""
                    DELETE FROM {table} WHERE identity = ? AND {column} IN (
                        SELECT key FROM events WHERE identity = ? AND state = 'pending' AND created_at <= ?)
                """,
                    (self.identity, self.identity, now - self.max_age_seconds),
                )
            expired = self.connection.execute(
                """
                UPDATE events SET state = 'expired'
                WHERE identity = ? AND state = 'pending' AND created_at <= ?
            """,
                (self.identity, now - self.max_age_seconds),
            ).rowcount
            self._count_expired(expired, now)
        purged = self.connection.execute(
            """
            DELETE FROM events
            WHERE identity = ? AND state != 'pending' AND last_seen <= ?
        """,
            (self.identity, now - self.dedup_seconds),
        ).rowcount
        self.connection.execute(
            'DELETE FROM post_threads WHERE identity = ? AND created_at < ?',
            (self.identity, now - THREAD_MAX_AGE_SECONDS),
        )
        for table, column in VOLUME_TABLES.items():
            self.connection.execute(
                f'DELETE FROM {table} WHERE identity = ? AND {column} < ?',
                (self.identity, now - VOLUME_MAX_AGE_SECONDS),
            )
        return {'expired': expired, 'purged': purged}

    def maintain(self, now):
        """Expire old pending events and remove inactive deduplication records."""
        now = _timestamp(now)
        with self.connection:
            return self.maintain_in_transaction(now)

    def enqueue(self, key, event_json, event_id, now):
        """Save a signed event, or refresh a duplicate without replacing its ID."""
        if not all(isinstance(value, str) and value for value in (key, event_json, event_id)):
            raise ValueError('key, event_json and event_id must be nonempty strings')
        return self.enqueue_events(key, ((key, event_json, event_id),), now)

    def enqueue_events(self, key, events, now, thread=None, volume=None):
        """Save the signed events of one post (see check_events), or refresh a duplicate.

        A report is a duplicate when any event of it is saved, under either key:
        none of its events is saved again. All of them are saved, or none when
        the report does not fit: capacity counts reports, not events (pending_count).
        ``thread`` (PostThread) and ``volume`` (VolumeRecord) are recorded only when
        the events are saved.
        """
        now = _timestamp(now)
        events = check_events(key, events)
        with self.connection:
            self.maintain_in_transaction(now)
            if self.refresh_in_transaction(key, now):
                return 'duplicate'
            if self.pending_count() >= self.max_pending:
                return 'full'
            self.insert_events_in_transaction(events, now, thread, volume)
            return 'queued'

    def refresh_in_transaction(self, key, now):
        """In the caller's transaction, extend the dedup window of a saved post; return whether one exists.

        A post is its kind 1 event, its channel copy, or both (post_keys).
        """
        return self.connection.execute(
            """
            UPDATE events SET last_seen = MAX(last_seen, ?)
            WHERE identity = ? AND key IN (?, ?)
        """,
            (now, self.identity, *post_keys(key)),
        ).rowcount

    def has_event(self, key):
        """Whether an event of the post saved under this key (post_keys) is saved, in any state."""
        return (
            self.connection.execute(
                """
            SELECT 1 FROM events WHERE identity = ? AND key IN (?, ?)
        """,
                (self.identity, *post_keys(key)),
            ).fetchone()
            is not None
        )

    def insert_in_transaction(self, key, event_json, event_id, now):
        """In the caller's transaction, save a new pending event without a capacity check."""
        self.connection.execute(
            """
            INSERT INTO events
                (identity, key, event_json, event_id, state,
                 created_at, last_seen, next_attempt_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
        """,
            (self.identity, key, event_json, event_id, now, now, now),
        )

    def insert_events_in_transaction(self, events, now, thread=None, volume=None):
        """In the caller's transaction, save the checked events of one post in sending order.

        ``thread`` is recorded with the post's kind 1 event; a channel-only post
        records no thread. ``volume`` is recorded whatever the destination, keeping
        the kind 1 row a record names when this post has none.
        """
        kind1_key = None
        for key, event_json, event_id in events:
            self.insert_in_transaction(key, event_json, event_id, now)
            if not key.endswith(CHANNEL_SUFFIX):
                kind1_key = key
                if thread is not None:
                    self._record_thread(thread, ThreadRoot(event_id, key, now), now)
        if volume is not None:
            self._record_volume(volume, kind1_key, now)

    def _record_volume(self, volume, kind1_key, now):
        if volume.cancelled_stream is not None:
            self.connection.execute(
                'DELETE FROM marine_volume WHERE identity = ? AND stream_key = ?',
                (self.identity, volume.cancelled_stream),
            )
        if volume.marine is not None:
            self._record_marine(volume.marine, kind1_key, now)
        for region, sub_category in volume.weather_areas:
            area = (self.identity, volume.classification, region, sub_category)
            where = 'WHERE identity = ? AND classification = ? AND region = ? AND sub_category = ?'
            if volume.weather_state is None:
                self.connection.execute(f'DELETE FROM weather_volume {where}', area)
            elif kind1_key is None:
                self.connection.execute(
                    f'UPDATE weather_volume SET state = ?, seen_at = ? {where}', (volume.weather_state, now, *area)
                )
            else:
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO weather_volume
                        (identity, classification, region, sub_category, state, seen_at, kind1_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                    (*area, volume.weather_state, now, kind1_key),
                )

    def _record_marine(self, marine, kind1_key, now):
        values = (
            marine.group_key,
            marine.issued_at,
            marine.information_type,
            json.dumps(marine.pairs, separators=(',', ':')),
            int(marine.kind1),
            None if marine.previous_pairs is None else json.dumps(marine.previous_pairs, separators=(',', ':')),
            now,
        )
        if kind1_key is None:
            self.connection.execute(
                """
                UPDATE marine_volume SET group_key = ?, issued_at = ?, information_type = ?, pairs = ?, kind1 = ?,
                    previous_pairs = ?, updated_at = ?
                WHERE identity = ? AND stream_key = ?
            """,
                (*values, self.identity, marine.stream_key),
            )
        else:
            self.connection.execute(
                """
                INSERT OR REPLACE INTO marine_volume (group_key, issued_at, information_type, pairs, kind1,
                    previous_pairs, updated_at, identity, stream_key, kind1_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (*values, self.identity, marine.stream_key, kind1_key),
            )

    def marine_state(self, stream_key, now):
        """The stream's usable MarineState, or None (none, too old, or its kind 1 post failed)."""
        row = self._volume_row('marine_volume', 'updated_at', 't.stream_key = ?', (stream_key,), now)
        if row is None:
            return None

        def pairs(text):
            return tuple((code, region) for code, region in json.loads(text))

        return MarineState(
            stream_key,
            row['group_key'],
            row['issued_at'],
            row['information_type'],
            pairs(row['pairs']),
            bool(row['kind1']),
            None if row['previous_pairs'] is None else pairs(row['previous_pairs']),
        )

    def weather_seen(self, classification, region, sub_category, now):
        """The usable WeatherSeen of one area, or None (see marine_state)."""
        row = self._volume_row(
            'weather_volume',
            'seen_at',
            't.classification = ? AND t.region = ? AND t.sub_category = ?',
            (classification, region, sub_category),
            now,
        )
        return None if row is None else WeatherSeen(row['state'], row['seen_at'])

    def clear_volumes(self):
        """Delete every volume record, so that routing switched on again starts from none."""
        with self.connection:
            for table in VOLUME_TABLES:
                self.connection.execute(f'DELETE FROM {table}')

    def _volume_row(self, table, column, condition, parameters, now):
        row = self.connection.execute(
            f"""
            SELECT t.*, e.state AS saved_state, e.created_at AS saved_at
            FROM {table} AS t LEFT JOIN events AS e ON e.identity = t.identity AND e.key = t.kind1_key
            WHERE t.identity = ? AND {condition}
        """,
            (self.identity, *parameters),
        ).fetchone()
        if (
            row is None
            or row[column] < now - VOLUME_MAX_AGE_SECONDS
            or not self._delivering(row['saved_state'], row['saved_at'], now)
        ):
            return None
        return row

    def _delivering(self, state, saved_at, now):
        """Whether a saved kind 1 row is, or may still get, delivered; None is a row already purged."""
        if state == 'pending':
            return not self.max_age_seconds or saved_at > now - self.max_age_seconds
        return state in (None, 'sent')

    def _record_thread(self, thread, own, now):
        root = thread.root or own
        for thread_key in thread.keys:
            self.connection.execute(
                """
                INSERT OR REPLACE INTO post_threads
                    (identity, thread_key, event_id, outbox_key, created_at, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                (self.identity, thread_key, root.event_id, root.outbox_key, root.created_at, now),
            )

    def thread_root(self, keys, now):
        """The root of the newest post recorded under ``keys``, or None unless every one has a usable root.

        "Newest" is the time a key was recorded (recorded_at), which for a reply is
        later than its root; the root's own time (created_at) only limits its age.

        A root is usable for THREAD_MAX_AGE_SECONDS while its saved event is sent
        or still within its retry deadline; once the dedup window has purged the
        event, the record itself is trusted (a failed root's record is deleted).
        """
        newest = None
        newest_at = -math.inf
        for thread_key in keys:
            row = self.connection.execute(
                """
                SELECT t.event_id, t.outbox_key, t.created_at, t.recorded_at, e.state, e.created_at AS saved_at
                FROM post_threads AS t LEFT JOIN events AS e
                    ON e.identity = t.identity AND e.key = t.outbox_key AND e.event_id = t.event_id
                WHERE t.identity = ? AND t.thread_key = ?
            """,
                (self.identity, thread_key),
            ).fetchone()
            if row is None or row['created_at'] < now - THREAD_MAX_AGE_SECONDS:
                return None
            if not self._delivering(row['state'], row['saved_at'], now):
                return None
            if row['recorded_at'] > newest_at:
                newest_at = row['recorded_at']
                newest = ThreadRoot(row['event_id'], row['outbox_key'], row['created_at'])
        return newest

    def _forget_post(self, key):
        """Drop the records that point at the event saved under ``key``: it did not reach kind 1.

        It is no target of replies, and what it showed counts as not posted.
        """
        self.connection.execute('DELETE FROM post_threads WHERE identity = ? AND outbox_key = ?', (self.identity, key))
        for table in VOLUME_TABLES:
            self.connection.execute(f'DELETE FROM {table} WHERE identity = ? AND kind1_key = ?', (self.identity, key))

    def save_in_transaction(self, key, events, now):
        """In the caller's transaction, save the events of a post that replaces a buffered report.

        No capacity check: the buffered report already counted towards it, and its
        post takes its place (pending_count counts a post once, whatever its events).
        """
        events = check_events(key, events)
        if not self.refresh_in_transaction(key, now):
            self.insert_events_in_transaction(events, now)

    def pending_count(self):
        """Capacity used by pending posts and unfinished page/point batches.

        A post counts once while any of its events (post_keys) is pending, so a
        report fits whether it becomes one event or two, and a summary needs no
        more room than the reports it replaces.
        """
        pending = self.connection.execute(
            f"""
            SELECT COUNT(DISTINCT CASE WHEN key LIKE '%{CHANNEL_SUFFIX}'
                                       THEN substr(key, 1, length(key) - {len(CHANNEL_SUFFIX)}) ELSE key END)
            FROM events WHERE identity = ? AND state = 'pending'
        """,
            (self.identity,),
        ).fetchone()[0]
        for table in ('typhoon_reports', 'nankai_reports', 'marine_reports'):
            if self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone():
                pending += self.connection.execute(
                    f"""
                    SELECT COUNT(*) FROM {table} WHERE identity = ? AND state = 'pending'
                """,
                    (self.identity,),
                ).fetchone()[0]
        return pending

    def pending_without_channel_copy(self):
        """Pending kind 1 events saved without a channel copy (before the channel was set), oldest first."""
        return [
            dict(row)
            for row in self.connection.execute(
                f"""
                SELECT * FROM events AS post
                WHERE identity = ? AND state = 'pending' AND key NOT LIKE '%{CHANNEL_SUFFIX}'
                  AND NOT EXISTS (SELECT 1 FROM events AS copy
                                  WHERE copy.identity = post.identity AND copy.key = post.key || '{CHANNEL_SUFFIX}')
                ORDER BY created_at, rowid
            """,
                (self.identity,),
            )
        ]

    def add_channel_copy(self, key, event_json, event_id, *, replace):
        """Give a pending kind 1 event saved before the channel was set its channel copy.

        The copy keeps the event's place in the FIFO and its retry deadline
        (created_at). With ``replace`` (a test or training post, which no longer
        goes to kind 1) the kind 1 event is replaced by the copy before it is
        ever acknowledged; otherwise the copy is added after it. Returns whether
        the event was still pending.
        """
        if not all(isinstance(value, str) and value for value in (key, event_json, event_id)):
            raise ValueError('key, event_json and event_id must be nonempty strings')
        with self.connection:
            if replace:
                if self.connection.execute(
                    "SELECT 1 FROM events WHERE identity = ? AND key = ? AND state = 'pending'", (self.identity, key)
                ).fetchone():
                    self._forget_post(key)
                return bool(
                    self.connection.execute(
                        """
                    UPDATE events SET key = ?, event_json = ?, event_id = ?, attempts = 0, last_error = '',
                                      next_attempt_at = created_at
                    WHERE identity = ? AND key = ? AND state = 'pending'
                """,
                        (channel_key(key), event_json, event_id, self.identity, key),
                    ).rowcount
                )
            return bool(
                self.connection.execute(
                    """
                INSERT INTO events (identity, key, event_json, event_id, state, created_at, last_seen, next_attempt_at)
                SELECT identity, ?, ?, ?, 'pending', created_at, last_seen, created_at
                FROM events WHERE identity = ? AND key = ? AND state = 'pending'
            """,
                    (channel_key(key), event_json, event_id, self.identity, key),
                ).rowcount
            )

    def next_due(self, now):
        """Return the FIFO head only when due, so updates never overtake warnings."""
        now = _timestamp(now)
        with self.connection:
            self.maintain_in_transaction(now)
            row = self.connection.execute(
                """
                SELECT * FROM events
                WHERE identity = ? AND state = 'pending'
                ORDER BY created_at, rowid LIMIT 1
            """,
                (self.identity,),
            ).fetchone()
            return dict(row) if row is not None and row['next_attempt_at'] <= now else None

    def mark_sent(self, key, now):
        """Record an ACK and keep its deduplication record for another window.

        ACKs arriving just after the retry deadline still count as successful.
        Refreshing retention also protects events sent after a long outage when
        the delivery deadline has explicitly been disabled.
        """
        now = _timestamp(now)
        with self.connection:
            self.connection.execute(
                """
                UPDATE events SET state = 'sent', sent_at = ?,
                                  last_seen = MAX(last_seen, ?), last_error = ''
                WHERE identity = ? AND key = ? AND state != 'sent'
            """,
                (now, now, self.identity, key),
            )

    def mark_failed(self, key, error, now, retry_delay):
        """Keep the signed event and schedule another attempt after a failure.

        attempts counts failed delivery attempts; acknowledging a delivery does
        not increment it.  It is never reset by receipt of a duplicate report.
        """
        now = _timestamp(now)
        retry_delay = _timestamp(retry_delay)
        if retry_delay < 0:
            raise ValueError('retry_delay must be nonnegative')
        with self.connection:
            updated = self.connection.execute(
                """
                UPDATE events
                SET attempts = attempts + 1, last_error = ?, next_attempt_at = ?,
                    state = CASE WHEN (? > 0 AND created_at <= ?) OR attempts + 1 >= ?
                                 THEN 'expired' ELSE state END
                WHERE identity = ? AND key = ? AND state = 'pending'
            """,
                (
                    str(error)[:1000],
                    now + retry_delay,
                    self.max_age_seconds,
                    now - self.max_age_seconds,
                    MAX_ATTEMPTS,
                    self.identity,
                    key,
                ),
            ).rowcount
            if (
                updated
                and self.connection.execute(
                    'SELECT state FROM events WHERE identity = ? AND key = ?', (self.identity, key)
                ).fetchone()['state']
                == 'expired'
            ):
                self._count_expired(1, now)
                self._forget_post(key)

    def mark_rejected(self, key, error, now):
        """Take an event every relay refused for good out of the FIFO.

        It stays stored like a sent event, so receiving the report again within
        the deduplication window does not queue it a second time.
        """
        now = _timestamp(now)
        with self.connection:
            if self.connection.execute(
                """
                UPDATE events SET state = 'rejected', attempts = attempts + 1, last_error = ?,
                                  last_seen = MAX(last_seen, ?)
                WHERE identity = ? AND key = ? AND state = 'pending'
            """,
                (str(error)[:1000], now, self.identity, key),
            ).rowcount:
                self._forget_post(key)

    def mark_corrupt(self, key, now):
        """Quarantine a saved event whose JSON, ID, signature or author is damaged.

        It can never be sent. Backups skip its signature check, and its key
        still suppresses the report within the deduplication window.
        """
        now = _timestamp(now)
        with self.connection:
            if self.connection.execute(
                """
                UPDATE events SET state = 'corrupt', last_error = 'Invalid signed event in outbox',
                                  last_seen = MAX(last_seen, ?)
                WHERE identity = ? AND key = ? AND state = 'pending'
            """,
                (now, self.identity, key),
            ).rowcount:
                self._forget_post(key)

    def set_status(self, name, value, now):
        self.set_status_many({name: value}, now)

    def set_status_many(self, values, now):
        """Save several status values in one transaction: all of them or, on error, none."""
        now = _timestamp(now)
        rows = []
        for name, value in values.items():
            if not isinstance(name, str) or not name:
                raise ValueError('A status name is required')
            rows.append((self.identity, name, json.dumps(value, ensure_ascii=False, allow_nan=False), now))
        with self.connection:
            self.connection.executemany(
                """
                INSERT INTO status (identity, name, value, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(identity, name) DO UPDATE
                SET value = excluded.value, updated_at = excluded.updated_at
            """,
                rows,
            )

    def snapshot(self, now):
        # Only this connection writes the database, so queries cannot interleave
        # with another writer in the daemon.  read_status uses a read transaction.
        return _snapshot(self.connection, self.identity, _timestamp(now))

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
