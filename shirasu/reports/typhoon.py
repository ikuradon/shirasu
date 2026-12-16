"""Durable, bounded collection of the separate points in a typhoon report.

The collector shares the outbox transaction and backup. It does not publish or
render anything. Only a completed, already-signed summary enters the outbox.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import re
from typing import NamedTuple

import azarashi
from azarashi.reports.dcr import Typhoon

from shirasu.common import DEFAULT_COLLECTION_WAIT_SECONDS, JST, finite_timestamp
from shirasu.outbox import check_events, report_key
from shirasu.reports.publication import post_message
from shirasu.reports.tags import report_hashtags


# Version 2 adds the failed group state; version 1 tables are rebuilt on open.
SCHEMA_VERSION = '2'
MAX_BATCH_REPORTS = 32
GROUP_STATES = ('active', 'superseded', 'cancelled', 'failed')
GROUPS_TABLE = """
    CREATE TABLE IF NOT EXISTS {} (
        identity TEXT NOT NULL,
        group_key TEXT NOT NULL,
        storm_key TEXT NOT NULL,
        issued_at REAL NOT NULL,
        information_type INTEGER NOT NULL,
        first_at REAL NOT NULL,
        deadline REAL,
        last_seen REAL NOT NULL,
        batches INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK(state IN ('active','superseded','cancelled','failed')),
        PRIMARY KEY(identity, group_key)
    )
