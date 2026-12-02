"""Pure health evaluation shared by the receiver CLI and metrics exporter."""

# A heartbeat, receipt or pending report older than this is stale. The receiver
# compares with <, the backup worker with <=; keep each comparison as it is.
HEARTBEAT_STALE_SECONDS = 90


def delivery_error_active(snapshot):
    """Whether the last delivery error still stands.

    Reports that expired or were rejected leave nothing to send that could
    clear the error, so it is resolved once nothing waits and the relay is
    confirmed connected after the failure.  Their counts remain visible.
    """
    state = snapshot['status']
    if not state.get('last_delivery_error'):
        return False
    return not (
        snapshot.get('counts', {}).get('pending') == 0
        and state.get('relay_connected')
        and state.get('relay_confirmed_at', 0) > state.get('last_delivery_error_at', 0)
    )


def healthy(snapshot, now):
    state = snapshot['status']
    heartbeat = state.get('heartbeat', 0)
    pending_age = snapshot.get('oldest_pending_age_seconds')
    return bool(
        state.get('running')
        and state.get('gpsd_connected')
        and state.get('relay_connected')
        and 0 <= now - heartbeat < HEARTBEAT_STALE_SECONDS
        and 0 <= now - state.get('last_received', 0) < HEARTBEAT_STALE_SECONDS
        and not delivery_error_active(snapshot)
        and (pending_age is None or pending_age < HEARTBEAT_STALE_SECONDS)
    )
