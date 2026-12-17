"""Durable, complete-page Nankai text collection sharing the delivery database.

The decoder's process-wide assembly is deliberately never read or replayed.
Each received page is saved before acknowledgement; only complete UTF-8 text,
or an explicit metadata-only notice, becomes a signed outbox event.
"""

from calendar import isleap
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from types import SimpleNamespace
from typing import NamedTuple

from azarashi.definitions.qzss.dcr.information_serial_code import information_serial_code
from azarashi.definitions.qzss.dcr.information_type import information_type
from azarashi.definitions.qzss.dcr.report_classification import report_classification
from azarashi.reports.dcr import NankaiTroughEarthquake

from shirasu.common import DEFAULT_COLLECTION_WAIT_SECONDS, JST, finite_timestamp
from shirasu.images.protocol import validate_nmea
from shirasu.outbox import check_events, report_key
from shirasu.reports.format import report_header
from shirasu.reports.publication import post_message


# Version 2 adds the failed group state; version 1 tables are rebuilt on open.
SCHEMA_VERSION = '2'
GROUP_STATES = ('active', 'done', 'superseded', 'cancelled', 'expired', 'failed')
GROUPS_TABLE = """
    CREATE TABLE IF NOT EXISTS {} (
        identity TEXT NOT NULL, group_key TEXT NOT NULL,
        issued_at REAL NOT NULL, classification INTEGER NOT NULL,
        information_type INTEGER NOT NULL, serial INTEGER NOT NULL,
        total INTEGER NOT NULL, first_at REAL NOT NULL,
        deadline REAL, last_seen REAL NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0,
        notified INTEGER NOT NULL DEFAULT 0,
        batches INTEGER NOT NULL DEFAULT 0,
        legacy INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK(state IN ('active','done','superseded','cancelled','expired','failed')),
        PRIMARY KEY(identity, group_key)
    )
"""
REPORT_STATES = ('pending', 'done', 'superseded', 'expired')


def _group_key(issued, classification, information, serial, total):
    fields = [issued.isoformat(), classification, information, serial, total]
    return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


class PageMetadata(NamedTuple):
    group_key: str
    issued_at: float
    classification: int
    information: int
    serial: int
    page: int
    total: int
    received_ms: int


def _metadata(report):
    if not isinstance(report, NankaiTroughEarthquake):
        raise ValueError('Not a Nankai report')
    classification, information = report.report_classification_no, report.information_type_no
    serial, page, total = report.information_serial_code_raw, report.page_number, report.total_page
    if (
        classification not in (1, 2, 3, 7)
        or information not in (0, 1, 2)
        or serial not in (1, 2, 3, 4, 5, 6, 15)
        or not 1 <= page <= total <= 63
        or not isinstance(report.text_information, bytes)
        or len(report.text_information) != 18
    ):
        raise ValueError('Unknown Nankai metadata or page position')
    for value in (report.report_time, report.timestamp):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError('A timezone-aware report time is required')
    issued = report.report_time.astimezone(UTC)
    return PageMetadata(
        _group_key(issued, classification, information, serial, total),
        issued.timestamp(),
        classification,
        information,
        serial,
        page,
        total,
        round(report.timestamp.timestamp() * 1000),
    )


@dataclass(frozen=True)
class NankaiBatch:
    key: str
    group_key: str
    generation: int
    report_keys: tuple[str, ...]
    entries: tuple[tuple[str, int], ...]
    pages: tuple[int, ...]
    body: bytes | None  # None when a stored page cannot be restored; the summary then fails.
    issued_at: float
    classification: int
    information: int
    serial: int
    total: int
    mode: str
    update: bool
    created_at: float


