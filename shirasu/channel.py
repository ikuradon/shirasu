"""The NIP-28 public channel the receiver posts to (docs/design/nip28-channel.md).

A post goes to the channel as a kind 42 copy of its kind 1 event: the same
content, created_at and tags, after the channel's ``e`` root tag. Normal
reports go to both kinds; test and training reports only to the channel, as do
repeated marine and weather issuances (docs/design/post-volume.md 2章), which
carry the channel-only flag (CHANNEL_ONLY_TAGS) instead of #訓練.
Which reports are test or training is read from the decoded messages
(is_training_report), not from the post's display tags.
"""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit


CREATE_KIND = 40
MESSAGE_KIND = 42
# The owner-approved name and about (2026-12-06), sent once in the kind 40.
NAME = 'しらす 災危通報'
ABOUT = 'みちびき（QZSS）の災危通報を受信して流す非公式のチャンネル。訓練・試験の通報も流します'
PICTURE = 'https://shirasu.yabu.me/icon-1024.png'
# The tag every channel-only (test or training) post carries, added to the copy
# when the post's own footer could not be made; the site reads it.
TRAINING_TAG = ['t', '訓練']
# NIP-32 label of a repeat posted to the channel only; the site shows such copies.
CHANNEL_ONLY_TAGS = (['L', 'shirasu.flag'], ['l', 'channel-only', 'shirasu.flag'])
# A DCX whose A1 (Message Type) is 0 (Test) but whose CAMF version is unknown or
# does not match the DCX version: the meaning of A1 is not known there.
# False posts it as a normal report (kind 1 and the channel); the owner decides.
UNKNOWN_VERSION_DCX_TEST_IS_TRAINING = False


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


def is_training_report(report):
    """Whether a decoded report is a test or training message (docs/design/nip28-channel.md 1章).

    DCR: Report Classification 7 (訓練／試験). DCX (J-Alert, L-Alert, municipal,
    outside Japan): A1 (Message Type) 0 (Test) with a known CAMF version matching
    the DCX version; with an unknown or mismatched version, see
    UNKNOWN_VERSION_DCX_TEST_IS_TRAINING. Anything else is a normal report.
    Reads only decoder fields and never raises.
    """
    # The image and release packages import this module without the decoder.
    from azarashi.reports import dcr, dcx

    try:
        if isinstance(report, dcr.Base):
            value = report.report_classification_no
            return type(value) is int and value == 7
        if type(report) in (dcx.JAlert, dcx.LAlert, dcx.MTInfo, dcx.OutsideJapan):
            camf = report.camf
            if type(camf.a1) is not int or camf.a1 != 0:
                return False
            known = type(camf.vn) is int and camf.vn in (0, 1) and report.dcx_version == camf.vn
            return True if known else UNKNOWN_VERSION_DCX_TEST_IS_TRAINING
    except Exception:
        return False
    return False


def is_training_post(tags):
    """Whether a post signed before the channel was set is a test or training post, by its tags.

    Only for saved events, whose reports are not decoded again (a Nankai page
    would be replayed into the decoder): the #訓練 hashtag, or the machine flag
    the same rule adds (shirasu.flag training).
    """
    return any(list(tag[:3]) in (TRAINING_TAG, ['l', 'training', 'shirasu.flag']) for tag in tags)


def channel_id(value):
    """A kind 40 event ID: 64 lowercase hexadecimal characters."""
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('SHIRASU_CHANNEL_ID must be the 64-character lowercase hex ID of the kind 40 event')
    return value


def public_relay(url, *, path=False):
    """The relay URL when it can be published, else None.

    ws or wss, without user information, query or fragment. A path may hold a
    token, so it is refused unless ``path`` (a relay the operator named for
    publication in SHIRASU_CHANNEL_RELAY).
    """
    try:
        parts = urlsplit(url.strip())
        hostname = parts.hostname
        parts.port  # noqa: B018 -- raises on a malformed port
    except ValueError:
        return None
    if (
        parts.scheme not in ('ws', 'wss')
        or not hostname
        or '@' in parts.netloc
        or parts.query
        or parts.fragment
        or '?' in url
        or '#' in url
        or (not path and parts.path not in ('', '/'))
    ):
        return None
    return parts.geturl()


def relay_hint(value):
    relay = public_relay(value, path=True) if isinstance(value, str) else None
    if relay is None:
        raise ValueError(
            'SHIRASU_CHANNEL_RELAY must be a ws:// or wss:// URL without user information, query or fragment'
        )
    return relay


def default_relay(relay_urls):
    """The first configured relay that can be published, or '' (the hint is optional)."""
    for url in relay_urls.split(','):
        relay = public_relay(url) if url.strip() else None
        if relay is not None:
            return relay
    return ''


def channel_relay_from_settings(values, relay_urls):
    """SHIRASU_CHANNEL_RELAY, or the first publishable relay of SHIRASU_RELAY_URLS, or ''.

    The relay the site reads: the e tag's hint, and where --create-channel confirms the channel.
    """
    relay = values.get('SHIRASU_CHANNEL_RELAY')
    return relay_hint(str(relay)) if relay is not None and str(relay).strip() else default_relay(relay_urls)


def channel_from_settings(values, relay_urls):
    """The Channel of SHIRASU_CHANNEL_ID, or None to post kind 1 only as before."""
    value = values.get('SHIRASU_CHANNEL_ID')
    if value is None or not str(value).strip():
        return None
    return Channel(channel_id(str(value).strip()), channel_relay_from_settings(values, relay_urls))


def reply_relay_from_settings(values, relay_urls):
    """The relay hint of a follow-up reply's e tag: the channel's, else SHIRASU_CHANNEL_RELAY when set, else ''.

    Without a channel it is never taken from SHIRASU_RELAY_URLS: the hint is published,
    and a relay the operator did not name for publication may be a private one.
    """
    channel = channel_from_settings(values, relay_urls)
    if channel is not None:
        return channel.relay
    relay = values.get('SHIRASU_CHANNEL_RELAY')
    return relay_hint(str(relay)) if relay is not None and str(relay).strip() else ''


def channel_content(relay_urls):
    """The kind 40 content (NIP-28: name, about, picture, relays), with only publishable relays."""
    relays = [relay for relay in (public_relay(url) for url in relay_urls.split(',') if url.strip()) if relay]
    return json.dumps(
        {'name': NAME, 'about': ABOUT, 'picture': PICTURE, 'relays': relays},
        ensure_ascii=False,
        separators=(',', ':'),
    )
