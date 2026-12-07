"""Durable, bounded collection of the messages of one marine warning issuance.

One issuance's (warning, region) pairs are spread over several QZQSM messages,
sent seconds apart, and a message repeats pairs to fill its eight slots. The
collector keeps the messages of one issuance until no new one has come for the
wait (at most MAX_COLLECTION_SECONDS from the first), so the service posts the
issuance once. It shares the outbox transaction and backup, and works like the
typhoon collector (shirasu.reports.typhoon); it does not publish or render.

An issuance is the stream (report classification: training is its own), the
issue time (with its year) and the information type. A correction or a
cancellation of the same issue time, or a newer issue time, supersedes what is
still collected and makes later messages of the older issuance obsolete.
After a post, a new message whose pairs were all posted is dropped; one with a
new pair starts an addendum that lists only the new pairs.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from typing import NamedTuple

import azarashi
from azarashi.reports.dcr import Marine

from shirasu.common import finite_timestamp
from shirasu.outbox import check_events, report_key
from shirasu.reports.format import marine_pairs, marine_text
from shirasu.reports.publication import post_message
from shirasu.reports.tags import report_hashtags


SCHEMA_VERSION = '1'
# How long to wait after the last new message of an issuance before posting it.
DEFAULT_MARINE_WAIT_SECONDS = 60
# A round is posted at the latest this long after its first message.
MAX_COLLECTION_SECONDS = 300
# One image URL carries at most 32 messages.
MAX_BATCH_REPORTS = 32
STREAMS = ('1', '2', '3', '7')
GROUP_STATES = ('active', 'superseded', 'failed')
REPORT_STATES = ('pending', 'done', 'superseded', 'expired')


def _aware(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('A timezone-aware report time is required')
    return value.astimezone(UTC)


def _group_key(stream, issued, information):
    context = ['marine', stream, issued.isoformat(), information]
    return hashlib.sha256(json.dumps(context, separators=(',', ':')).encode()).hexdigest()


class Metadata(NamedTuple):
    group_key: str
    stream: str
    issued_at: float
    information: int
    pairs: tuple[tuple[int, int], ...]
    received_ms: int


def _metadata(report):
    if not isinstance(report, Marine):
        raise ValueError('Not a marine report')
    classification, information = report.report_classification_no, report.information_type_no
    if classification not in (1, 2, 3, 7) or information not in (0, 1, 2):
        raise ValueError('Unknown marine metadata')
    pairs = marine_pairs(report)
    if not pairs or any(type(value) is not int for pair in pairs for value in pair):
        raise ValueError('Unknown marine warnings or regions')
    issued = _aware(report.report_time)
    received = _aware(report.timestamp)
    stream = str(classification)
    group = _group_key(stream, issued, information)
    return Metadata(group, stream, issued.timestamp(), information, pairs, round(received.timestamp() * 1000))


def _decode(row):
    return azarashi.decode(row['nmea'], timestamp=datetime.fromtimestamp(row['received_ms'] / 1000, UTC))


def _saved_pairs(row):
    """The pairs of a saved message; none if it no longer decodes (its post then fails and is repaired)."""
    try:
        return set(marine_pairs(_decode(row)))
    except Exception:
        return set()


@dataclass(frozen=True)
class MarineBatch:
    key: str
    group_key: str
    report_keys: tuple[str, ...]
    # (nmea, received_ms) of this round's messages (the post's NMEA lines and image), then of those posted before.
    entries: tuple[tuple[str, int], ...]
    posted_entries: tuple[tuple[str, int], ...]
    classification: int
    update: bool
    created_at: float
    deadline: float

    @staticmethod
    def _reports(entries):
        # Decoded on use: a saved message the decoder no longer accepts fails
        # only this post, which the caller then posts message by message.
        return tuple(azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC)) for nmea, ms in entries)

    @property
    def reports(self):
        return self._reports(self.entries)

    @property
    def posted_reports(self):
        return self._reports(self.posted_entries)


def marine_summary(batch):
    """The post of one round: every pair once; an addendum lists only pairs not posted before."""
    reports = batch.reports
    posted = {pair for report in batch.posted_reports for pair in marine_pairs(report)}
    metadata = [_metadata(report) for report in reports]
    if not reports or len({item.group_key for item in metadata}) != 1 or metadata[0].group_key != batch.group_key:
        raise ValueError('A summary requires the messages of one marine issuance')
    addendum = batch.update and bool({pair for item in metadata for pair in item.pairs} - posted)
    text = marine_text(reports, exclude=posted if addendum else (), addendum=addendum)
    return post_message(text, (report.nmea for report in reports), hashtags=report_hashtags(reports[0]))


class MarineCollector:
    def __init__(self, outbox, wait_seconds=DEFAULT_MARINE_WAIT_SECONDS):
        self.outbox = outbox
        self.connection = outbox.connection
        self.identity = outbox.identity
        self.wait_seconds = finite_timestamp(wait_seconds)
        if not 0 < self.wait_seconds <= MAX_COLLECTION_SECONDS:
            raise ValueError('Marine collection wait must be in (0, 300] seconds')
        maximum = outbox.max_age_seconds
        if maximum and self.wait_seconds >= maximum:
            raise ValueError('Marine collection wait must be shorter than the delivery retry age')
        # Collected messages expire with the delivery retry age: post before it.
        self.limit_seconds = MAX_COLLECTION_SECONDS if not maximum or MAX_COLLECTION_SECONDS < maximum else 0
        self.limit_seconds = max(self.limit_seconds, self.wait_seconds)
        with self.connection:
            self.connection.execute('BEGIN')
            version = self.connection.execute(
                "SELECT value FROM metadata WHERE name = 'marine_schema_version'",
            ).fetchone()
            if version is not None and version['value'] != SCHEMA_VERSION:
                raise RuntimeError('Unsupported marine collection schema version')
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS marine_groups (
                    identity TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    stream_key TEXT NOT NULL,
                    issued_at REAL NOT NULL,
                    information_type INTEGER NOT NULL,
                    first_at REAL NOT NULL,
                    opened_at REAL,
                    deadline REAL,
                    last_seen REAL NOT NULL,
                    batches INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL CHECK(state IN ('active','superseded','failed')),
                    PRIMARY KEY(identity, group_key)
                )
            """)
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS marine_reports (
                    identity TEXT NOT NULL,
                    report_key TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    nmea TEXT NOT NULL,
                    received_ms INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','done','superseded','expired')),
                    PRIMARY KEY(identity, report_key)
                )
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS marine_reports_group
                ON marine_reports(identity, group_key, state)
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS marine_groups_stream
                ON marine_groups(identity, stream_key, issued_at)
            """)
            self.connection.execute(
                "INSERT OR IGNORE INTO metadata(name,value) VALUES ('marine_schema_version', ?)", (SCHEMA_VERSION,)
            )

    def _maintain(self, now):
        if self.outbox.max_age_seconds:
            self.connection.execute(
                """
                UPDATE marine_reports SET state = 'expired'
                WHERE identity = ? AND state = 'pending' AND created_at <= ?
            """,
                (self.identity, now - self.outbox.max_age_seconds),
            )
        self.connection.execute(
            """
            UPDATE marine_groups SET deadline = NULL, opened_at = NULL
            WHERE identity = ? AND deadline IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM marine_reports r WHERE r.identity = marine_groups.identity
                AND r.group_key = marine_groups.group_key AND r.state = 'pending'
            )
        """,
            (self.identity,),
        )
        self.connection.execute(
            "DELETE FROM marine_reports WHERE identity = ? AND state != 'pending' AND last_seen <= ?",
            (self.identity, now - self.outbox.dedup_seconds),
        )
        self.connection.execute(
            """
            DELETE FROM marine_groups WHERE identity = ? AND last_seen <= ? AND NOT EXISTS (
                SELECT 1 FROM marine_reports r WHERE r.identity = marine_groups.identity
                AND r.group_key = marine_groups.group_key
            )
        """,
            (self.identity, now - self.outbox.dedup_seconds),
        )

    def maintain(self, now):
        with self.connection:
            self._maintain(finite_timestamp(now))

    def pending_count(self):
        return self.connection.execute(
            "SELECT COUNT(*) FROM marine_reports WHERE identity = ? AND state = 'pending'", (self.identity,)
        ).fetchone()[0]

    _OLDER = 'stream_key = ? AND (issued_at < ? OR (issued_at = ? AND information_type < ?))'

    def _supersede(self, metadata):
        # A newer issuance supersedes older unposted rounds. At the same issue
        # time a correction supersedes the issue, and a cancellation both.
        # Stored/signed outbox events are never rewritten.
        older = (metadata.stream, metadata.issued_at, metadata.issued_at, metadata.information)
        self.connection.execute(
            f"""
            UPDATE marine_reports SET state = 'superseded'
            WHERE identity = ? AND state = 'pending' AND group_key IN (
                SELECT group_key FROM marine_groups WHERE identity = ? AND {self._OLDER}
            )
        """,
            (self.identity, self.identity, *older),
        )
        self.connection.execute(
            f"""
            UPDATE marine_groups SET state = 'superseded', deadline = NULL, opened_at = NULL
            WHERE identity = ? AND state = 'active' AND {self._OLDER}
        """,
            (self.identity, *older),
        )

    def _touch(self, group, now):
        self.connection.execute(
            'UPDATE marine_groups SET last_seen = MAX(last_seen, ?) WHERE identity = ? AND group_key = ?',
            (now, self.identity, group),
        )

    def accept(self, report, now):
        """Collect one marine message, or tell the caller to post it on its own.

        Returns 'buffered', 'duplicate' (already collected or posted, nothing
        new, or obsolete), 'full', 'text' (its issuance could not be summarized:
        post it alone without an image) or 'immediate' (not a collectable marine
        message: post it alone as before).
        """
        now = finite_timestamp(now)
        try:
            metadata = _metadata(report)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 'immediate'
        key = report_key(report)
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            result = self._seen(key, now) or self._standing(metadata, now) or self._room(metadata)
            if result is not None:
                return result
            self._store(report, key, metadata, now)
            return 'buffered'

    def _seen(self, key, now):
        """'duplicate' for a message already posted on its own (before this collector) or collected."""
        if self.outbox.refresh_in_transaction(key, now):
            return 'duplicate'
        existing = self.connection.execute(
            'SELECT group_key FROM marine_reports WHERE identity = ? AND report_key = ?', (self.identity, key)
        ).fetchone()
        if existing is None:
            return None
        # A repeated transmission does not extend the wait.
        self.connection.execute(
            'UPDATE marine_reports SET last_seen = MAX(last_seen, ?) WHERE identity = ? AND report_key = ?',
            (now, self.identity, key),
        )
        self._touch(existing['group_key'], now)
        return 'duplicate'

    def _standing(self, metadata, now):
        """What the issuance's state decides for a new message, or None to collect it."""
        group = metadata.group_key
        known = self.connection.execute(
            'SELECT * FROM marine_groups WHERE identity = ? AND group_key = ?', (self.identity, group)
        ).fetchone()
        # Older messages arriving after a newer issue, correction or cancellation are not posted.
        obsolete = self.connection.execute(
            """
            SELECT 1 FROM marine_groups WHERE identity = ? AND stream_key = ?
            AND (issued_at > ? OR (issued_at = ? AND information_type > ?)) LIMIT 1
        """,
            (self.identity, metadata.stream, metadata.issued_at, metadata.issued_at, metadata.information),
        ).fetchone()
        if known is None:
            return 'duplicate' if obsolete else None
        self._touch(group, now)
        if obsolete:
            return 'duplicate'
        if known['state'] == 'failed':
            return 'text'
        if known['state'] != 'active':
            return 'duplicate'
        posted: set[tuple[int, int]] = set()
        collected: set[tuple[int, int]] = set()
        count = 0
        for row in self.connection.execute(
            """
            SELECT nmea, received_ms, state FROM marine_reports
            WHERE identity = ? AND group_key = ? AND state IN ('pending','done')
        """,
            (self.identity, group),
        ):
            pairs = _saved_pairs(row)
            collected |= pairs
            posted |= pairs if row['state'] == 'done' else set()
            count += 1
        new = set(metadata.pairs)
        if known['deadline'] is None and new <= posted:
            return 'duplicate'  # Posted already, and no round is open: nothing new to post.
        if count >= MAX_BATCH_REPORTS:
            # Messages beyond one image's limit: a new pair is posted on its own.
            return 'duplicate' if new <= collected else 'immediate'
        return None

    def _room(self, metadata):
        """'full' when the shared capacity has no room, counting what this message supersedes."""
        older = (metadata.stream, metadata.issued_at, metadata.issued_at, metadata.information)
        superseded = self.connection.execute(
            f"""
            SELECT COUNT(*) FROM marine_reports WHERE identity = ? AND state = 'pending' AND group_key IN (
                SELECT group_key FROM marine_groups WHERE identity = ? AND {self._OLDER}
            )
        """,
            (self.identity, self.identity, *older),
        ).fetchone()[0]
        return 'full' if self.outbox.pending_count() - superseded >= self.outbox.max_pending else None

    def _store(self, report, key, metadata, now):
        self._supersede(metadata)
        # Each new message extends the wait, up to the limit from the round's first message.
        self.connection.execute(
            """
            INSERT INTO marine_groups
                (identity,group_key,stream_key,issued_at,information_type,first_at,opened_at,deadline,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,?,'active')
            ON CONFLICT(identity,group_key) DO UPDATE SET
                opened_at = COALESCE(opened_at, excluded.opened_at),
                deadline = MIN(COALESCE(opened_at, excluded.opened_at) + ?, excluded.last_seen + ?),
                last_seen = MAX(last_seen, excluded.last_seen)
        """,
            (
                self.identity,
                metadata.group_key,
                metadata.stream,
                metadata.issued_at,
                metadata.information,
                now,
                now,
                now + self.wait_seconds,
                now,
                self.limit_seconds,
                self.wait_seconds,
            ),
        )
        self.connection.execute(
            """
            INSERT INTO marine_reports
                (identity,report_key,group_key,nmea,received_ms,created_at,last_seen,state)
            VALUES (?,?,?,?,?,?,?,'pending')
        """,
            (self.identity, key, metadata.group_key, report.nmea, metadata.received_ms, now, now),
        )

    def _rows(self, group):
        return self.connection.execute(
            """
            SELECT * FROM marine_reports WHERE identity = ? AND group_key = ? AND state IN ('pending','done')
            ORDER BY received_ms, created_at, report_key
        """,
            (self.identity, group),
        ).fetchall()

    def due(self, now):
        now = finite_timestamp(now)
        with self.connection:
            self._maintain(now)
            group = self.connection.execute(
                """
                SELECT * FROM marine_groups WHERE identity = ? AND state = 'active'
                AND deadline <= ? ORDER BY deadline, group_key LIMIT 1
            """,
                (self.identity, now),
            ).fetchone()
            if group is None:
                return None
            rows = self._rows(group['group_key'])
            pending = [row for row in rows if row['state'] == 'pending']
            if not pending:
                return None  # _maintain has already cleared such a deadline.
            entry = lambda row: (row['nmea'], row['received_ms'])  # noqa: E731
            key = hashlib.sha256(
                (
                    'marine-summary:' + group['group_key'] + ':' + ':'.join(sorted(row['report_key'] for row in rows))
                ).encode()
            ).hexdigest()
            return MarineBatch(
                key,
                group['group_key'],
                tuple(row['report_key'] for row in pending),
                tuple(entry(row) for row in pending),
                tuple(entry(row) for row in rows if row['state'] == 'done'),
                int(group['stream_key']),
                bool(group['batches']),
                min(row['created_at'] for row in pending),
                group['deadline'],
            )

    def complete(self, batch, events, now):
        """Commit the signed post (events as in outbox.check_events) and close its round in one transaction."""
        now = finite_timestamp(now)
        events = check_events(batch.key, events)
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            members = self.connection.execute(
                "SELECT report_key FROM marine_reports WHERE identity = ? AND group_key = ? AND state = 'pending'",
                (self.identity, batch.group_key),
            ).fetchall()
            if {row['report_key'] for row in members} != set(batch.report_keys):
                return 'stale'
            existing = self.outbox.has_event(batch.key)
            if not existing and self.outbox.pending_count() - len(members) >= self.outbox.max_pending:
                return 'full'
            if not existing:
                self.outbox.insert_events_in_transaction(events, now)
            self._close(batch.group_key, now, 'active')
            return 'duplicate' if existing else 'queued'

    def _close(self, group, now, state):
        self.connection.execute(
            "UPDATE marine_reports SET state = 'done' WHERE identity = ? AND group_key = ? AND state = 'pending'",
            (self.identity, group),
        )
        self.connection.execute(
            """
            UPDATE marine_groups SET batches = batches + 1, deadline = NULL, opened_at = NULL, state = ?,
                last_seen = MAX(last_seen, ?)
            WHERE identity = ? AND group_key = ?
        """,
            (state, now, self.identity, group),
        )

    def fail(self, batch, sign, now):
        """Give up a round that cannot be summarized; post its new messages one by one.

        sign(row) returns the events of its post (outbox.check_events), or None to drop a message.
        Later messages of the issuance are posted singly (accept returns 'text').
        A saved message that no longer decodes is removed so backups still verify;
        returns how many unpublished messages were removed.
        """
        now = finite_timestamp(now)
        removed = 0
        with self.connection:
            group = self.connection.execute(
                'SELECT * FROM marine_groups WHERE identity = ? AND group_key = ?', (self.identity, batch.group_key)
            ).fetchone()
            for row in self._rows(batch.group_key):
                try:
                    _check_stored(row, group)
                except ValueError:
                    self.connection.execute(
                        'DELETE FROM marine_reports WHERE identity = ? AND report_key = ?',
                        (self.identity, row['report_key']),
                    )
                    removed += row['state'] == 'pending'
                    continue
                if row['state'] == 'pending':
                    signed = sign(row)
                    if signed is not None:
                        self.outbox.save_in_transaction(row['report_key'], signed, now)
            self._close(batch.group_key, now, 'failed')
        return removed


