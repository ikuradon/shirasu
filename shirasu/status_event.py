"""Publish the receiver's public status as one replaceable Nostr event (kind 30078).

This is separate from the outbox: the event is never saved, deduplicated or
retried, and its outcome never changes a report's delivery state or the health
check. A failed send waits for the next interval and is only logged and counted
(``status_event_failures`` in the saved status, exported as a metric).

It does share the receiver's Nostr client and relay connections, and reading
the saved status and signing run briefly on the event loop; waiting for the
relay's answer does not hold back report delivery.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
from pathlib import Path

from shirasu.health import public_state


logger = logging.getLogger('shirasu.status_event')

STATUS_KIND = 30078
STATUS_IDENTIFIER = 'shirasu/status'
# Every 5 minutes, changed or not: readers call the status unknown after 15
# minutes without an event, so two sends may be lost before that happens.
STATUS_INTERVAL_SECONDS = 300
# The first send waits for gpsd and the relay to connect after a start.
STATUS_FIRST_DELAY_SECONDS = 60
STATUS_SEND_TIMEOUT_SECONDS = 30
PACKAGE_DIR = Path(__file__).resolve().parent


def receiver_version(root=PACKAGE_DIR):
    """The first 12 hex digits of a SHA-256 over the package's .py files (relative names and contents).

    The receiver has no release number of its own; this changes exactly when its code does.
    It is public: anyone can compare it with a hash of published source, and a
    privately changed build shows a value no published commit has. Linked files
    are left out, so nothing outside the package directory is read.
    """
    digest = hashlib.sha256()
    try:
        for path in sorted(root.rglob('*.py')):
            if path.is_symlink():
                continue
            digest.update(path.relative_to(root).as_posix().encode() + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return 'unknown'
    return digest.hexdigest()[:12]


def status_content(state, last_received, pending, version):
    """The event content: only these four fields, nothing that names the host, a path or an error."""
    minute = None
    if isinstance(last_received, (int, float)) and last_received > 0:
        minute = int(last_received // 60 * 60)
    return json.dumps(
        {'state': state, 'last_received_at': minute, 'pending': int(pending), 'version': version},
        separators=(',', ':'),
        sort_keys=True,
    )


class StatusPublisher:
    """Send the status every interval through the receiver's Nostr client, ignoring the outbox."""

    def __init__(
        self,
        nostr,
        service,
        version,
        *,
        interval=STATUS_INTERVAL_SECONDS,
        first_delay=STATUS_FIRST_DELAY_SECONDS,
    ):
        self.nostr = nostr
        self.service = service
        self.version = version
        self.interval = interval
        self.first_delay = first_delay

    def content(self):
        now = self.service.clock()
        # The saved status, as the health check and the metrics read it, so the
        # public state never disagrees with them (it lags the live state by up
        # to one monitor pass, about 10 seconds).
        snapshot = self.service.outbox.snapshot(now)
        return status_content(
            public_state(snapshot, now),
            snapshot['status'].get('last_received'),
            snapshot['counts']['pending'],
            self.version,
        )

    async def publish_once(self):
        """Send one status event; True when a relay accepted it.

        Any Exception from reading the status, signing or sending counts as a
        failure; cancellation is not caught.
        """
        state = self.service.state
        try:
            event = self.nostr.build_status_event(self.content())
            async with asyncio.timeout(STATUS_SEND_TIMEOUT_SECONDS):
                await self.nostr.send(event)
        except Exception as error:
            state['status_event_failures'] = state.get('status_event_failures', 0) + 1
            logger.warning('Status event not sent: %s: %s', type(error).__name__, error)
            return False
        state['status_event_published'] = self.service.clock()
        logger.debug('Status event sent event=%s', event.id().to_hex())
        return True

    async def run(self, stop):
        """Send after the first delay, then wait the interval after each send ends.

        The interval counts from the end of a send, so a send that times out
        (up to STATUS_SEND_TIMEOUT_SECONDS) makes that gap longer.
        """
        delay = self.first_delay
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
            if stop.is_set():
                return
            await self.publish_once()
            delay = self.interval
