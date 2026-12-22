"""Durable, bounded collection of the messages of one marine warning issuance.

One issuance's (warning, region) pairs are spread over several QZQSM messages,
sent seconds apart, and a message repeats pairs to fill its eight slots. The
collector keeps the messages of one issuance until no new one has come for the
wait (at most MAX_COLLECTION_SECONDS from the first), so the service posts the
issuance once. It shares the outbox transaction and backup, and works like the
typhoon collector (shirasu.reports.typhoon); it does not publish or render.

An issuance is the stream (report classification: training is its own), the
issue time (with its year) and the information type (0 issue, 1 correction).
Messages carry no issuing office, so offices that issue at the same minute
share an issuance; their pairs are simply unioned. A clear is the pair
(0, region) (Dw=0, 海上警報解除) and is listed apart from the warnings; when one
issuance has both a warning and a clear for a region, both are listed, since
nothing tells which is newer.

Nothing collected expires or is dropped unposted, except what a newer issuance
of the same stream (a later issue time, or a correction of the same one)
supersedes, and that only region by region: a pair is left out when a newer
issuance names its region. After a post, a new message whose pairs were all
posted is dropped; one with a new pair starts an addendum that lists only the
new pairs. A pair counts as posted only once a post listed it.

The body, the machine tags' areas and the image show the same pairs: tags are
made for the listed pairs only, and the image is left out when its messages
hold any pair the body does not list.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import json
from typing import NamedTuple

import azarashi
from azarashi.reports.dcr import Marine

from shirasu.common import finite_timestamp
from shirasu.outbox import MarineState, VolumeRecord, check_events, report_key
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
# DCR marine information types: 0 issue, 1 correction (a clear is Dw=0, not a type).
INFORMATION_TYPES = (0, 1)
GROUP_STATES = ('active', 'failed')
# done: closed; its 'shown' column holds the pairs a post actually listed from it.
REPORT_STATES = ('pending', 'done')
# The streams whose repeated issuances can go to the channel only (training is channel only already).
VOLUME_STREAMS = ('1', '2', '3')
_JST = timezone(timedelta(hours=9))
# A typhoon warning added to a region puts an issuance on kind 1. A storm warning does only when
# the issuance compared with had none, which makes it a new warning kind.
_TYPHOON_WARNING = 23


def _aware(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('A timezone-aware report time is required')
    return value.astimezone(UTC)


def _group_key(stream, issued, information):
    context = ['marine', stream, issued.isoformat(), information]
    return hashlib.sha256(json.dumps(context, separators=(',', ':')).encode()).hexdigest()


def _unique(pairs):
    return tuple(dict.fromkeys(pairs))


class Metadata(NamedTuple):
    group_key: str
    stream: str
    issued_at: float
    information: int
    # Distinct (warning code, region code) pairs, in slot order.
    pairs: tuple[tuple[int, int], ...]
    received_ms: int


def _metadata(report):
    if not isinstance(report, Marine):
        raise ValueError('Not a marine report')
    classification, information = report.report_classification_no, report.information_type_no
    if classification not in (1, 2, 3, 7) or information not in INFORMATION_TYPES:
        raise ValueError('Unknown marine metadata')
    pairs = marine_pairs(report)
    if not pairs or any(type(value) is not int for pair in pairs for value in pair):
        raise ValueError('Unknown marine warnings or regions')
    issued = _aware(report.report_time)
    received = _aware(report.timestamp)
    stream = str(classification)
    group = _group_key(stream, issued, information)
    return Metadata(group, stream, issued.timestamp(), information, _unique(pairs), round(received.timestamp() * 1000))


def _encode_pairs(pairs):
    return json.dumps([list(pair) for pair in pairs], separators=(',', ':'))


def _load_pairs(text):
    return tuple((code, region) for code, region in json.loads(text))


def _row_pairs(row):
    return _load_pairs(row['pairs'])


def _row_shown(row):
    return _load_pairs(row['shown'])


def marine_message(report, pairs):
    """A post of one marine message that lists only ``pairs`` (those not posted or superseded)."""
    if not pairs or not set(pairs) <= set(marine_pairs(report)):
        raise ValueError('A marine post requires pairs of its message')
    text = marine_text((report,), include=pairs)
    return post_message(text, (report.nmea,), hashtags=report_hashtags(report))


def _notable(information_type, pairs, before):
    """Whether pairs show something ``before`` did not: a correction, a new warning kind or a new typhoon area."""
    codes = {code for code, _ in before}
    return (
        information_type == 1
        or any(code != 0 and code not in codes for code, _ in pairs)
        or any(code == _TYPHOON_WARNING and (code, region) not in before for code, region in pairs)
    )


def _jst_date(timestamp):
    return datetime.fromtimestamp(timestamp, _JST).date()


def marine_volume(batch, record, *, channel):
    """Where one round goes (rule M2, docs/design/post-volume.md 2.2) and what it records.

    ``record`` is the stream's MarineState (None when there is none to compare
    with); ``channel`` tells whether a channel can take the post instead of
    kind 1. Returns (on kind 1, VolumeRecord); a round of an older issuance
    records nothing.
    """
    stream = str(batch.classification)
    issued, information, pairs = batch.issued_at, batch.information_type, batch.pairs
    if record is None:
        kind1 = True
        state = MarineState(stream, batch.group_key, issued, information, pairs, True)
    elif batch.group_key == record.group_key:
        # An addendum follows its first round, unless that stayed off kind 1 and this one adds something.
        kind1 = record.kind1 or _notable(information, pairs, record.previous_pairs or ())
        state = replace(record, pairs=_unique((*record.pairs, *pairs)))
    elif (issued, information) > (record.issued_at, record.information_type):
        kind1 = _jst_date(issued) != _jst_date(record.issued_at) or _notable(information, pairs, record.pairs)
        state = MarineState(stream, batch.group_key, issued, information, pairs, kind1, record.pairs)
    else:
        return information == 1 or not channel, VolumeRecord()
    if not channel:
        # Everything is on kind 1 then, the first round of this issuance included.
        kind1, state = True, replace(state, kind1=True)
    return kind1, VolumeRecord(marine=state)


def marine_cancellation(report):
    """The VolumeRecord of a marine cancellation (information type 2), else None.

    A cancellation is posted on its own; the next issuance of its stream has nothing to compare with.
    """
    if not isinstance(report, Marine) or report.information_type_no != 2:
        return None
    stream = str(report.report_classification_no)
    return VolumeRecord(cancelled_stream=stream) if stream in VOLUME_STREAMS else None


def image_matches(reports, pairs):
    """Whether an image of these messages would show exactly the listed pairs."""
    return {pair for report in reports for pair in marine_pairs(report)} == set(pairs)


def _decode(row):
    return azarashi.decode(row['nmea'], timestamp=datetime.fromtimestamp(row['received_ms'] / 1000, UTC))


@dataclass(frozen=True)
class MarineBatch:
    key: str
    group_key: str
    # Every collected message of the round; they close with it.
    report_keys: tuple[str, ...]
    # (nmea, received_ms) of the messages that hold a listed pair: the post's NMEA lines and image.
    entries: tuple[tuple[str, int], ...]
    # The pairs the post lists, in first-received order.
    pairs: tuple[tuple[int, int], ...]
    classification: int
    update: bool
    created_at: float
    deadline: float
    # The entries for the image, or none when they would show a pair the post does not list.
    # Decided in due() from the stored pairs, without decoding: a damaged message fails only the summary.
    image_entries: tuple[tuple[str, int], ...] = ()
    # The issuance, to compare it with the stream's newest posted one (marine_volume).
    issued_at: float = 0.0
    information_type: int = 0

    def row_pairs(self, row):
        """The listed pairs one saved message of the round holds, for posting it on its own."""
        listed = set(self.pairs)
        return tuple(pair for pair in _row_pairs(row) if pair in listed)

    @property
    def reports(self):
        # Decoded on use: a saved message the decoder no longer accepts fails
        # only this post, which the caller then posts message by message.
        return tuple(
            azarashi.decode(nmea, timestamp=datetime.fromtimestamp(ms / 1000, UTC)) for nmea, ms in self.entries
        )


def marine_summary(batch):
    """The post of one round: each listed pair once; an addendum says it holds only pairs not posted before."""
    reports = batch.reports
    metadata = [_metadata(report) for report in reports]
    if not reports or any(item.group_key != batch.group_key for item in metadata):
        raise ValueError('A summary requires the messages of one marine issuance')
    if not batch.pairs or not set(batch.pairs) <= {pair for item in metadata for pair in item.pairs}:
        raise ValueError('A summary requires pairs of its messages')
    text = marine_text(reports, include=batch.pairs, addendum=batch.update)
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
        # Collected messages never expire: a round is posted when due, even after a stop.
        self.limit_seconds = MAX_COLLECTION_SECONDS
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
                    state TEXT NOT NULL CHECK(state IN ('active','failed')),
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
                    pairs TEXT NOT NULL,
                    shown TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','done')),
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
        # Pending messages are never expired here; only finished state is forgotten.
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

    def _covered(self, stream, issued_at, information):
        """Regions named by a newer issuance of the stream: only their pairs are superseded."""
        regions: set[int] = set()
        for row in self.connection.execute(
            """
            SELECT r.pairs FROM marine_reports r JOIN marine_groups g
                ON g.identity = r.identity AND g.group_key = r.group_key
            WHERE r.identity = ? AND r.state IN ('pending','done') AND g.stream_key = ?
            AND (g.issued_at > ? OR (g.issued_at = ? AND g.information_type > ?))
        """,
            (self.identity, stream, issued_at, issued_at, information),
        ):
            regions.update(region for _, region in _row_pairs(row))
        return regions

    def _touch(self, group, now):
        self.connection.execute(
            'UPDATE marine_groups SET last_seen = MAX(last_seen, ?) WHERE identity = ? AND group_key = ?',
            (now, self.identity, group),
        )

    def accept(self, report, now):
        """Collect one marine message, or tell the caller to post it on its own.

        Returns 'buffered', 'duplicate' (already collected, or every pair was
        posted or superseded by a newer issuance's region), 'full', 'text' (its
        issuance could not be summarized: post it alone without an image) or
        'immediate' (not a collectable marine message, or beyond one image's
        messages: post it alone). After posting a collectable message alone,
        the caller reports it with posted_alone so its pairs count as posted.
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
            result = self._seen(key, now) or self._standing(metadata, now)
            if result is not None:
                return result
            if self.outbox.pending_count() >= self.outbox.max_pending:
                return 'full'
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
        known = self.connection.execute(
            'SELECT state FROM marine_groups WHERE identity = ? AND group_key = ?', (self.identity, metadata.group_key)
        ).fetchone()
        if known is not None:
            self._touch(metadata.group_key, now)
        new, collected, count = self._new_pairs(metadata)
        if not new:
            return 'duplicate'  # Posted already, or superseded region by region.
        if known is not None and known['state'] == 'failed':
            return 'text'
        if count >= MAX_BATCH_REPORTS:
            # Messages beyond one image's limit: a new pair is posted on its own.
            return 'duplicate' if set(new) <= collected else 'immediate'
        return None

    def _new_pairs(self, metadata):
        """The message's pairs not yet posted nor superseded, the pairs collected, and how many messages wait."""
        posted: set[tuple[int, int]] = set()
        collected: set[tuple[int, int]] = set()
        count = 0
        for row in self.connection.execute(
            'SELECT pairs, shown, state FROM marine_reports WHERE identity = ? AND group_key = ?',
            (self.identity, metadata.group_key),
        ):
            if row['state'] == 'done':
                posted.update(_row_shown(row))
            else:
                collected.update(_row_pairs(row))
                count += 1
        covered = self._covered(metadata.stream, metadata.issued_at, metadata.information)
        new = tuple(pair for pair in metadata.pairs if pair not in posted and pair[1] not in covered)
        return new, collected, count

    def alone_pairs(self, report):
        """For a message accept told the caller to post on its own: the pairs its post lists."""
        try:
            metadata = _metadata(report)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None
        with self.connection:
            new, collected, _ = self._new_pairs(metadata)
        # Pairs still collected are listed by their round's post.
        return tuple(pair for pair in new if pair not in collected)

    def posted_alone(self, report, now, pairs):
        """Record a message of a collected issuance the caller posted on its own, listing ``pairs``."""
        now = finite_timestamp(now)
        try:
            metadata = _metadata(report)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return
        with self.connection:
            if (
                self.connection.execute(
                    'SELECT 1 FROM marine_groups WHERE identity = ? AND group_key = ?',
                    (self.identity, metadata.group_key),
                ).fetchone()
                is None
            ):
                return
            self.connection.execute(
                """
                INSERT OR IGNORE INTO marine_reports
                    (identity,report_key,group_key,nmea,received_ms,pairs,shown,created_at,last_seen,state)
                VALUES (?,?,?,?,?,?,?,?,?,'done')
            """,
                (
                    self.identity,
                    report_key(report),
                    metadata.group_key,
                    report.nmea,
                    metadata.received_ms,
                    _encode_pairs(metadata.pairs),
                    _encode_pairs(pair for pair in metadata.pairs if pair in set(pairs)),
                    now,
                    now,
                ),
            )
            self._touch(metadata.group_key, now)

    def _store(self, report, key, metadata, now):
        # Each new message extends the wait, up to the limit from the round's first message.
        self.connection.execute(
            """
            INSERT INTO marine_groups
                (identity,group_key,stream_key,issued_at,information_type,first_at,opened_at,deadline,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,?,'active')
            ON CONFLICT(identity,group_key) DO UPDATE SET
                opened_at = COALESCE(opened_at, excluded.opened_at),
                deadline = MAX(COALESCE(opened_at, excluded.opened_at), MIN(
                    COALESCE(opened_at, excluded.opened_at) + ?, excluded.last_seen + ?
                )),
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
                (identity,report_key,group_key,nmea,received_ms,pairs,created_at,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,'pending')
        """,
            (
                self.identity,
                key,
                metadata.group_key,
                report.nmea,
                metadata.received_ms,
                _encode_pairs(metadata.pairs),
                now,
                now,
            ),
        )

    def _rows(self, group):
        return self.connection.execute(
            """
            SELECT * FROM marine_reports WHERE identity = ? AND group_key = ? AND state IN ('pending','done')
            ORDER BY received_ms, created_at, report_key
        """,
            (self.identity, group),
        ).fetchall()

    def _shown(self, group, rows):
        """The pairs a round lists: every collected pair once, less pairs posted or superseded."""
        posted = {pair for row in rows if row['state'] == 'done' for pair in _row_shown(row)}
        covered = self._covered(group['stream_key'], group['issued_at'], group['information_type'])
        collected = _unique(pair for row in rows if row['state'] == 'pending' for pair in _row_pairs(row))
        return tuple(pair for pair in collected if pair not in posted and pair[1] not in covered)

    def previous_entries(self, batch):
        """(nmea, received_ms) of the previous issuance, for an image that shows the difference.

        It is the latest older issue time of the batch's stream, with all its
        stored messages (not only the pairs a post listed). Empty when a
        comparison could mislead: an addendum or correction, a round that does
        not list its whole issuance, a previous time with a correction or with
        messages still waiting, or no stored message or one that no longer decodes.
        """
        if batch.update:
            return ()
        with self.connection:
            current = self.connection.execute(
                'SELECT * FROM marine_groups WHERE identity = ? AND group_key = ?', (self.identity, batch.group_key)
            ).fetchone()
            # Areas left out of a partial list would be drawn as no longer warned.
            if (
                current is None
                or current['information_type'] != 0
                or {pair for row in self._rows(batch.group_key) for pair in _row_pairs(row)} != set(batch.pairs)
            ):
                return ()
            previous = self.connection.execute(
                """
                SELECT * FROM marine_groups WHERE identity = ? AND stream_key = ? AND issued_at < ?
                ORDER BY issued_at DESC, information_type DESC LIMIT 1
            """,
                (self.identity, current['stream_key'], current['issued_at']),
            ).fetchone()
            # A correction names only some areas, and one image cannot hold it beside its issue.
            if previous is None or previous['information_type'] != 0:
                return ()
            rows = self._rows(previous['group_key'])
            # Messages still waiting (an addendum) leave the previous issuance partial.
            if any(row['state'] != 'done' for row in rows):
                return ()
        try:
            for row in rows:
                _check_stored(row, previous)
        except ValueError:
            return ()
        return tuple((row['nmea'], row['received_ms']) for row in rows)

    def due(self, now):
        now = finite_timestamp(now)
        with self.connection:
            self._maintain(now)
            while True:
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
                shown = self._shown(group, rows)
                if not shown:
                    # A newer issuance has named every region of the round: nothing is left to post.
                    self._close(group['group_key'], now, (), 'active', counted=False)
                    continue
                listed = set(shown)
                key = hashlib.sha256(
                    (
                        'marine-summary:'
                        + group['group_key']
                        + ':'
                        + ':'.join(sorted(row['report_key'] for row in rows))
                    ).encode()
                ).hexdigest()
                members = [row for row in pending if listed.intersection(_row_pairs(row))]
                entries = tuple((row['nmea'], row['received_ms']) for row in members)
                held = {pair for row in members for pair in _row_pairs(row)}
                return MarineBatch(
                    key,
                    group['group_key'],
                    tuple(row['report_key'] for row in pending),
                    entries,
                    shown,
                    int(group['stream_key']),
                    bool(group['batches']),
                    min(row['created_at'] for row in pending),
                    group['deadline'],
                    entries if held == listed else (),
                    group['issued_at'],
                    group['information_type'],
                )

    def complete(self, batch, events, now, thread=None, volume=None):
        """Commit the signed post (events as in outbox.check_events) and close its round in one transaction.

        ``thread`` (outbox.PostThread) and ``volume`` (outbox.VolumeRecord) are
        recorded only when the post's events are saved.
        """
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
                self.outbox.insert_events_in_transaction(events, now, thread, volume)
            self._close(batch.group_key, now, batch.pairs, 'active')
            return 'duplicate' if existing else 'queued'

    def _close(self, group, now, listed, state, *, counted=True, unposted=()):
        """Close a round: each pending message is done, recording the pairs a post listed from it."""
        listed = set(listed)
        for row in self.connection.execute(
            "SELECT * FROM marine_reports WHERE identity = ? AND group_key = ? AND state = 'pending'",
            (self.identity, group),
        ).fetchall():
            shown = () if row['report_key'] in unposted else [pair for pair in _row_pairs(row) if pair in listed]
            self.connection.execute(
                "UPDATE marine_reports SET state = 'done', shown = ? WHERE identity = ? AND report_key = ?",
                (_encode_pairs(shown), self.identity, row['report_key']),
            )
        self.connection.execute(
            """
            UPDATE marine_groups SET batches = batches + ?, deadline = NULL, opened_at = NULL, state = ?,
                last_seen = MAX(last_seen, ?)
            WHERE identity = ? AND group_key = ?
        """,
            (1 if counted else 0, state, now, self.identity, group),
        )

    def fail(self, batch, sign, now):
        """Give up a round that cannot be summarized; post its messages one by one.

        Each message is posted listing only its pairs the round lists (batch.row_pairs),
        so nothing posted or superseded is shown; one without such a pair is not posted.
        sign(row) returns the events of its post (outbox.check_events), or None when it
        cannot be made: its pairs then do not count as posted. Later messages of the
        issuance with a new pair are posted singly (accept returns 'text'). A saved
        message that no longer decodes is removed so backups still verify; returns how
        many unpublished messages were removed.
        """
        now = finite_timestamp(now)
        removed = 0
        unposted = set()
        with self.connection:
            group = self.connection.execute(
                'SELECT * FROM marine_groups WHERE identity = ? AND group_key = ?', (self.identity, batch.group_key)
            ).fetchone()
            for row in self._rows(batch.group_key):
                if row['state'] != 'pending':
                    continue
                try:
                    _check_stored(row, group)
                except ValueError:
                    self.connection.execute(
                        'DELETE FROM marine_reports WHERE identity = ? AND report_key = ?',
                        (self.identity, row['report_key']),
                    )
                    removed += 1
                    continue
                signed = sign(row) if batch.row_pairs(row) else None
                if signed is None:
                    unposted.add(row['report_key'])
                else:
                    self.outbox.save_in_transaction(row['report_key'], signed, now)
            self._close(batch.group_key, now, batch.pairs, 'failed', unposted=unposted)
        return removed