class NankaiCollector:
    def __init__(self, outbox, wait_seconds=DEFAULT_COLLECTION_WAIT_SECONDS):
        self.outbox, self.connection, self.identity = outbox, outbox.connection, outbox.identity
        self.wait_seconds = finite_timestamp(wait_seconds)
        if not 0 < self.wait_seconds <= 300:
            raise ValueError('Nankai collection wait must be in (0, 300] seconds')
        if outbox.max_age_seconds and self.wait_seconds >= outbox.max_age_seconds:
            raise ValueError('Nankai collection wait must be shorter than the delivery retry age')
        with self.connection:
            self.connection.execute('BEGIN')
            version = self.connection.execute(
                "SELECT value FROM metadata WHERE name = 'nankai_schema_version'"
            ).fetchone()
            if version is not None and version['value'] not in ('1', SCHEMA_VERSION):
                raise RuntimeError('Unsupported Nankai collection schema version')
            if version is not None and version['value'] == '1':
                # SQLite cannot change a CHECK constraint in place.
                self.connection.execute(GROUPS_TABLE.format('nankai_groups_v2'))
                self.connection.execute('INSERT INTO nankai_groups_v2 SELECT * FROM nankai_groups ORDER BY rowid')
                self.connection.execute('DROP TABLE nankai_groups')
                self.connection.execute('ALTER TABLE nankai_groups_v2 RENAME TO nankai_groups')
                self.connection.execute(
                    "UPDATE metadata SET value=? WHERE name='nankai_schema_version'", (SCHEMA_VERSION,)
                )
            self.connection.execute(GROUPS_TABLE.format('nankai_groups'))
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS nankai_reports (
                    identity TEXT NOT NULL, report_key TEXT NOT NULL,
                    group_key TEXT NOT NULL, generation INTEGER NOT NULL,
                    page INTEGER NOT NULL, text BLOB NOT NULL,
                    nmea TEXT NOT NULL, received_ms INTEGER NOT NULL,
                    created_at REAL NOT NULL, last_seen REAL NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','done','superseded','expired')),
                    PRIMARY KEY(identity, report_key)
                )
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS nankai_reports_group
                ON nankai_reports(identity,group_key,generation,state)
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS nankai_groups_issued
                ON nankai_groups(identity,classification,issued_at)
            """)
            self.connection.execute(
                """
                INSERT OR IGNORE INTO metadata(name,value) VALUES ('nankai_schema_version', ?)
            """,
                (SCHEMA_VERSION,),
            )

    def _maintain(self, now):
        if self.outbox.max_age_seconds:
            self.connection.execute(
                """
                UPDATE nankai_reports SET state='expired'
                WHERE identity=? AND state IN ('pending','done') AND group_key IN (
                    SELECT group_key FROM nankai_groups
                    WHERE identity=? AND state='active' AND first_at<=?)
            """,
                (self.identity, self.identity, now - self.outbox.max_age_seconds),
            )
            self.connection.execute(
                """
                UPDATE nankai_groups SET state='expired', deadline=NULL
                WHERE identity=? AND state='active' AND first_at<=?
            """,
                (self.identity, now - self.outbox.max_age_seconds),
            )
        # Retain pages together while the announcement is active or refreshed.
        # Independently purging one page of a completed group would allow its
        # retransmission to create a pending page under an already-done group.
        self.connection.execute(
            """
            DELETE FROM nankai_reports
            WHERE identity=? AND state!='pending' AND last_seen<=?
            AND NOT EXISTS (
                SELECT 1 FROM nankai_groups g
                WHERE g.identity=nankai_reports.identity AND g.group_key=nankai_reports.group_key
                AND (g.state='active' OR g.last_seen>?))
        """,
            (self.identity, now - self.outbox.dedup_seconds, now - self.outbox.dedup_seconds),
        )
        self.connection.execute(
            """
            DELETE FROM nankai_groups
            WHERE identity=? AND last_seen<=?
            AND NOT EXISTS (
                SELECT 1 FROM nankai_reports r
                WHERE r.identity=nankai_groups.identity AND r.group_key=nankai_groups.group_key)
        """,
            (self.identity, now - self.outbox.dedup_seconds),
        )

    def maintain(self, now):
        with self.connection:
            self._maintain(finite_timestamp(now))

    def pending_count(self):
        return self.connection.execute(
            """
            SELECT COUNT(*) FROM nankai_reports WHERE identity=? AND state='pending'
        """,
            (self.identity,),
        ).fetchone()[0]

    def waiting_count(self):
        return self.connection.execute(
            """
            SELECT COUNT(*) FROM nankai_reports r JOIN nankai_groups g
            ON r.identity=g.identity AND r.group_key=g.group_key AND r.generation=g.generation
            WHERE r.identity=? AND g.state='active' AND r.state IN ('pending','done')
        """,
            (self.identity,),
        ).fetchone()[0]

    # Named queries shared by accept, due, complete, fail and repair_saved.

    def _group(self, group_key):
        return self.connection.execute(
            """
            SELECT * FROM nankai_groups WHERE identity=? AND group_key=?
        """,
            (self.identity, group_key),
        ).fetchone()

    def _current_pages(self, group_key, generation, columns='*'):
        """The live pages of a group's generation, in page order."""
        return self.connection.execute(
            f"""
            SELECT {columns} FROM nankai_reports
            WHERE identity=? AND group_key=? AND generation=? AND state IN ('pending','done')
            ORDER BY page
        """,
            (self.identity, group_key, generation),
        ).fetchall()

    def _touch_group(self, group_key, now):
        self.connection.execute(
            """
            UPDATE nankai_groups SET last_seen=MAX(last_seen,?) WHERE identity=? AND group_key=?
        """,
            (now, self.identity, group_key),
        )

    def _touch_page(self, key, now):
        self.connection.execute(
            """
            UPDATE nankai_reports SET last_seen=MAX(last_seen,?) WHERE identity=? AND report_key=?
        """,
            (now, self.identity, key),
        )

    def _restore_text(self, key, text):
        self.connection.execute(
            """
            UPDATE nankai_reports SET text=? WHERE identity=? AND report_key=?
        """,
            (text, self.identity, key),
        )

    def _delete_page(self, key):
        self.connection.execute(
            """
            DELETE FROM nankai_reports WHERE identity=? AND report_key=?
        """,
            (self.identity, key),
        )

    def _close_pending(self, group_key):
        self.connection.execute(
            """
            UPDATE nankai_reports SET state='done' WHERE identity=? AND group_key=? AND state='pending'
        """,
            (self.identity, group_key),
        )

    def _supersede(self, classification, issued, information):
        parameters = (self.identity, self.identity, classification, issued, issued, information)
        self.connection.execute(
            """
            UPDATE nankai_reports SET state='superseded'
            WHERE identity=? AND state IN ('pending','done') AND group_key IN (
                SELECT group_key FROM nankai_groups
                WHERE identity=? AND classification=? AND state='active'
                AND (issued_at<? OR (issued_at=? AND information_type<?)))
        """,
            parameters,
        )
        self.connection.execute(
            """
            UPDATE nankai_groups SET state='superseded',deadline=NULL
            WHERE identity=? AND classification=? AND state='active'
            AND (issued_at<? OR (issued_at=? AND information_type<?))
        """,
            (self.identity, classification, issued, issued, information),
        )

    def accept(self, report, now):
        now = finite_timestamp(now)
        try:
            metadata = _metadata(report)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 'immediate'
        key = report_key(report)
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            known = self._group(metadata.group_key)
            # Never turn a page already saved in the Outbox (sent or not) into
            # a second publication.
            if self.outbox.refresh_in_transaction(key, now):
                return self._accept_saved(known, metadata, now)
            outcome = self._seen_outcome(key, known, metadata, now)
            if outcome is not None:
                return outcome
            return self._collect(report, key, known, metadata, now)

    def _accept_saved(self, known, metadata, now):
        """A page already saved in the Outbox on its own: mark the entire issuance as legacy.

        This holds even if its other pages were buffered before the saved one
        arrived.
        """
        group, issued, information = metadata.group_key, metadata.issued_at, metadata.information
        if known is not None and known['state'] == 'failed':
            return 'duplicate'  # A page already saved singly after a failed summary.
        self._supersede(metadata.classification, issued, information)
        self._store_group(group, issued, metadata.classification, information, metadata.serial, metadata.total, now)
        self.connection.execute(
            """
            UPDATE nankai_groups SET legacy=1,state='done',deadline=NULL WHERE identity=? AND group_key=?
        """,
            (self.identity, group),
        )
        self._close_pending(group)
        return 'duplicate'

    def _seen_outcome(self, key, known, metadata, now):
        """The outcome for a page that is already decided, or None to collect it."""
        group, issued, information = metadata.group_key, metadata.issued_at, metadata.information
        if known is not None and (known['legacy'] or known['state'] in ('superseded', 'cancelled', 'expired')):
            self._touch_group(group, now)
            return 'duplicate'
        obsolete = self.connection.execute(
            """
            SELECT 1 FROM nankai_groups
            WHERE identity=? AND classification=?
            AND (issued_at>? OR (issued_at=? AND information_type>?)) LIMIT 1
        """,
            (self.identity, metadata.classification, issued, issued, information),
        ).fetchone()
        if obsolete:
            return 'duplicate'
        existing = self.connection.execute(
            """
            SELECT * FROM nankai_reports WHERE identity=? AND report_key=?
        """,
            (self.identity, key),
        ).fetchone()
        if (
            existing is not None
            and known is not None
            and existing['group_key'] == group
            and existing['generation'] == known['generation']
            and existing['state'] in ('pending', 'done')
        ):
            self._touch_page(key, now)
            self._touch_group(group, now)
            return 'duplicate'
        if known is not None and known['state'] == 'failed':
            self._touch_group(group, now)
            return 'page'  # This text could not be summarized: post new pages singly.
        return None

    def _collect(self, report, key, known, metadata, now):
        group, issued, information, page = metadata.group_key, metadata.issued_at, metadata.information, metadata.page
        classification = metadata.classification
        generation = known['generation'] if known is not None else 0
        conflict = self.connection.execute(
            """
            SELECT 1 FROM nankai_reports
            WHERE identity=? AND group_key=? AND generation=? AND page=? AND state IN ('pending','done')
        """,
            (self.identity, group, generation, page),
        ).fetchone()
        if known is not None and known['state'] == 'done' and not conflict:
            # A completed issuance has every page; one missing here was
            # removed as damaged and must not be collected again.
            self._touch_group(group, now)
            return 'duplicate'
        released = self.connection.execute(
            """
            SELECT COUNT(*) FROM nankai_reports r JOIN nankai_groups g
            ON r.identity=g.identity AND r.group_key=g.group_key
            WHERE r.identity=? AND r.state='pending' AND (
                (g.classification=? AND g.state='active'
                 AND (g.issued_at<? OR (g.issued_at=? AND g.information_type<?)))
                OR (g.group_key=? AND ?))
        """,
            (self.identity, classification, issued, issued, information, group, bool(conflict)),
        ).fetchone()[0]
        if self.outbox.pending_count() - released >= self.outbox.max_pending:
            return 'full'
        self._supersede(classification, issued, information)
        self._store_group(group, issued, classification, information, metadata.serial, metadata.total, now)
        if conflict:
            generation += 1
            self._restart(group, generation, information, now)
        self.connection.execute(
            """
            INSERT INTO nankai_reports
                (identity,report_key,group_key,generation,page,text,nmea,received_ms,created_at,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,?,?,'pending')
            ON CONFLICT(identity,report_key) DO UPDATE SET
                group_key=excluded.group_key,generation=excluded.generation,page=excluded.page,
                text=excluded.text,nmea=excluded.nmea,received_ms=excluded.received_ms,
                created_at=excluded.created_at,last_seen=excluded.last_seen,state='pending'
        """,
            (
                self.identity,
                key,
                group,
                generation,
                page,
                report.text_information,
                report.nmea,
                metadata.received_ms,
                now,
                now,
            ),
        )
        return 'buffered'

    def _restart(self, group, generation, information, now):
        """A conflicting page starts a fresh receive cycle.

        Keep prior signed batches, but give the new generation its own missing-
        page notification and fixed lifetime, even after completion.
        """
        self.connection.execute(
            """
            UPDATE nankai_reports SET state='superseded'
            WHERE identity=? AND group_key=? AND state IN ('pending','done')
        """,
            (self.identity, group),
        )
        self.connection.execute(
            """
            UPDATE nankai_groups SET generation=?,state='active',first_at=?,deadline=?,notified=0
            WHERE identity=? AND group_key=?
        """,
            (generation, now, now if information == 2 else now + self.wait_seconds, self.identity, group),
        )

    def _store_group(self, key, issued, classification, information, serial, total, now):
        self.connection.execute(
            """
            INSERT INTO nankai_groups
                (identity,group_key,issued_at,classification,information_type,serial,total,
                 first_at,deadline,last_seen,state)
            VALUES (?,?,?,?,?,?,?,?,?,?,'active')
            ON CONFLICT(identity,group_key) DO UPDATE SET last_seen=MAX(last_seen,excluded.last_seen)
        """,
            (
                self.identity,
                key,
                issued,
                classification,
                information,
                serial,
                total,
                now,
                now if information == 2 else now + self.wait_seconds,
                now,
            ),
        )

    def repair_saved(self):
        """Restore or remove damaged pages that due() and fail() no longer read.

        A damaged text column is restored from the saved frame; a page whose
        frame is damaged is removed so backups still verify. Returns how many
        pages were removed.
        """
        removed = 0
        damaged = set()
        with self.connection:
            groups = {
                group['group_key']: group
                for group in self.connection.execute(
                    """
                SELECT * FROM nankai_groups WHERE identity=?
            """,
                    (self.identity,),
                )
            }
            rows = self.connection.execute(
                """
                SELECT * FROM nankai_reports WHERE identity=? AND state!='pending'
            """,
                (self.identity,),
            ).fetchall()
            for row in rows:
                group = groups.get(row['group_key'])
                if group is None:
                    continue
                try:
                    text = _stored_text(row, group)
                except ValueError:
                    self._delete_page(row['report_key'])
                    damaged.add(row['group_key'])
                    removed += 1
                    continue
                if text != row['text']:
                    self._restore_text(row['report_key'], text)
            # An active collection must keep a current page; with none left,
            # close it as failed so later pages are still posted singly.
            for group_key in damaged:
                self.connection.execute(
                    """
                    UPDATE nankai_groups SET state='failed',deadline=NULL
                    WHERE identity=? AND group_key=? AND state='active'
                    AND NOT EXISTS (
                        SELECT 1 FROM nankai_reports r
                        WHERE r.identity=nankai_groups.identity AND r.group_key=nankai_groups.group_key
                        AND r.generation=nankai_groups.generation AND r.state IN ('pending','done'))
                """,
                    (self.identity, group_key),
                )
        return removed

    def due(self, now):
        now = finite_timestamp(now)
        with self.connection:
            self._maintain(now)
            groups = self.connection.execute(
                """
                SELECT g.* FROM nankai_groups g
                WHERE identity=? AND state='active'
                AND (information_type=2 OR (notified=0 AND deadline<=?) OR total=(
                    SELECT COUNT(*) FROM nankai_reports r
                    WHERE r.identity=g.identity AND r.group_key=g.group_key
                    AND r.generation=g.generation AND r.state IN ('pending','done')))
                ORDER BY first_at,group_key
            """,
                (self.identity, now),
            ).fetchall()
            for group in groups:
                rows = self._current_pages(group['group_key'], group['generation'])
                if rows:
                    return self._batch(group, rows)
        return None

    def _batch(self, group, rows):
        mode = (
            'cancelled' if group['information_type'] == 2 else 'complete' if len(rows) == group['total'] else 'missing'
        )
        keys = tuple(row['report_key'] for row in rows)
        texts: list[bytes] = []
        damaged = False
        for row in rows:
            try:
                text = _stored_text(row, group)
            except ValueError:
                damaged = True  # In every mode the summary then fails, and fail() removes the page.
                break
            if text != row['text']:
                # Only the text column is damaged: restore it from the saved frame.
                self._restore_text(row['report_key'], text)
            texts.append(text)
        body = None if damaged else b''.join(texts)
        key = hashlib.sha256(('nankai:' + group['group_key'] + ':' + mode + ':' + ':'.join(keys)).encode()).hexdigest()
        return NankaiBatch(
            key,
            group['group_key'],
            group['generation'],
            keys,
            tuple((row['nmea'], row['received_ms']) for row in rows),
            tuple(row['page'] for row in rows),
            body,
            group['issued_at'],
            group['classification'],
            group['information_type'],
            group['serial'],
            group['total'],
            mode,
            bool(group['batches']),
            group['first_at'],
        )

    def complete(self, batch, events, now, thread=None):
        """Commit the signed summary (its events, as outbox.check_events) and close its pages in one transaction.

        ``thread`` (outbox.PostThread) is recorded only when the post's events are saved.
        """
        now = finite_timestamp(now)
        events = check_events(batch.key, events)
        with self.connection:
            self._maintain(now)
            self.outbox.maintain_in_transaction(now)
            group = self._group(batch.group_key)
            if group is None or group['state'] != 'active' or group['generation'] != batch.generation:
                return 'stale'
            rows = self._current_pages(batch.group_key, batch.generation, 'report_key,state')
            if tuple(row['report_key'] for row in rows) != batch.report_keys or (
                batch.mode == 'missing' and group['notified']
            ):
                return 'stale'
            existing = self.outbox.has_event(batch.key)
            released = sum(row['state'] == 'pending' for row in rows)
            if not existing and self.outbox.pending_count() - released >= self.outbox.max_pending:
                return 'full'
            if not existing:
                self.outbox.insert_events_in_transaction(events, now, thread)
            self.connection.execute(
                """
                UPDATE nankai_reports SET state='done'
                WHERE identity=? AND group_key=? AND generation=? AND state='pending'
            """,
                (self.identity, batch.group_key, batch.generation),
            )
            self.connection.execute(
                """
                UPDATE nankai_groups SET deadline=NULL,notified=1,batches=batches+1,state=?
                WHERE identity=? AND group_key=?
            """,
                (
                    'active' if batch.mode == 'missing' else 'cancelled' if batch.mode == 'cancelled' else 'done',
                    self.identity,
                    batch.group_key,
                ),
            )
            return 'duplicate' if existing else 'queued'

    def fail(self, batch, sign, now):
        """Give up a text that cannot be summarized; post its new pages one by one.

        sign(row) returns the events of its post (outbox.check_events), or None to drop a page. Pages
        a missing-page notice already listed stay saved for deduplication but
        are not posted again; later pages are posted singly (accept returns
        'page'). A damaged text column is restored from the saved frame; a page
        whose frame is damaged is removed so backups still verify.
        Returns how many unpublished pages were removed.
        """
        now = finite_timestamp(now)
        removed = 0
        with self.connection:
            group = self._group(batch.group_key)
            for row in self._current_pages(batch.group_key, batch.generation):
                try:
                    text = _stored_text(row, group)
                except ValueError:
                    self._delete_page(row['report_key'])
                    removed += row['state'] == 'pending'
                    continue
                if text != row['text']:
                    self._restore_text(row['report_key'], text)
                if row['state'] == 'pending':
                    signed = sign(dict(row, text=text))
                    if signed is not None:
                        self.outbox.save_in_transaction(row['report_key'], signed, now)
            self._close_pending(batch.group_key)
            self.connection.execute(
                """
                UPDATE nankai_groups SET state='failed',deadline=NULL WHERE identity=? AND group_key=?
            """,
                (self.identity, batch.group_key),
            )
        return removed