"""
REPORT_STATES = ('pending', 'done', 'superseded', 'expired')


def _aware(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('A timezone-aware report time is required')
    return value.astimezone(UTC)


def _group_key(storm, issued, information):
    context = [storm, issued.isoformat(), information]
    return hashlib.sha256(json.dumps(context, separators=(',', ':')).encode()).hexdigest()


class PointMetadata(NamedTuple):
    group_key: str
    storm: str
    issued_at: float
    information: int
    slot: str
    received_ms: int


def _metadata(report):
    if not isinstance(report, Typhoon):
        raise ValueError('Not a typhoon report')
    number = report.typhoon_number_raw
    classification = report.report_classification_no
    information = report.information_type_no
    if number not in range(1, 100) or classification not in (1, 2, 3, 7) or information not in (0, 1, 2):
        raise ValueError('Unknown typhoon metadata')
    issued = _aware(report.report_time)
    received = _aware(report.timestamp)
    if information != 2:
        target = _aware(report.reference_time)
        if report.reference_time_type_raw not in (1, 2, 3):
            raise ValueError('Unknown typhoon target time type')
        slot = f'{target.isoformat()}:{report.reference_time_type_raw}'
    else:
        slot = 'cancelled'
    # Issued time includes the year. The storm key deliberately spans Dec/Jan,
    # so a cancellation can suppress a still-buffered previous-year report.
    storm = f'{number}:{classification}'
    group = _group_key(storm, issued, information)
    return PointMetadata(group, storm, issued.timestamp(), information, slot, round(received.timestamp() * 1000))


@dataclass(frozen=True)
class TyphoonBatch:
    key: str
    group_key: str
    report_keys: tuple[str, ...]
    entries: tuple[tuple[str, int], ...]
    update: bool
    created_at: float
    deadline: float

    @property
    def reports(self):
        # Decoded on use: a saved point the decoder no longer accepts fails
        # only this summary, which the caller can then post point by point.
        return tuple(
            azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC)) for nmea, ms in self.entries
        )


class TyphoonCollector:
    def __init__(self, outbox, wait_seconds=DEFAULT_COLLECTION_WAIT_SECONDS, *, collect=True):
        self.outbox = outbox
        self.connection = outbox.connection
        self.identity = outbox.identity
        self.collect = bool(collect)
        self.wait_seconds = finite_timestamp(wait_seconds)
        if not 0 < self.wait_seconds <= 300:
            raise ValueError('Typhoon collection wait must be in (0, 300] seconds')
        if self.collect and outbox.max_age_seconds and self.wait_seconds >= outbox.max_age_seconds:
            raise ValueError('Typhoon collection wait must be shorter than the delivery retry age')
        with self.connection:
            self.connection.execute('BEGIN')
            version = self.connection.execute(
                "SELECT value FROM metadata WHERE name = 'typhoon_schema_version'",
            ).fetchone()
            if version is not None and version['value'] not in ('1', SCHEMA_VERSION):
                raise RuntimeError('Unsupported typhoon collection schema version')
            if version is not None and version['value'] == '1':
                # SQLite cannot change a CHECK constraint in place.
                self.connection.execute(GROUPS_TABLE.format('typhoon_groups_v2'))
                self.connection.execute('INSERT INTO typhoon_groups_v2 SELECT * FROM typhoon_groups ORDER BY rowid')
                self.connection.execute('DROP TABLE typhoon_groups')
                self.connection.execute('ALTER TABLE typhoon_groups_v2 RENAME TO typhoon_groups')
                self.connection.execute(
                    "UPDATE metadata SET value = ? WHERE name = 'typhoon_schema_version'", (SCHEMA_VERSION,)
                )
            self.connection.execute(GROUPS_TABLE.format('typhoon_groups'))
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS typhoon_reports (
                    identity TEXT NOT NULL,
                    report_key TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    slot_key TEXT NOT NULL,
                    nmea TEXT NOT NULL,
                    received_ms INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','done','superseded','expired')),
                    PRIMARY KEY(identity, report_key)
                )
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS typhoon_reports_group
                ON typhoon_reports(identity, group_key, state)
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS typhoon_groups_storm
                ON typhoon_groups(identity, storm_key, issued_at)
            """)
            self.connection.execute(
                """
                INSERT OR IGNORE INTO metadata(name,value) VALUES ('typhoon_schema_version', ?)
            """,
                (SCHEMA_VERSION,),
            )

    def _maintain(self, now):
        if self.outbox.max_age_seconds:
            self.connection.execute(
                """
                UPDATE typhoon_reports SET state = 'expired'
                WHERE identity = ? AND state = 'pending' AND created_at <= ?
            """,
                (self.identity, now - self.outbox.max_age_seconds),
            )
        self.connection.execute(
            """
            UPDATE typhoon_groups SET deadline = NULL
            WHERE identity = ? AND deadline IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM typhoon_reports r WHERE r.identity = typhoon_groups.identity
                AND r.group_key = typhoon_groups.group_key AND r.state = 'pending'
            )
        """,
            (self.identity,),
        )
        self.connection.execute(
            """
            DELETE FROM typhoon_reports WHERE identity = ? AND state != 'pending' AND last_seen <= ?
        """,
            (self.identity, now - self.outbox.dedup_seconds),
        )
        self.connection.execute(
            """
            DELETE FROM typhoon_groups WHERE identity = ? AND last_seen <= ? AND NOT EXISTS (
                SELECT 1 FROM typhoon_reports r WHERE r.identity = typhoon_groups.identity
                AND r.group_key = typhoon_groups.group_key
            )
        """,
            (self.identity, now - self.outbox.dedup_seconds),
        )

    def maintain(self, now):
        with self.connection:
            self._maintain(finite_timestamp(now))

    def pending_count(self):
        return self.connection.execute(
            """
            SELECT COUNT(*) FROM typhoon_reports WHERE identity = ? AND state = 'pending'
        """,
            (self.identity,),
        ).fetchone()[0]

    @staticmethod
    def has_saved_state(outbox):
        """Whether this database has ever held typhoon collections, which must still be finished."""
        return (
            outbox.connection.execute("""
            SELECT 1 FROM metadata WHERE name = 'typhoon_schema_version'
            UNION ALL SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'typhoon_reports' LIMIT 1
        """).fetchone()
            is not None
        )

    def _supersede(self, storm, issued, information):
        # A newer issuance supersedes older unpublished collections. At the
        # same issue time a correction supersedes the issue, and a cancellation
        # supersedes both. Stored/signed outbox events are never rewritten.
        self.connection.execute(
            """
            UPDATE typhoon_reports SET state = 'superseded'
            WHERE identity = ? AND state = 'pending' AND group_key IN (
                SELECT group_key FROM typhoon_groups WHERE identity = ? AND storm_key = ?
                AND (issued_at < ? OR (issued_at = ? AND information_type < ?))
            )
        """,
            (self.identity, self.identity, storm, issued, issued, information),
        )
        self.connection.execute(
            """
            UPDATE typhoon_groups SET state = 'superseded', deadline = NULL
            WHERE identity = ? AND storm_key = ? AND state = 'active'
            AND (issued_at < ? OR (issued_at = ? AND information_type < ?))
        """,
            (self.identity, storm, issued, issued, information),
        )

    def accept(self, report, now):
        """Buffer one point, or tell the caller to use immediate publication.

        The caller must promptly enqueue cancellations returned as ``immediate``.
        Unknown metadata/undefined times also use the original single report.
        """
        now = finite_timestamp(now)
        try:
            metadata = _metadata(report)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 'immediate'
        key = report_key(report)
        group, storm, issued, information = metadata.group_key, metadata.storm, metadata.issued_at, metadata.information
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            if information == 2:
                # Apply even an already-posted cancellation when aggregation
                # was enabled later and now holds an older unfinished issue.
                self._supersede(storm, issued, information)
                self.connection.execute(
                    """
                    INSERT INTO typhoon_groups
                        (identity,group_key,storm_key,issued_at,information_type,first_at,deadline,last_seen,state)
                    VALUES (?,?,?,?,?,?,NULL,?,'cancelled')
                    ON CONFLICT(identity,group_key) DO UPDATE SET last_seen = MAX(last_seen,excluded.last_seen)
                """,
                    (self.identity, group, storm, issued, information, now, now),
                )
            # Enabling image summaries must not republish already delivered
            # single reports. This refresh is the original outbox dedup rule.
            if self.outbox.refresh_in_transaction(key, now):
                return 'duplicate'
            existing = self.connection.execute(
                """
                SELECT group_key FROM typhoon_reports WHERE identity = ? AND report_key = ?
            """,
                (self.identity, key),
            ).fetchone()
            if existing:
                self.connection.execute(
                    """
                    UPDATE typhoon_reports SET last_seen = MAX(last_seen, ?)
                    WHERE identity = ? AND report_key = ?
                """,
                    (now, self.identity, key),
                )
                self.connection.execute(
                    """
                    UPDATE typhoon_groups SET last_seen = MAX(last_seen, ?)
                    WHERE identity = ? AND group_key = ?
                """,
                    (now, self.identity, existing['group_key']),
                )
                return 'duplicate'

            known = self.connection.execute(
                """
                SELECT * FROM typhoon_groups WHERE identity = ? AND group_key = ?
            """,
                (self.identity, group),
            ).fetchone()
            if information == 2:
                return 'immediate'

            # Reject older packets arriving after a newer issue/correction or a
            # cancellation, including raw packets not seen before that change.
            obsolete = self.connection.execute(
                """
                SELECT 1 FROM typhoon_groups WHERE identity = ? AND storm_key = ?
                AND (issued_at > ? OR (issued_at = ? AND information_type > ?)) LIMIT 1
            """,
                (self.identity, storm, issued, issued, information),
            ).fetchone()
            if known is not None and known['state'] == 'failed' and not obsolete:
                self.connection.execute(
                    """
                    UPDATE typhoon_groups SET last_seen = MAX(last_seen, ?) WHERE identity = ? AND group_key = ?
                """,
                    (now, self.identity, group),
                )
                # This issuance could not be summarized: post new points singly as text.
                return 'text'
            if obsolete or (known is not None and known['state'] != 'active'):
                if known is not None:
                    self.connection.execute(
                        """
                        UPDATE typhoon_groups SET last_seen = MAX(last_seen, ?) WHERE identity = ? AND group_key = ?
                    """,
                        (now, self.identity, group),
                    )
                return 'duplicate'

            if not self.collect:
                self._supersede(storm, issued, information)
                return 'immediate'

            return self._collect(report, key, metadata, now)

    def _collect(self, report, key, metadata, now):
        """Buffer a new point when its issuance and the shared outbox have room."""
        group, storm, issued, information = metadata.group_key, metadata.storm, metadata.issued_at, metadata.information
        slot = metadata.slot
        replacements = self.connection.execute(
            """
            SELECT COUNT(*) FROM typhoon_reports
            WHERE identity = ? AND group_key = ? AND slot_key = ? AND state = 'pending'
        """,
            (self.identity, group, slot),
        ).fetchone()[0]
        group_count = self.connection.execute(
            """
            SELECT COUNT(*) FROM typhoon_reports
            WHERE identity = ? AND group_key = ? AND state IN ('pending','done')
        """,
            (self.identity, group),
        ).fetchone()[0]
        slot_count = self.connection.execute(
            """
            SELECT COUNT(*) FROM typhoon_reports
            WHERE identity = ? AND group_key = ? AND slot_key = ? AND state IN ('pending','done')
        """,
            (self.identity, group, slot),
        ).fetchone()[0]
        superseded = self.connection.execute(
            """
            SELECT COUNT(*) FROM typhoon_reports r JOIN typhoon_groups g
            ON r.identity = g.identity AND r.group_key = g.group_key
            WHERE r.identity = ? AND r.state = 'pending' AND g.storm_key = ?
            AND (g.issued_at < ? OR (g.issued_at = ? AND g.information_type < ?))
        """,
            (self.identity, storm, issued, issued, information),
        ).fetchone()[0]
        if (
            group_count - slot_count >= MAX_BATCH_REPORTS
            or self.outbox.pending_count() - replacements - superseded >= self.outbox.max_pending
        ):
            return 'full'

        self._supersede(storm, issued, information)
        self.connection.execute(
            """
            INSERT INTO typhoon_groups
                (identity,group_key,storm_key,issued_at,information_type,first_at,deadline,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,'active')
            ON CONFLICT(identity,group_key) DO UPDATE SET
                deadline = COALESCE(deadline,excluded.deadline),
                last_seen = MAX(last_seen,excluded.last_seen)
        """,
            (self.identity, group, storm, issued, information, now, now + self.wait_seconds, now),
        )
        self.connection.execute(
            """
            UPDATE typhoon_reports SET state = 'superseded'
            WHERE identity = ? AND group_key = ? AND slot_key = ? AND state IN ('pending','done')
        """,
            (self.identity, group, slot),
        )
        self.connection.execute(
            """
            INSERT INTO typhoon_reports
                (identity,report_key,group_key,slot_key,nmea,received_ms,created_at,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,'pending')
        """,
            (self.identity, key, group, slot, report.nmea, metadata.received_ms, now, now),
        )
        return 'buffered'

    def due(self, now):
        now = finite_timestamp(now)
        with self.connection:
            self._maintain(now)
            group = self.connection.execute(
                """
                SELECT * FROM typhoon_groups WHERE identity = ? AND state = 'active'
                AND deadline <= ? ORDER BY deadline,group_key LIMIT 1
            """,
                (self.identity, now),
            ).fetchone()
            if group is None:
                return None
            rows = self.connection.execute(
                """
                SELECT * FROM typhoon_reports
                WHERE identity = ? AND group_key = ? AND state IN ('pending','done')
                ORDER BY slot_key,report_key
            """,
                (self.identity, group['group_key']),
            ).fetchall()
            pending = [row for row in rows if row['state'] == 'pending']
            if not pending:
                return None  # _maintain has already cleared such a deadline.
            entries = tuple((row['nmea'], row['received_ms']) for row in rows)
            keys = tuple(row['report_key'] for row in pending)
            key = hashlib.sha256(
                (
                    'typhoon-summary:' + group['group_key'] + ':' + ':'.join(sorted(row['report_key'] for row in rows))
                ).encode()
            ).hexdigest()
            return TyphoonBatch(
                key,
                group['group_key'],
                keys,
                entries,
                bool(group['batches']),
                min(row['created_at'] for row in pending),
                group['deadline'],
            )

    def complete(self, batch, events, now, thread=None):
        """Commit the signed summary (events as in outbox.check_events) and close its points in one transaction.

        ``thread`` (outbox.PostThread) is recorded only when the post's events are saved.
        """
        now = finite_timestamp(now)
        events = check_events(batch.key, events)
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            members = self.connection.execute(
                """
                SELECT report_key FROM typhoon_reports WHERE identity = ? AND group_key = ? AND state = 'pending'
            """,
                (self.identity, batch.group_key),
            ).fetchall()
            if {row['report_key'] for row in members} != set(batch.report_keys):
                return 'stale'
            existing = self.outbox.has_event(batch.key)
            if not existing and self.outbox.pending_count() - len(members) >= self.outbox.max_pending:
                return 'full'
            if not existing:
                self.outbox.insert_events_in_transaction(events, now, thread)
            self.connection.execute(
                """
                UPDATE typhoon_reports SET state = 'done'
                WHERE identity = ? AND group_key = ? AND state = 'pending'
            """,
                (self.identity, batch.group_key),
            )
            self.connection.execute(
                """
                UPDATE typhoon_groups SET batches = batches + 1, deadline = NULL
                WHERE identity = ? AND group_key = ?
            """,
                (self.identity, batch.group_key),
            )
            return 'duplicate' if existing else 'queued'

    def fail(self, batch, sign, now):
        """Give up a collection that cannot be summarized; post its new points one by one.

        sign(row) returns the events of its post (outbox.check_events), or None to drop a point.
        Points already in an earlier summary stay saved for deduplication, and
        later points of the issuance are posted singly (accept returns 'text').
        A saved point that no longer decodes is removed so backups still verify;
        returns how many unpublished points were removed.
        """
        now = finite_timestamp(now)
        removed = 0
        with self.connection:
            group = self.connection.execute(
                """
                SELECT * FROM typhoon_groups WHERE identity = ? AND group_key = ?
            """,
                (self.identity, batch.group_key),
            ).fetchone()
            rows = self.connection.execute(
                """
                SELECT * FROM typhoon_reports
                WHERE identity = ? AND group_key = ? AND state IN ('pending','done') ORDER BY slot_key, report_key
            """,
                (self.identity, batch.group_key),
            ).fetchall()
            for row in rows:
                try:
                    _check_stored(row, group)
                except ValueError:
                    self.connection.execute(
                        """
                        DELETE FROM typhoon_reports WHERE identity = ? AND report_key = ?
                    """,
                        (self.identity, row['report_key']),
                    )
                    removed += row['state'] == 'pending'
                    continue
                if row['state'] == 'pending':
                    signed = sign(row)
                    if signed is not None:
                        self.outbox.save_in_transaction(row['report_key'], signed, now)
            self.connection.execute(
                """
                UPDATE typhoon_reports SET state = 'done' WHERE identity = ? AND group_key = ? AND state = 'pending'
            """,
                (self.identity, batch.group_key),
            )
            self.connection.execute(
                """
                UPDATE typhoon_groups SET state = 'failed', deadline = NULL, last_seen = MAX(last_seen, ?)
                WHERE identity = ? AND group_key = ?
            """,
                (now, self.identity, batch.group_key),
            )
        return removed