def saved_report(row):
    """Decode a saved message again, at its saved receipt time."""
    return _decode(row)


def _check_stored(row, group):
    try:
        report = _decode(row)
        metadata = _metadata(report)
    except Exception as error:
        raise ValueError('Cannot decode stored marine report') from error
    if (
        group is None
        or metadata.group_key != row['group_key']
        or metadata.stream != group['stream_key']
        or metadata.issued_at != group['issued_at']
        or metadata.information != group['information_type']
        or report_key(report) != row['report_key']
    ):
        raise ValueError('Stored marine report does not match its identity or group')


STORAGE_COLUMNS = {
    'marine_groups': {
        'identity',
        'group_key',
        'stream_key',
        'issued_at',
        'information_type',
        'first_at',
        'opened_at',
        'deadline',
        'last_seen',
        'batches',
        'state',
    },
    'marine_reports': {
        'identity',
        'report_key',
        'group_key',
        'nmea',
        'received_ms',
        'created_at',
        'last_seen',
        'state',
    },
}


def _check_schema(connection):
    """Whether the collection tables exist; raise when they are incomplete or unknown."""
    version = connection.execute("SELECT value FROM metadata WHERE name = 'marine_schema_version'").fetchone()
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('marine_groups','marine_reports')"
        )
    }
    if version is None and not tables:
        return False
    if version is None or version[0] != SCHEMA_VERSION or tables != set(STORAGE_COLUMNS):
        raise ValueError('Invalid marine collection schema')
    for name, columns in STORAGE_COLUMNS.items():
        schema = list(connection.execute(f'PRAGMA table_info({name})'))
        if not columns.issubset({row['name'] for row in schema}):
            raise ValueError('Missing marine collection columns')
        primary = tuple(row['name'] for row in sorted(schema, key=lambda row: row['pk']) if row['pk'])
        if primary != ('identity', 'group_key' if name == 'marine_groups' else 'report_key'):
            raise ValueError('Invalid marine collection primary key')
    return True