def _heading(batch, marker=''):
    metadata = SimpleNamespace(
        report_classification_no=batch.classification,
        report_classification=report_classification[batch.classification],
        information_type_no=batch.information,
        information_type=information_type[batch.information],
    )
    at = datetime.fromtimestamp(batch.issued_at, UTC).astimezone(JST)
    return [
        marker + report_header(metadata, '南海トラフ地震関連情報'),
        f'情報種別：{information_serial_code[batch.serial]}',
        f'発表時刻：{at.month}月{at.day}日 {at:%H:%M} JST',
        '',
    ]


def _hashtags(batch):
    return ('QZSS', '南海トラフ') + (('訓練',) if batch.classification == 7 else ())


def nankai_page_message(batch, page, text, nmea):
    """One saved page of a text that could not be summarized, with its issuance."""
    lines = _heading(batch)
    lines.append(f'本文をまとめられなかったため、{page}/{batch.total}ページ目を個別に投稿します。')
    # A single page may cut a multibyte character at either end.
    fragment = text.replace(b'\0', b'').decode('utf-8', 'ignore')
    if fragment.strip():
        lines.extend(('', fragment))
    return post_message('\n'.join(lines), (nmea,), hashtags=_hashtags(batch))


def late_page_message(report):
    """A page that arrived after its text's summary failed, without the decoder's assembly."""
    metadata = _metadata(report)
    return nankai_page_message(metadata, metadata.page, report.text_information, report.nmea)