def typhoon_summary(reports, update=False):
    """Human text remains useful without the image; every source NMEA is kept."""
    reports = tuple(reports)
    if not reports:
        raise ValueError('At least one typhoon point is required')
    metadata = [_metadata(report) for report in reports]
    if len({item.group_key for item in metadata}) != 1 or any(item.information == 2 for item in metadata):
        raise ValueError('A summary requires one non-cancelled typhoon issuance')
    first = reports[0]
    markers = '【訓練・試験】' if first.report_classification_no == 7 else ''
    markers += '【訂正】' if first.information_type_no == 1 else ''
    markers += '【追加更新】' if update else ''
    issued = first.report_time.astimezone(JST)
    lines = [
        f'{markers}【台風{first.typhoon_number}】{first.information_type}（{first.report_classification}）',
        f'発表時刻：{issued:%Y/%m/%d %H:%M} JST',
        f'受信した{len(reports)}時点の実況・予報',
    ]
    ordered = sorted(reports, key=lambda r: (r.reference_time, r.reference_time_type_raw))
    for report in ordered:
        at = report.reference_time.astimezone(JST)
        lines.extend(
            (
                '',
                f'■ {at:%m/%d %H:%M} JST {report.reference_time_type}（{report.elapsed_time_from_reference_time}）',
                f'中心気圧 {report.central_pressure} / 最大風速 {report.maximum_wind_speed}'
                f' / 最大瞬間風速 {report.maximum_gust_wind_speed}',
                f'大きさ：{report.typhoon_scale_category} / 強さ：{report.typhoon_intensity_category}',
                report.coordinates_of_typhoon,
            )
        )
    return post_message('\n'.join(lines), (report.nmea for report in ordered), hashtags=report_hashtags(first))