def saved_report(row):
    """Decode a saved message again, at its saved receipt time."""
    return _decode(row)


def _check_stored(row, group):
    try:
        report = _decode(row)
        metadata = _metadata(report)
        pairs = _row_pairs(row)
        _row_shown(row)
    except Exception as error:
        raise ValueError('Cannot decode stored marine report') from error
    if (
        group is None
        or metadata.group_key != row['group_key']
        or metadata.stream != group['stream_key']
        or metadata.issued_at != group['issued_at']
        or metadata.information != group['information_type']
        or metadata.pairs != pairs
        or not set(_row_shown(row)) <= set(pairs)
        or (row['state'] == 'pending' and _row_shown(row))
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
        'pairs',
        'shown',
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
        or row['information_type'] not in INFORMATION_TYPES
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
        opened, deadline = finite_timestamp(row['opened_at']), finite_timestamp(row['deadline'])
        # The deadline falls in the round's window: after it opened, at most the limit later.
        if not opened <= deadline <= opened + MAX_COLLECTION_SECONDS:
            raise ValueError('Invalid marine deadline')


def _check_reports(connection, groups):
    """Check every saved message against its group; return the groups that have pending messages."""
    pending_counts: dict[tuple, int] = {}
    for row in connection.execute('SELECT * FROM marine_reports'):
        group_id = (row['identity'], row['group_key'])
        group = groups.get(group_id)
        if group is None or row['state'] not in REPORT_STATES or not isinstance(row['received_ms'], int):
            raise ValueError('Invalid stored marine report')
        for name in ('created_at', 'last_seen'):
            finite_timestamp(row[name])
        _check_stored(row, group)
        if row['state'] == 'pending':
            pending_counts[group_id] = pending_counts.get(group_id, 0) + 1
            if pending_counts[group_id] > MAX_BATCH_REPORTS:
                raise ValueError('Too many marine collection reports')
            if group['state'] != 'active' or group['deadline'] is None:
                raise ValueError('Invalid pending marine collection')
    return set(pending_counts)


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
