"""The NIP-28 public channel the receiver posts to (docs/design/nip28-channel.md).

A post goes to the channel as a kind 42 copy of its kind 1 event: the same
content, created_at and tags, after the channel's ``e`` root tag. Normal
reports go to both kinds; test and training reports only to the channel.
"""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit


CREATE_KIND = 40
METADATA_KIND = 41
MESSAGE_KIND = 42
NAME = 'しらす'
ABOUT = (
    'みちびき（QZSS）の災危通報を受信して流す非公式のボットのチャンネル。'
    '通常の通報に加えて、訓練・試験の通報もここに流します。'
    'https://shirasu.yabu.me/'
)
PICTURE = 'https://shirasu.yabu.me/icon-1024.png'
# The post is a test or training post when its own tags say so: the #訓練 hashtag
# of its footer (reports.publication.report_hashtags) or the machine flag the
# same rule adds (reports.tags: shirasu.flag training).
TRAINING_TAGS = (['t', '訓練'], ['l', 'training', 'shirasu.flag'])


@dataclass(frozen=True)
class Channel:
    """The channel's kind 40 event ID and the relay hint of its ``e`` tag ('' for none)."""

    event_id: str
    relay: str = ''

    def __post_init__(self):
        channel_id(self.event_id)
        if self.relay:
            relay_hint(self.relay)

    def root_tag(self):
        """NIP-28's tag of a channel message: ["e", <channel id>, <relay>, "root"]."""
        return ['e', self.event_id, self.relay, 'root']


def channel_id(value):
    """A kind 40 event ID: 64 lowercase hexadecimal characters."""
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('SHIRASU_CHANNEL_ID must be the 64-character lowercase hex ID of the kind 40 event')
    return value


def public_relay(url):
    """The relay URL when it can be published: ws or wss, without user information or query."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ('ws', 'wss') or not parts.hostname or '@' in parts.netloc or parts.query:
        return None
    return parts.geturl()


def relay_hint(value):
    relay = public_relay(value) if isinstance(value, str) else None
    if relay is None:
        raise ValueError('SHIRASU_CHANNEL_RELAY must be a ws:// or wss:// URL without user information or query')
    return relay


def default_relay(relay_urls):
    """The first configured relay that can be published, or '' (the hint is optional)."""
    for url in relay_urls.split(','):
        relay = public_relay(url) if url.strip() else None
        if relay is not None:
            return relay
    return ''


def channel_from_settings(values, relay_urls):
    """The Channel of SHIRASU_CHANNEL_ID, or None to post kind 1 only as before."""
    value = values.get('SHIRASU_CHANNEL_ID')
    if value is None or not str(value).strip():
        return None
    relay = values.get('SHIRASU_CHANNEL_RELAY')
    relay = relay_hint(str(relay)) if relay is not None and str(relay).strip() else default_relay(relay_urls)
    return Channel(channel_id(str(value).strip()), relay)


def channel_content(relay_urls):
    """The kind 40 content (NIP-28: name, about, picture, relays), with only publishable relays."""
    relays = [relay for relay in (public_relay(url) for url in relay_urls.split(',') if url.strip()) if relay]
    return json.dumps(
        {'name': NAME, 'about': ABOUT, 'picture': PICTURE, 'relays': relays},
        ensure_ascii=False,
        separators=(',', ':'),
    )


def is_training(tags):
    """Whether a post's tags (lists of strings) mark it as a test or training post."""
    return any(list(tag[: len(wanted)]) == wanted for tag in tags for wanted in TRAINING_TAGS)