def _check_stored(row, group):
    try:
        report = azarashi.decode(row['nmea'], timestamp=datetime.fromtimestamp(row['received_ms'] / 1000, UTC))
        derived, storm, issued, information, slot, _ = _metadata(report)
    except Exception as error:
        raise ValueError('Cannot decode stored typhoon report') from error
    if (
        derived != row['group_key']
        or storm != group['storm_key']
        or issued != group['issued_at']
        or information != group['information_type']
        or slot != row['slot_key']
        or report_key(report) != row['report_key']
    ):
        raise ValueError('Stored typhoon report does not match its identity or group')


STORAGE_COLUMNS = {
    'typhoon_groups': {
        'identity',
        'group_key',
        'storm_key',
        'issued_at',
        'information_type',
        'first_at',
        'deadline',
        'last_seen',
        'batches',
        'state',
    },
    'typhoon_reports': {
        'identity',
        'report_key',
        'group_key',
        'slot_key',
        'nmea',
        'received_ms',
        'created_at',
        'last_seen',
        'state',
    },
}


def _check_schema(connection):
    """Whether the collection tables exist; raise when they are incomplete or unknown."""
    version = connection.execute("SELECT value FROM metadata WHERE name = 'typhoon_schema_version'").fetchone()
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('typhoon_groups','typhoon_reports')"
        )
    }
    if version is None and not tables:
        return False
    if version is None or version[0] not in ('1', SCHEMA_VERSION) or tables != {'typhoon_groups', 'typhoon_reports'}:
        raise ValueError('Invalid typhoon collection schema')
    for name, columns in STORAGE_COLUMNS.items():
        schema = list(connection.execute(f'PRAGMA table_info({name})'))
        if not columns.issubset({row['name'] for row in schema}):
            raise ValueError('Missing typhoon collection columns')
        primary = tuple(row['name'] for row in sorted(schema, key=lambda row: row['pk']) if row['pk'])
        if primary != ('identity', 'group_key' if name == 'typhoon_groups' else 'report_key'):
            raise ValueError('Invalid typhoon collection primary key')
    return True