def nankai_summary(batch):
    """Publish only a complete text, keeping every original page for inspection."""
    if batch.body is None:
        raise ValueError('A saved page of this text is damaged')
    marker = '【本文未受信】' if batch.mode == 'missing' else '【追加更新】' if batch.update else ''
    lines = _heading(batch, marker)
    if batch.mode == 'cancelled':
        lines.append('この情報は取り消されました。')
    elif batch.mode == 'missing':
        lines.append(f'本文を受信できていません（受信{len(batch.pages)}/{batch.total}ページ）。')
        missing = '、'.join(str(page) for page in range(1, batch.total + 1) if page not in batch.pages)
        lines.append('不足ページ：' + missing)
    elif batch.mode == 'complete' and batch.pages == tuple(range(1, batch.total + 1)):
        # NUL denotes no character. Decode after joining all page bytes, never
        # discard an incomplete multibyte character at an individual boundary.
        try:
            lines.append(batch.body.replace(b'\0', b'').decode('utf-8'))
        except UnicodeDecodeError:
            lines.append('全ページを受信しましたが、本文の文字コードを読み取れませんでした。')
    else:
        raise ValueError('A complete Nankai text requires every page')
    return post_message('\n'.join(lines), (nmea for nmea, _ in batch.entries), hashtags=_hashtags(batch))


