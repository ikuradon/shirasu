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


def receiving(snapshot, now):
    """Whether gpsd is connected and reports (null messages included) keep arriving."""
    state = snapshot['status']
    return bool(state.get('gpsd_connected') and 0 <= now - state.get('last_received', 0) < HEARTBEAT_STALE_SECONDS)


def public_state(snapshot, now):
    """The receiver's state for the public status event: ok, degraded or down.

    ok is exactly ``healthy``. down means reports cannot come in or go out at
    all: gpsd is disconnected, nothing was received within the stale limit, or
    no relay is connected. Every other unhealthy state (an unresolved delivery
    error, a report pending too long) is degraded. A stopped receiver sends
    nothing, so readers must treat a missing or old event as unknown.
    """
    if healthy(snapshot, now):
        return 'ok'
    if not receiving(snapshot, now) or not snapshot['status'].get('relay_connected'):
        return 'down'
    return 'degraded'