def _check_group(row):
    if (
        not isinstance(row['identity'], str)
        or not row['identity']
        or row['state'] not in GROUP_STATES
        or row['information_type'] not in (0, 1, 2)
        or not isinstance(row['batches'], int)
        or row['batches'] < 0
    ):
        raise ValueError('Invalid typhoon group')
    for name in ('issued_at', 'first_at', 'last_seen'):
        finite_timestamp(row[name])
    if not isinstance(row['storm_key'], str) or not re.fullmatch(r'[1-9][0-9]?:[1237]', row['storm_key']):
        raise ValueError('Invalid typhoon storm identity')
    try:
        issued = datetime.fromtimestamp(row['issued_at'], UTC)
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError('Invalid typhoon issue time') from error
    if row['group_key'] != _group_key(row['storm_key'], issued, row['information_type']):
        raise ValueError('Invalid typhoon group identity')
    if row['deadline'] is not None:
        finite_timestamp(row['deadline'])


def _check_report(row, group):
    if group is None or row['state'] not in REPORT_STATES or not isinstance(row['received_ms'], int):
        raise ValueError('Invalid stored typhoon report')
    for name in ('created_at', 'last_seen'):
        finite_timestamp(row[name])
    _check_stored(row, group)


def validate_storage(connection):
    """Validate optional collection state during an existing outbox backup."""
    if not _check_schema(connection):
        return
    groups = {}
    for row in connection.execute('SELECT * FROM typhoon_groups'):
        _check_group(row)
        groups[(row['identity'], row['group_key'])] = row
    pending_groups = set()
    active_slots = set()
    active_counts: dict[tuple, int] = {}
    for row in connection.execute('SELECT * FROM typhoon_reports'):
        group_id = (row['identity'], row['group_key'])
        _check_report(row, groups.get(group_id))
        group = groups[group_id]
        if row['state'] in ('pending', 'done'):
            slot_id = (*group_id, row['slot_key'])
            active_counts[group_id] = active_counts.get(group_id, 0) + 1
            if slot_id in active_slots or active_counts[group_id] > MAX_BATCH_REPORTS:
                raise ValueError('Invalid typhoon collection slots')
            active_slots.add(slot_id)
        if row['state'] == 'pending':
            pending_groups.add(group_id)
            if group['state'] != 'active' or group['deadline'] is None:
                raise ValueError('Invalid pending typhoon collection')
    for key, row in groups.items():
        if row['deadline'] is not None and key not in pending_groups:
            raise ValueError('Typhoon deadline has no pending reports')
