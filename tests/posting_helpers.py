"""Shared expectations for signed post metadata and formatter suffixes."""

from shirasu.reports.publication import message_hashtags
from shirasu.reports.tags import report_hashtags


def hashtag_tags(event):
    return [['t', value] for value in message_hashtags(event.content())]


def display_tags(event):
    """The hashtag and image tags clients display; the machine-readable tags follow them."""
    tags = [tag.to_vec() for tag in event.tags()]
    shown = [tag for tag in tags if tag[0] in ('t', 'imeta')]
    if tags[: len(shown)] != shown:
        raise AssertionError('Machine tags must follow the hashtag and image tags')
    return shown


def machine_tags(event):
    return [tag.to_vec() for tag in event.tags() if tag.to_vec()[0] not in ('t', 'imeta')]


def image_tags(event):
    return [tag.to_vec() for tag in event.tags() if tag.to_vec()[0] == 'imeta']


def post_footer(report):
    return ' '.join('#' + value for value in report_hashtags(report))


def seed_sent(box, key, event_json, event_id, created_at, now):
    """Save an already published event in an Outbox, without replacing a queued one."""
    with box.connection:
        cursor = box.connection.execute(
            """
            INSERT OR IGNORE INTO events
                (identity, key, event_json, event_id, state,
                 created_at, last_seen, next_attempt_at, sent_at)
            VALUES (?, ?, ?, ?, 'sent', ?, ?, ?, ?)
        """,
            (box.identity, key, event_json, event_id, created_at, now, created_at, created_at),
        )
        return bool(cursor.rowcount)