def _stored_frame(sentence, received_ms):
    """Validate stored raw fields without instantiating the global assembler."""
    validate_nmea(sentence)
    data = bytes.fromhex(sentence.split(',')[2].split('*')[0] + '0')
    value = int.from_bytes(data, 'big')

    def bits(offset, width):
        return (value >> (256 - offset - width)) & ((1 << width) - 1)

    crc = 0
    for bit in range(226):
        carry = (crc >> 23) ^ bits(bit, 1)
        crc = (crc << 1) & 0xFFFFFF
        if carry:
            crc ^= 0x864CFB
    if (
        bits(0, 8) not in (0x53, 0x9A, 0xC6)
        or bits(8, 6) != 43
        or bits(17, 4) != 4
        or bits(214, 6) != 1
        or crc != bits(226, 24)
    ):
        raise ValueError('Invalid stored Nankai frame')
    received = datetime.fromtimestamp(received_ms / 1000, UTC)
    month, day, hour, minute = bits(21, 4), bits(25, 5), bits(30, 5), bits(35, 6)
    year = received.year + (1 if received.month - month > 6 else -1 if month - received.month > 6 else 0)
    if month == 2 and day == 29 and not isleap(year):
        candidates = [candidate for candidate in range(max(1, year - 8), min(9999, year + 8) + 1) if isleap(candidate)]
        year = min(
            candidates, key=lambda candidate: abs(datetime(candidate, 2, 29, hour, minute, tzinfo=UTC) - received)
        )
    issued = datetime(year, month, day, hour, minute, tzinfo=UTC)
    classification, information, serial, page, total = bits(14, 3), bits(41, 2), bits(53, 4), bits(201, 6), bits(207, 6)
    raw = data[1:27] + bytes((data[27] & 0xF0,))
    key = hashlib.sha256(b'DCR:NankaiTroughEarthquake:' + raw).hexdigest()
    return (
        _group_key(issued, classification, information, serial, total),
        key,
        issued.timestamp(),
        classification,
        information,
        serial,
        page,
        total,
        bytes(bits(57 + index * 8, 8) for index in range(18)),
    )


