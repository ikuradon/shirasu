"""Expose saved delivery state without relying on the receiver process."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import math
import os
import signal
import threading
import time
from urllib.parse import urlsplit

from shirasu.backup_worker import archive_path, state_healthy
from shirasu.backup_worker import read_status as read_backup_status
from shirasu.common import backup_dir, state_path
from shirasu.health import delivery_error_active, healthy
from shirasu.outbox import read_status


logger = logging.getLogger('shirasu.metrics')


METRICS = {
    'state_readable': ('gauge', 'Whether the saved state could be read.'),
    'healthy': ('gauge', 'Whether the saved state passes the application health check.'),
    'process_running': ('gauge', 'Whether the receiver last recorded itself as running.'),
    'heartbeat_timestamp_seconds': ('gauge', 'Unix time of the last receiver heartbeat.'),
    'last_received_timestamp_seconds': ('gauge', 'Unix time of the last decoded report.'),
    'last_published_timestamp_seconds': ('gauge', 'Unix time of the last acknowledged publication.'),
    'gpsd_connected': ('gauge', 'Whether the receiver last recorded a GPSD connection.'),
    'relay_connected': ('gauge', 'Whether the receiver last recorded a relay connection.'),
    # The outbox counts delivery events: a report is one kind 1 post and, with a
    # channel, its kind 42 copy (or the copy alone for a test or training report).
    'pending_reports': ('gauge', 'Delivery events (posts and channel copies) waiting for acknowledged delivery.'),
    'channel_pending_events': ('gauge', 'Channel copies (kind 42) among the pending delivery events.'),
    'oldest_pending_age_seconds': ('gauge', 'Age of the oldest pending delivery event; zero when empty.'),
    'retrying_head_age_seconds': (
        'gauge',
        'Age of the first pending delivery event while it is retried; zero otherwise.',
    ),
    'delivery_failed': ('gauge', 'Whether an unresolved delivery error is recorded.'),
    'dropped_reports_total': ('counter', 'Reports that could not be saved because the outbox was full.'),
    'expired_reports': ('gauge', 'Expired delivery events still retained in the outbox.'),
    'channel_expired_events': ('gauge', 'Channel copies (kind 42) among the expired delivery events.'),
    'expired_reports_total': (
        'counter',
        'Delivery events given up undelivered at the retry deadline or attempt limit.',
    ),
    'rejected_reports': ('gauge', 'Delivery events permanently refused by every relay, still retained in the outbox.'),
    'channel_rejected_events': ('gauge', 'Channel copies (kind 42) among the rejected delivery events.'),
    'corrupt_reports': ('gauge', 'Saved events quarantined because their signed JSON is damaged.'),
    'signing_failed': ('gauge', 'Whether collection summaries currently cannot be signed.'),
    'fallback_reports_total': ('counter', 'Reports or collections published as plain text after a processing error.'),
    'discarded_reports_total': ('counter', 'Reports that could not be published even as plain text.'),
    'tag_failures_total': ('counter', 'Posts published without machine-readable tags after an error making them.'),
    'thread_failures_total': ('counter', 'Posts published at the top level after an error placing them in a thread.'),
    'volume_failures_total': ('counter', 'Posts published to kind 1 after an error checking whether they repeat.'),
    'channel_only_reports_total': ('counter', 'Repeated marine and weather issuances posted to the channel only.'),
    'status_event_published_timestamp_seconds': (
        'gauge',
        'Unix time a relay last accepted the public status event; zero if never.',
    ),
    'status_event_failures_total': ('counter', 'Public status events that no relay accepted.'),
    'backup_state_readable': ('gauge', 'Whether the saved backup worker state could be read.'),
    'backup_healthy': ('gauge', 'Whether the saved backup worker state passes its health check.'),
    'backup_process_running': ('gauge', 'Whether the backup worker last recorded itself as running.'),
    'backup_heartbeat_timestamp_seconds': ('gauge', 'Unix time of the last backup worker heartbeat.'),
    'backup_last_attempt_timestamp_seconds': (
        'gauge',
        'Unix time of the last backup attempt; zero if never attempted.',
    ),
    'backup_last_success_timestamp_seconds': (
        'gauge',
        'Unix time of the last successful backup; zero if never successful.',
    ),
    'backup_has_success': ('gauge', 'Whether a successful backup has been recorded.'),
    'backup_interval_seconds': ('gauge', 'Interval configured in the running backup worker.'),
    'backup_failed': ('gauge', 'Whether an unresolved backup creation or validation error is recorded.'),
    'backup_retention_failed': ('gauge', 'Whether an unresolved backup retention error is recorded.'),
    'backup_last_file_present': ('gauge', 'Whether the last saved backup names an existing regular archive file.'),
}


def number(value):
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError('Invalid saved metric value')
    return value


class Collector:
    def __init__(self, path, clock=time.time, *, backup_dir=None):
        self.path = path
        self.clock = clock
        self.backup_dir = backup_dir
        self._error = None
        self._backup_error = None
        self._lock = threading.Lock()

    def collect(self):
        values = self.collect_delivery()
        if self.backup_dir is not None:
            values.update(self.collect_backup())
        return values

    def collect_delivery(self):
        values = {'state_readable': 0, 'healthy': 0}
        try:
            now = self.clock()
            snapshot = read_status(self.path, now)
            state = snapshot['status']
            values = {
                'state_readable': 1,
                'healthy': int(healthy(snapshot, now)),
                'process_running': int(bool(state.get('running'))),
                'heartbeat_timestamp_seconds': number(state.get('heartbeat', 0)),
                'last_received_timestamp_seconds': number(state.get('last_received', 0)),
                'last_published_timestamp_seconds': number(state.get('last_published', 0)),
                'gpsd_connected': int(bool(state.get('gpsd_connected'))),
                'relay_connected': int(bool(state.get('relay_connected'))),
                'pending_reports': number(snapshot['counts']['pending']),
                'channel_pending_events': number(snapshot['channel_counts']['pending']),
                'oldest_pending_age_seconds': number(snapshot['oldest_pending_age_seconds'] or 0),
                'retrying_head_age_seconds': number(snapshot['retrying_head_age_seconds']),
                'delivery_failed': int(delivery_error_active(snapshot)),
                'dropped_reports_total': number(state.get('dropped_full', 0)),
                'expired_reports': number(snapshot['counts']['expired']),
                'channel_expired_events': number(snapshot['channel_counts']['expired']),
                'expired_reports_total': number(snapshot['expired_total']),
                'rejected_reports': number(snapshot['counts'].get('rejected', 0)),
                'channel_rejected_events': number(snapshot['channel_counts']['rejected']),
                'corrupt_reports': number(snapshot['counts'].get('corrupt', 0)),
                'signing_failed': int(bool(state.get('last_signing_error'))),
                'fallback_reports_total': number(state.get('text_fallbacks', 0)),
                'discarded_reports_total': number(state.get('discarded_reports', 0)),
                'tag_failures_total': number(state.get('tag_failures', 0)),
                'thread_failures_total': number(state.get('thread_failures', 0)),
                'volume_failures_total': number(state.get('volume_failures', 0)),
                'channel_only_reports_total': number(state.get('channel_only_reports', 0)),
                'status_event_published_timestamp_seconds': number(state.get('status_event_published', 0)),
                'status_event_failures_total': number(state.get('status_event_failures', 0)),
            }
        except Exception as error:
            # Keep the endpoint available so DB failure differs from exporter failure.
            # Do not expose paths, exception messages, identities or report contents.
            error_name = type(error).__name__
            with self._lock:
                if self._error != error_name:
                    logger.warning('Saved state unavailable: %s', error_name)
                self._error = error_name
            return {'state_readable': 0, 'healthy': 0}
        with self._lock:
            if self._error is not None:
                logger.info('Saved state is readable again')
            self._error = None
        return values

    def collect_backup(self):
        try:
            now = number(self.clock())
            state = read_backup_status(self.backup_dir)
            if state is None:
                raise ValueError('Invalid backup worker state')
            # Read one status snapshot and only inspect the named file. Scrapes
            # never validate signatures, create archives or perform maintenance.
            heartbeat = number(state['heartbeat'])
            attempt = state.get('last_attempt')
            success = state.get('last_success')
            interval = number(state['interval_seconds'])
            # Keep all numeric fields representable even when malformed data
            # contains arbitrarily large JSON integers.
            number(state['keep_count'])
            if state.get('next_attempt_at') is not None:
                number(state['next_attempt_at'])
            file_present = archive_path(self.backup_dir, state.get('last_file')) is not None
            values = {
                'backup_state_readable': 1,
                'backup_process_running': int(state['running']),
                'backup_heartbeat_timestamp_seconds': heartbeat,
                'backup_last_attempt_timestamp_seconds': 0 if attempt is None else number(attempt),
                'backup_last_success_timestamp_seconds': 0 if success is None else number(success),
                'backup_has_success': int(success is not None),
                'backup_interval_seconds': interval,
                'backup_failed': int(bool(state.get('last_error'))),
                'backup_retention_failed': int(bool(state.get('retention_error'))),
                'backup_last_file_present': int(file_present),
                # The worker's own check on this same saved snapshot; the
                # persisted interval describes the worker actually running.
                'backup_healthy': int(state_healthy(state, now, interval, file_present)),
            }
        except Exception as error:
            with self._lock:
                if self._backup_error is None:
                    logger.warning('Saved backup state unavailable: %s', type(error).__name__)
                self._backup_error = type(error).__name__
            return {'backup_state_readable': 0, 'backup_healthy': 0}
        with self._lock:
            if self._backup_error is not None:
                logger.info('Saved backup state is readable again')
            self._backup_error = None
        return values

    def render(self):
        lines: list[str] = []
        for name, value in self.collect().items():
            kind, description = METRICS[name]
            name = 'shirasu_' + name
            lines.extend((f'# HELP {name} {description}', f'# TYPE {name} {kind}', f'{name} {value:.17g}'))
        return ('\n'.join(lines) + '\n').encode('utf-8')


class MetricsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, collector):
        self.collector = collector
        super().__init__(address, MetricsHandler)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address


class MetricsHandler(BaseHTTPRequestHandler):
    server: 'MetricsServer'

    def do_GET(self):
        self.respond(include_body=True)

    def do_HEAD(self):
        self.respond(include_body=False)

    def respond(self, include_body):
        path = urlsplit(self.path).path
        content_type = 'text/plain; charset=utf-8'
        if path == '/metrics':
            status = 200
            body = self.server.collector.render()
            content_type = 'text/plain; version=0.0.4; charset=utf-8'
        elif path == '/healthz':
            # This probes the exporter itself; application health is a metric.
            status, body = 200, b'ok\n'
        else:
            status, body = 404, b'not found\n'
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def log_message(self, format, *args):
        # Routine scrapes should not consume Docker log space.
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=9016)
    args = parser.parse_args()
    logging.basicConfig(
        level=os.environ.get('SHIRASU_LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(name)s %(message)s'
    )

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with MetricsServer((args.host, args.port), Collector(state_path(), backup_dir=backup_dir())) as server:
        logger.info('Metrics listening on %s:%s', args.host, server.server_port)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