def _check_group(row):
    if (
        not isinstance(row['identity'], str)
        or not row['identity']
        or row['state'] not in GROUP_STATES
        or row['stream_key'] not in STREAMS
        or row['information_type'] not in (0, 1, 2)
        or not isinstance(row['batches'], int)
        or row['batches'] < 0
        or (row['deadline'] is None) != (row['opened_at'] is None)
    ):
        raise ValueError('Invalid marine group')
    for name in ('issued_at', 'first_at', 'last_seen'):
        finite_timestamp(row[name])
    try:
        issued = datetime.fromtimestamp(row['issued_at'], UTC)
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError('Invalid marine issue time') from error
    if row['group_key'] != _group_key(row['stream_key'], issued, row['information_type']):
        raise ValueError('Invalid marine group identity')
    if row['deadline'] is not None:
        finite_timestamp(row['deadline'])
        finite_timestamp(row['opened_at'])


def _check_reports(connection, groups):
    """Check every saved message against its group; return the groups that have pending messages."""
    pending_groups = set()
    active_counts: dict[tuple, int] = {}
    for row in connection.execute('SELECT * FROM marine_reports'):
        group_id = (row['identity'], row['group_key'])
        group = groups.get(group_id)
        if group is None or row['state'] not in REPORT_STATES or not isinstance(row['received_ms'], int):
            raise ValueError('Invalid stored marine report')
        for name in ('created_at', 'last_seen'):
            finite_timestamp(row[name])
        _check_stored(row, group)
        if row['state'] in ('pending', 'done'):
            active_counts[group_id] = active_counts.get(group_id, 0) + 1
            if active_counts[group_id] > MAX_BATCH_REPORTS:
                raise ValueError('Too many marine collection reports')
        if row['state'] == 'pending':
            pending_groups.add(group_id)
            if group['state'] != 'active' or group['deadline'] is None:
                raise ValueError('Invalid pending marine collection')
    return pending_groups


def validate_storage(connection):
    """Validate optional collection state during an existing outbox backup."""
    if not _check_schema(connection):
        return
    groups = {}
    for row in connection.execute('SELECT * FROM marine_groups'):
        _check_group(row)
        groups[(row['identity'], row['group_key'])] = row
    pending_groups = _check_reports(connection, groups)
    for key, row in groups.items():
        if row['deadline'] is not None and key not in pending_groups:
            raise ValueError('Marine deadline has no pending reports')