def _stored_text(row, group):
    """Return a saved page's text from its frame, which must match the row and group."""
    try:
        derived = _stored_frame(row['nmea'], row['received_ms'])
    except Exception as error:
        raise ValueError('Cannot read stored Nankai report') from error
    expected = (
        row['group_key'],
        row['report_key'],
        group['issued_at'],
        group['classification'],
        group['information_type'],
        group['serial'],
        row['page'],
        group['total'],
    )
    if derived[:-1] != expected:
        raise ValueError('Stored Nankai report does not match its identity or group')
    return derived[-1]


def _check_stored(row, group):
    if _stored_text(row, group) != row['text']:
        raise ValueError('Stored Nankai report does not match its identity or group')


STORAGE_COLUMNS = {
    'nankai_groups': {
        'identity',
        'group_key',
        'issued_at',
        'classification',
        'information_type',
        'serial',
        'total',
        'first_at',
        'deadline',
        'last_seen',
        'generation',
        'notified',
        'batches',
        'legacy',
        'state',
    },
    'nankai_reports': {
        'identity',
        'report_key',
        'group_key',
        'generation',
        'page',
        'text',
        'nmea',
        'received_ms',
        'created_at',
        'last_seen',
        'state',
    },
}


def _check_schema(connection):
    """Whether the collection tables exist; raise when they are incomplete or unknown."""
    version = connection.execute("SELECT value FROM metadata WHERE name='nankai_schema_version'").fetchone()
    tables = {
        row[0]
        for row in connection.execute("""
        SELECT name FROM sqlite_master WHERE type='table' AND name IN ('nankai_groups','nankai_reports')
    """)
    }
    if version is None and not tables:
        return False
    if version is None or version[0] not in ('1', SCHEMA_VERSION) or tables != {'nankai_groups', 'nankai_reports'}:
        raise ValueError('Invalid Nankai collection schema')
    for table, required in STORAGE_COLUMNS.items():
        schema = list(connection.execute(f'PRAGMA table_info({table})'))
        primary = tuple(row['name'] for row in sorted(schema, key=lambda row: row['pk']) if row['pk'])
        if not required.issubset({row['name'] for row in schema}) or primary != (
            'identity',
            'group_key' if table == 'nankai_groups' else 'report_key',
        ):
            raise ValueError('Invalid Nankai collection columns or primary key')
    return True


def _check_group(row):
    if (
        not isinstance(row['identity'], str)
        or not row['identity']
        or row['state'] not in GROUP_STATES
        or row['classification'] not in (1, 2, 3, 7)
        or row['information_type'] not in (0, 1, 2)
        or row['serial'] not in (1, 2, 3, 4, 5, 6, 15)
        or not 1 <= row['total'] <= 63
        or row['notified'] not in (0, 1)
        or row['legacy'] not in (0, 1)
        or any(not isinstance(row[name], int) or row[name] < 0 for name in ('generation', 'batches'))
    ):
        raise ValueError('Invalid Nankai group')
    for name in ('issued_at', 'first_at', 'last_seen'):
        finite_timestamp(row[name])
    try:
        issued = datetime.fromtimestamp(row['issued_at'], UTC)
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError('Invalid Nankai issue time') from error
    if row['group_key'] != _group_key(
        issued, row['classification'], row['information_type'], row['serial'], row['total']
    ):
        raise ValueError('Invalid Nankai group identity')
    if row['deadline'] is not None:
        finite_timestamp(row['deadline'])
    if (
        (row['state'] != 'active' and row['deadline'] is not None)
        or (row['state'] == 'active' and not row['notified'] and row['deadline'] is None)
        or (row['deadline'] is not None and row['deadline'] < row['first_at'])
    ):
        raise ValueError('Invalid Nankai deadline')


def _check_report(row, group):
    if (
        group is None
        or row['state'] not in REPORT_STATES
        or not isinstance(row['received_ms'], int)
        or not isinstance(row['generation'], int)
        or not 0 <= row['generation'] <= group['generation']
    ):
        raise ValueError('Invalid stored Nankai report')
    for name in ('created_at', 'last_seen'):
        finite_timestamp(row[name])
    _check_stored(row, group)


def validate_storage(connection):
    """Validate optional persisted collections when creating or restoring backups."""
    if not _check_schema(connection):
        return
    groups = {}
    for row in connection.execute('SELECT * FROM nankai_groups'):
        _check_group(row)
        groups[(row['identity'], row['group_key'])] = row
    slots = set()
    counts: dict[tuple, int] = {}
    for row in connection.execute('SELECT * FROM nankai_reports'):
        group_id = (row['identity'], row['group_key'])
        _check_report(row, groups.get(group_id))
        if row['state'] in ('pending', 'done'):
            slot = (*group_id, row['page'])
            if slot in slots or row['generation'] != groups[group_id]['generation']:
                raise ValueError('Duplicate Nankai page slot or old generation')
            slots.add(slot)
            counts[group_id] = counts.get(group_id, 0) + 1
        if row['state'] == 'pending' and groups[group_id]['state'] != 'active':
            raise ValueError('Invalid pending Nankai collection')
    for key, group in groups.items():
        if group['state'] == 'active' and not counts.get(key):
            raise ValueError('Active Nankai collection has no current pages')
