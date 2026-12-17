"""Receive QZSS reports and deliver them through a durable Nostr outbox."""

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
import contextlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
import fcntl
import hashlib
import logging
import math
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from azarashi.reports import dcr, dcx
from nostr_sdk import (
    ClientBuilder,
    Event,
    EventBuilder,
    Filter,
    Keys,
    Kind,
    NostrSdkError,
    RelayStatus,
    RelayUrl,
    ReqTarget,
    SignerAuthenticator,
    Tag,
)

from shirasu import configuration
from shirasu.channel import (
    CHANNEL_ONLY_TAGS,
    CREATE_KIND,
    MESSAGE_KIND,
    TRAINING_TAG,
    Channel,
    channel_content,
    channel_from_settings,
    channel_relay_from_settings,
    is_training_post,
    is_training_report,
    reply_relay_from_settings,
)
from shirasu.common import DEFAULT_COLLECTION_WAIT_SECONDS, DEFAULT_STATE_PATH, state_path
from shirasu.images.alt import DEFAULT_IMAGE_ALT, image_alt_text
from shirasu.images.nankai import nankai_topic_entries
from shirasu.images.publication import ImagePublisher, image_entry, with_image
from shirasu.outbox import (
    DEFAULT_DEDUP_SECONDS,
    DEFAULT_MAX_PENDING,
    DEFAULT_RETRY_MAX_AGE_SECONDS,
    MAX_ATTEMPTS,
    Outbox,
    PostThread,
    channel_key,
    report_key,
)
from shirasu.receiver import GpsdReceiver
from shirasu.reports.format import report_message
from shirasu.reports.marine import (
    DEFAULT_MARINE_WAIT_SECONDS,
    MarineCollector,
    image_matches,
    marine_cancellation,
    marine_message,
    marine_summary,
    marine_volume,
    saved_report,
)
from shirasu.reports.nankai import NankaiCollector, late_page_message, nankai_page_message, nankai_summary
from shirasu.reports.publication import message_hashtags, post_message
from shirasu.reports.tags import (
    marine_thread_keys,
    nankai_tags,
    nankai_thread_keys,
    report_hashtags,
    report_tags,
    report_thread_keys,
    typhoon_thread_keys,
    weather_volume,
)
from shirasu.reports.typhoon import TyphoonCollector, typhoon_summary
from shirasu.status_event import STATUS_IDENTIFIER, STATUS_KIND, StatusPublisher, receiver_version


logger = logging.getLogger('shirasu')


_FIND_CONFIG = object()


@dataclass
class Settings:
    secret_key: str = field(repr=False)
    relay_urls: str
    gpsd_host: str
    gpsd_port: int
    state_path: str = DEFAULT_STATE_PATH
    retry_max_age: float = DEFAULT_RETRY_MAX_AGE_SECONDS
    dedup_seconds: float = DEFAULT_DEDUP_SECONDS
    max_pending: int = DEFAULT_MAX_PENDING
    read_timeout: float = 30
    images: ImagePublisher | None = None
    typhoon_wait_seconds: float = DEFAULT_COLLECTION_WAIT_SECONDS
    nankai_wait_seconds: float = DEFAULT_COLLECTION_WAIT_SECONDS
    marine_wait_seconds: float = DEFAULT_MARINE_WAIT_SECONDS
    # The public status event (shirasu.status_event); off unless SHIRASU_STATUS_EVENT=1.
    status_event: bool = False
    # The NIP-28 channel (shirasu.channel) from SHIRASU_CHANNEL_ID; None posts kind 1 only.
    channel: Channel | None = None
    # The relay the site reads, for the channel's e tag and --create-channel's confirmation.
    channel_relay: str = ''
    # The relay hint of follow-up replies (channel.reply_relay_from_settings); may be ''.
    reply_relay: str = ''
    # Post a follow-up as a NIP-10 reply to its first post (docs/design/post-volume.md); SHIRASU_FOLLOW_UP_REPLIES.
    follow_up_replies: bool = True
    # Post repeated marine and weather issuances to the channel only (docs/design/post-volume.md 2章).
    channel_only_repeats: bool = True

    @classmethod
    def load(cls, legacy=_FIND_CONFIG, environ=None, secrets_dir=None):
        """Read the settings; see shirasu.configuration for the sources and their order.

        ``legacy`` is the old config.py module; by default ./config.py is read if it exists.
        """
        if legacy is _FIND_CONFIG:
            legacy = configuration.legacy_config()
        values = configuration.resolve(environ, legacy, secrets_dir)
        get = values.get
        # The field defaults above apply to every setting that is not given.
        settings = cls(
            configuration.required(values, 'SHIRASU_NOSTR_SECRET_KEY'),
            configuration.required(values, 'SHIRASU_RELAY_URLS'),
            configuration.required(values, 'SHIRASU_GPSD_HOST'),
            int(configuration.required(values, 'SHIRASU_GPSD_PORT')),
            state_path=state_path(values),
            retry_max_age=float(get('SHIRASU_RETRY_MAX_AGE_SECONDS', cls.retry_max_age)),
            dedup_seconds=float(get('SHIRASU_DEDUP_SECONDS', cls.dedup_seconds)),
            max_pending=int(get('SHIRASU_MAX_PENDING', cls.max_pending)),
            read_timeout=float(get('SHIRASU_GPSD_READ_TIMEOUT', cls.read_timeout)),
            images=ImagePublisher.from_environment(values),
            typhoon_wait_seconds=float(get('SHIRASU_TYPHOON_WAIT_SECONDS', cls.typhoon_wait_seconds)),
            nankai_wait_seconds=float(get('SHIRASU_NANKAI_WAIT_SECONDS', cls.nankai_wait_seconds)),
            marine_wait_seconds=float(get('SHIRASU_MARINE_WAIT_SECONDS', cls.marine_wait_seconds)),
            status_event=switch(values, 'SHIRASU_STATUS_EVENT', cls.status_event),
            channel=channel_from_settings(values, configuration.required(values, 'SHIRASU_RELAY_URLS')),
            channel_relay=channel_relay_from_settings(values, configuration.required(values, 'SHIRASU_RELAY_URLS')),
            follow_up_replies=switch(values, 'SHIRASU_FOLLOW_UP_REPLIES', cls.follow_up_replies),
            reply_relay=reply_relay_from_settings(values, configuration.required(values, 'SHIRASU_RELAY_URLS')),
            channel_only_repeats=switch(values, 'SHIRASU_CHANNEL_ONLY_REPEATS', cls.channel_only_repeats),
        )
        if (
            not all(math.isfinite(v) for v in (settings.retry_max_age, settings.dedup_seconds, settings.read_timeout))
            or settings.retry_max_age < 0
            or settings.dedup_seconds <= 0
            or settings.max_pending <= 0
            or settings.read_timeout <= 0
        ):
            raise ValueError('Invalid retry, retention, capacity, or read-timeout setting')
        if settings.dedup_seconds < settings.retry_max_age + 60:
            raise ValueError('SHIRASU_DEDUP_SECONDS must exceed SHIRASU_RETRY_MAX_AGE_SECONDS by at least 60 seconds')
        if (
            not math.isfinite(settings.typhoon_wait_seconds)
            or not 1 <= settings.typhoon_wait_seconds <= 300
            or (settings.images and settings.retry_max_age and settings.typhoon_wait_seconds >= settings.retry_max_age)
        ):
            raise ValueError('Typhoon wait must be 1..300 seconds and shorter than the retry lifetime')
        if (
            not math.isfinite(settings.nankai_wait_seconds)
            or not 1 <= settings.nankai_wait_seconds <= 300
            or (settings.retry_max_age and settings.nankai_wait_seconds >= settings.retry_max_age)
        ):
            raise ValueError('Nankai wait must be 1..300 seconds and shorter than the retry lifetime')
        if (
            not math.isfinite(settings.marine_wait_seconds)
            or not 1 <= settings.marine_wait_seconds <= 300
            or (settings.retry_max_age and settings.marine_wait_seconds >= settings.retry_max_age)
        ):
            raise ValueError('Marine wait must be 1..300 seconds and shorter than the retry lifetime')
        if not settings.retry_max_age:
            logger.warning(
                'SHIRASU_RETRY_MAX_AGE_SECONDS is 0: the retry time limit is disabled; an undelivered '
                'report is still given up after %s failed attempts',
                MAX_ATTEMPTS,
            )
        return settings


def switch(values, name, default):
    """An on/off setting: 1 or 0 (true/false, yes/no, on/off also accepted)."""
    value = values.get(name)
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError(f'{name} must be 1 or 0')


@contextmanager
def daemon_lock(path):
    lock = Path(str(path) + '.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another shirasu process is using this state database') from error
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class DeliveryError(Exception):
    """No relay confirmed delivery; retry the same signed event."""


class RejectedError(DeliveryError):
    """Every configured relay refused the event in a way resending cannot fix.

    With the current relay settings, sending the same signed event again gets
    the same answer; blocked: or restricted: may change only if the relay's own
    registration or permissions change.
    """


# NIP-01 OK prefixes that the same signed event gets again on every resend.
PERMANENT_REJECTIONS = ('invalid', 'pow', 'blocked', 'restricted')
REPAIR_INTERVAL_SECONDS = 300


def is_permanent_rejection(reason):
    code, separator, _ = reason.partition(':')
    return bool(separator) and code in PERMANENT_REJECTIONS


def nostr_keys(secret_key):
    try:
        return Keys.parse(secret_key)
    except Exception:
        # The SDK's message may quote the input.
        raise ValueError('The Nostr secret key is not a valid nsec or hex key') from None


def masked_url(url):
    """A URL with any user information and query replaced, so it can be shown."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc
    if '@' in netloc:
        netloc = '<redacted>@' + netloc.rpartition('@')[2]
    return urlunsplit(parts._replace(netloc=netloc, query='<redacted>' if parts.query else ''))


def settings_fingerprint(settings):
    """The effective settings as lines to compare, with each key reduced to a public value or a hash.

    Relay URLs are shown without user information or query (they may hold credentials); the
    hash of the full value still tells whether anything in them changed.
    """
    images = settings.images
    lines = {
        'nostr_public_key': nostr_keys(settings.secret_key).public_key().to_hex(),
        'relay_urls': ','.join(masked_url(url) for url in settings.relay_urls.split(',') if url.strip()),
        'relay_urls_sha256': hashlib.sha256(settings.relay_urls.encode()).hexdigest(),
        'gpsd': f'{settings.gpsd_host}:{settings.gpsd_port}',
        'state_path': settings.state_path,
        'retry_max_age': settings.retry_max_age,
        'dedup_seconds': settings.dedup_seconds,
        'max_pending': settings.max_pending,
        'read_timeout': settings.read_timeout,
        'typhoon_wait_seconds': settings.typhoon_wait_seconds,
        'nankai_wait_seconds': settings.nankai_wait_seconds,
        'marine_wait_seconds': settings.marine_wait_seconds,
        'status_event': 'enabled' if settings.status_event else 'disabled',
        'follow_up_replies': 'enabled' if settings.follow_up_replies else 'disabled',
        'channel_only_repeats': 'enabled' if settings.channel_only_repeats else 'disabled',
        'channel': 'disabled'
        if settings.channel is None
        else f'{settings.channel.event_id} relay={settings.channel.relay or "(none)"}',
        'images': 'disabled'
        if images is None
        else ' '.join(
            (
                images.base_url,
                images.key_id,
                images.version,
                images.encoding,
                'key-sha256:' + hashlib.sha256(images.secret).hexdigest(),
            )
        ),
    }
    return [f'{name}={value}' for name, value in lines.items()]


def machine_event_tags(values):
    """SDK tags for the machine-readable tags of shirasu/reports/tags.py."""
    return [Tag.parse(list(value)) for value in values]


class Nostr:
    def __init__(self, secret_key, relay_urls):
        self.keys = nostr_keys(secret_key)
        self.relay_urls = relay_urls
        self.urls = [RelayUrl.parse(url.strip()) for url in relay_urls.split(',') if url.strip()]
        if not self.urls:
            raise ValueError('At least one Nostr relay is required')
        self.client = ClientBuilder().authenticator(SignerAuthenticator(self.keys)).build()

    @property
    def identity(self):
        return self.keys.public_key().to_hex()

    def build_event(
        self, message, image_url=None, image_alt=None, image_mime='image/png', machine_tags=(), reply_to=None
    ):
        """A signed kind 1 post; ``reply_to`` (root event ID, relay hint) makes it a NIP-10 reply."""
        builder = EventBuilder(Kind(1), message)
        tags = []
        if reply_to is not None:
            root_id, relay = reply_to
            author = self.keys.public_key().to_hex()
            # A direct reply to the root: NIP-10 marks it "root" only.
            tags += [Tag.parse(['e', root_id, relay, 'root', author]), Tag.parse(['p', author])]
        tags += [Tag.parse(['t', hashtag]) for hashtag in message_hashtags(message)]
        if image_url is not None:
            if image_mime not in ('image/png', 'image/webp'):
                raise ValueError('Unsupported image MIME type')
            alt = image_alt if isinstance(image_alt, str) and image_alt.strip() else DEFAULT_IMAGE_ALT
            tags.append(Tag.parse(['imeta', f'url {image_url}', 'm ' + image_mime, 'alt ' + alt]))
        # Machine-readable tags follow the hashtags and image: SDK tags from machine_event_tags().
        tags.extend(machine_tags)
        return builder.tags(tags).finalize(self.keys)

    def build_channel_event(self, event, channel, training=False, channel_only=False):
        """The kind 42 copy of a signed kind 1 post in a NIP-28 channel.

        Content, created_at and tags are those of the post, except the NIP-10 e and p
        tags of a reply (an e root there means the channel); NIP-28's root tag comes
        first. A training copy always carries ["t", "訓練"], even when the post's
        footer (and so its hashtag) could not be made: the site reads it. A
        ``channel_only`` repeat likewise always carries CHANNEL_ONLY_TAGS.
        """
        vectors = [vector for tag in event.tags() if (vector := tag.to_vec())[0] not in ('e', 'p')]
        if training and TRAINING_TAG not in vectors:
            vectors.append(TRAINING_TAG)
        if channel_only:
            vectors += [tag for tag in CHANNEL_ONLY_TAGS if tag not in vectors]
        tags = [Tag.parse(channel.root_tag()), *(Tag.parse(vector) for vector in vectors)]
        builder = EventBuilder(Kind(MESSAGE_KIND), event.content()).tags(tags)
        return builder.custom_created_at(event.created_at()).finalize(self.keys)

    def build_channel_creation(self):
        """The kind 40 event that creates the channel (shirasu.channel.channel_content)."""
        return EventBuilder(Kind(CREATE_KIND), channel_content(self.relay_urls)).finalize(self.keys)

    def build_status_event(self, content):
        """The replaceable status event (NIP-78 application data) for shirasu.status_event."""
        return EventBuilder(Kind(STATUS_KIND), content).tags([Tag.parse(['d', STATUS_IDENTIFIER])]).finalize(self.keys)

    async def connect(self):
        for url in self.urls:
            await self.client.add_relay(url)
        await self.client.connect()

    async def connected(self):
        return any(relay.status() == RelayStatus.CONNECTED for relay in (await self.client.relays()).values())

    async def send(self, event):
        async with asyncio.timeout(30):
            await self.client.connect()
            result = await self.client.send_event(
                event,
                ok_timeout=timedelta(seconds=10),
                authentication_timeout=timedelta(seconds=10),
            )
        for url, reason in result.failed.items():
            logger.warning(
                'Relay rejected event=%s relay=%s reason=%s', event.id().to_hex(), masked_url(str(url)), reason
            )
        if not result.success:
            failed = {str(url): reason for url, reason in result.failed.items()}
            if set(failed) == {str(url) for url in self.urls} and all(
                is_permanent_rejection(reason) for reason in failed.values()
            ):
                raise RejectedError('Every relay rejected the event: ' + '; '.join(failed.values()))
            raise DeliveryError('No Nostr relay accepted the event')

    async def close(self):
        await self.client.shutdown()


def _saved_report(row):
    """Decode a saved typhoon point or marine message again, at its saved receipt time."""
    return saved_report(row)


def is_publishable(report):
    return not isinstance(report, (dcx.NullMsg, dcx.Unknown))


class Service:
    def __init__(
        self,
        nostr,
        outbox,
        stop,
        clock=time.time,
        *,
        images=None,
        typhoon_wait_seconds=DEFAULT_COLLECTION_WAIT_SECONDS,
        nankai_wait_seconds=DEFAULT_COLLECTION_WAIT_SECONDS,
        marine_wait_seconds=DEFAULT_MARINE_WAIT_SECONDS,
        channel=None,
        reply_relay='',
        follow_up_replies=True,
        channel_only_repeats=True,
    ):
        self.nostr = nostr
        self.channel = channel
        self.reply_relay = reply_relay
        self.follow_up_replies = follow_up_replies
        self.channel_only_repeats = channel_only_repeats
        self.outbox = outbox
        if not channel_only_repeats:
            # Nothing is recorded or deleted while off: what is saved would be stale when turned on again.
            outbox.clear_volumes()
        self.stop = stop
        self.clock = clock
        self.images = images
        self.nankai = NankaiCollector(outbox, wait_seconds=nankai_wait_seconds)
        self.typhoons = None
        if images is not None or TyphoonCollector.has_saved_state(outbox):
            self.typhoons = TyphoonCollector(outbox, wait_seconds=typhoon_wait_seconds, collect=images is not None)
        # Always on, like Nankai: one issuance is spread over several messages, with or without images.
        self.marine = MarineCollector(outbox, wait_seconds=marine_wait_seconds)
        self.wake = asyncio.Event()
        # Per collection kind: failed signing attempts and when to try again.
        self.signing_failures = {}
        # (kind, summary key) of collection summaries waiting for outbox space.
        self.full_summaries = set()
        self.signing_retry_at = {}
        self.signing_errors = {}
        self.state = outbox.snapshot(clock())['status']
        self.state.update(running=True, gpsd_connected=False, relay_connected=False)
        # The last relay state actually read, for logging its changes.
        self.relay_seen_connected = False
        self.state['images_enabled'] = images is not None
        self.state['last_signing_error'] = None

    def _post_events(self, key, event, training, channel_only=False):
        """The outbox rows (outbox.check_events) of one signed kind 1 post under its key.

        ``training`` comes from the decoded messages (channel.is_training_report),
        never from the post's tags. Without a channel: the post alone, as before.
        With one: a normal post and its channel copy (kind 42), or the copy alone
        for a test or training post, or a ``channel_only`` repeat. Raises when the
        copy cannot be signed.
        """
        events = [(key, event)]
        if self.channel is not None:
            copy = self.nostr.build_channel_event(event, self.channel, training, channel_only)
            channel_row = (channel_key(key), copy)
            events = [channel_row] if training or channel_only else [*events, channel_row]
        return [(row_key, signed.as_json(), signed.id().to_hex()) for row_key, signed in events]

    def adopt_channel(self):
        """Apply the channel to the events signed before it was set; run before any delivery.

        The owner's rule (docs/design/nip28-channel.md) applies from the start with
        SHIRASU_CHANNEL_ID set: a pending kind 1 event saved before gets its
        channel copy, and a test or training one (by its tags) is replaced by its
        copy, so it never goes to kind 1. Damaged events are left for the
        publisher to quarantine. Returns (copied, moved).
        """
        copied = moved = 0
        if self.channel is None:
            return copied, moved
        for row in self.outbox.pending_without_channel_copy():
            event = _verified_event(row)
            if event is None:
                continue
            training = is_training_post(tag.to_vec() for tag in event.tags())
            copy = self.nostr.build_channel_event(event, self.channel, training)
            if self.outbox.add_channel_copy(row['key'], copy.as_json(), copy.id().to_hex(), replace=training):
                moved += training
                copied += not training
        if copied or moved:
            logger.warning(
                'Channel applied to events saved before it: %s copied, %s test or training moved off kind 1',
                copied,
                moved,
            )
        return copied, moved

    def _machine_tags(self, make):
        """SDK machine-readable tags, or none if making or converting them fails.

        The post is then signed as before them, with its text, hashtags and image unchanged.
        """
        try:
            return machine_event_tags(make())
        except Exception as error:
            self._count('tag_failures')
            logger.warning('Machine tags unavailable: %s; publishing without them', type(error).__name__)
            return ()

    def _thread(self, make_keys, training, now):
        """The PostThread of a post about to be signed, or None when it takes no part in threads.

        A test or training post that goes to the channel only is neither a reply nor
        a root. Failing to make or look up the keys leaves the post at the top level;
        a database failure stops the receiver as any other does.
        """
        if not self.follow_up_replies or (training and self.channel is not None):
            return None
        try:
            keys = make_keys()
            if not (keys.first or keys.latest or keys.replies):
                return None
            found = (self.outbox.thread_root(group, now) for group in keys.replies)
            root = next((root for root in found if root), None)
            # A first key is taken only while no usable root holds it.
            first = tuple(key for key in keys.first if self.outbox.thread_root((key,), now) is None)
            return PostThread(first + keys.latest, root)
        except sqlite3.Error:
            raise
        except Exception as error:
            self._count('thread_failures')
            logger.warning('Follow-up thread unavailable: %s; publishing at the top level', type(error).__name__)
            return None

    def _volume(self, decide):
        """(channel only, VolumeRecord or None) of a post about to be signed.

        ``decide()`` returns (on kind 1, VolumeRecord), or None for a post that
        takes no part. Failing to decide leaves the post on kind 1; a database
        failure stops the receiver as any other does.
        """
        if not self.channel_only_repeats:
            return False, None
        try:
            decided = decide()
        except sqlite3.Error:
            raise
        except Exception as error:
            self._count('volume_failures')
            logger.warning('Repeat check unavailable: %s; publishing to kind 1', type(error).__name__)
            return False, None
        if decided is None:
            return False, None
        kind1, record = decided
        return not kind1, record

    def _report_volume(self, report, now):
        """_volume of a report posted on its own: a weather issuance or a marine cancellation."""

        def decide():
            cancelled = marine_cancellation(report)
            if cancelled is not None:
                return True, cancelled
            return weather_volume(
                report,
                lambda *area: self.outbox.weather_seen(*area, now),
                now,
                channel=self.channel is not None,
            )

        return self._volume(decide)

    def _marine_volume(self, batch, now):
        """_volume of a marine round; training is channel only already."""
        if batch.classification == 7:
            return False, None
        return self._volume(
            lambda: marine_volume(
                batch,
                self.outbox.marine_state(str(batch.classification), now),
                channel=self.channel is not None,
            )
        )

    def _reply_options(self, thread):
        """build_event's arguments that make a follow-up reply to its root; none otherwise."""
        if thread is None or thread.root is None:
            return {}
        return {'reply_to': (thread.root.event_id, self.reply_relay)}

    def _build_event(self, message, entries, *, include_image=True, machine_tags=(), reply=None):
        reply = reply or {}
        if self.images is not None and include_image:
            try:
                image_url = self.images.url(entries)
            except (ValueError, TypeError, OverflowError) as error:
                # Invalid image input must never prevent the readable report.
                self.state['last_image_error'] = type(error).__name__
                logger.warning('Image URL unavailable: %s; publishing text', type(error).__name__)
            else:
                self.state['last_image_error'] = None
                try:
                    alt = image_alt_text(entries)
                except Exception as error:
                    # A description failure must not suppress a valid image or
                    # the readable report; retries reuse the signed fallback.
                    logger.warning('Image description unavailable: %s; using default', type(error).__name__)
                    alt = DEFAULT_IMAGE_ALT
                return self.nostr.build_event(
                    with_image(message, image_url),
                    image_url=image_url,
                    image_alt=alt,
                    image_mime=self.images.mime,
                    machine_tags=machine_tags,
                    **reply,
                )
        return self.nostr.build_event(message, machine_tags=machine_tags, **reply)

    def _count(self, name):
        self.state[name] = self.state.get(name, 0) + 1

    def _text(self, report):
        try:
            return report_message(report)
        except Exception:
            logger.exception('Report text unavailable report=%s; using decoder text', type(report).__name__)
            try:
                hashtags = report_hashtags(report)
            except Exception:
                hashtags = ('QZSS',)
            return post_message(str(report), (report.nmea,), hashtags=hashtags)

    def _fail_batch(self, collector, batch, message, label, now, row_tags, row_training=lambda row: False):
        """Close a collection that cannot be summarized and post its reports one by one.

        ``row_training(row)`` tells whether one saved report is a test or training message.
        """
        discarded = []

        def sign(row):
            try:
                text = message(row)
            except Exception:
                logger.exception('Saved %s report discarded; no text can be made for it', label)
                discarded.append(row['report_key'])
                return None
            event = self.nostr.build_event(text, machine_tags=self._machine_tags(lambda: row_tags(row)))
            return self._post_events(row['report_key'], event, row_training(row))

        try:
            removed = collector.fail(batch, sign, now)
        except sqlite3.Error:
            raise
        except Exception as error:
            # Every report would need the same signer: keep the collection.
            self._signing_failed(label, error, now)
            return
        self._signing_ok(label)
        if removed:
            logger.error('Removed %s damaged saved %s reports; they cannot be published', removed, label)
        self._count('text_fallbacks')
        for _ in range(len(discarded) + removed):
            self._count('discarded_reports')
        self.state['last_queued'] = now
        self.wake.set()

    def _summarize(
        self,
        collector,
        batch,
        summary,
        entries,
        single,
        label,
        now,
        tags,
        row_tags,
        training=lambda: False,
        row_training=None,
        thread_keys=None,
        volume=None,
    ):
        """Queue a collection summary, as text if only its image fails.

        ``tags()`` makes the summary's machine tags and ``row_tags(row)`` those of one saved report;
        ``training()`` and ``row_training(row)`` tell test or training messages (channel.is_training_report).
        ``thread_keys()`` places the summary among follow-ups (reports.tags.ThreadKeys).
        ``volume()`` decides whether it is a channel-only repeat (see _volume).
        """
        try:
            message = summary()
            is_training = training()
        except Exception:
            logger.exception('%s summary failed; publishing reports one by one', label)
            self._fail_batch(collector, batch, single, label, now, row_tags, row_training or (lambda row: training()))
            return
        machine_tags = self._machine_tags(tags)
        channel_only, record = (False, None) if volume is None else volume()
        # Decided before signing: a channel-only post neither replies nor is replied to.
        thread = None if channel_only or thread_keys is None else self._thread(thread_keys, is_training, now)
        # One reply tag for every version of this post, the text fallback included.
        reply = self._reply_options(thread)
        try:
            event = self._build_event(
                message, entries, include_image=bool(entries), machine_tags=machine_tags, reply=reply
            )
        except Exception:
            logger.exception('%s summary image failed; publishing text', label)
            try:
                event = self.nostr.build_event(message, machine_tags=machine_tags, **reply)
            except Exception as error:
                self._signing_failed(label, error, now)
                return
            self._count('text_fallbacks')
        try:
            events = self._post_events(batch.key, event, is_training, channel_only)
        except Exception as error:
            self._signing_failed(label, error, now)
            return
        self._signing_ok(label)
        options = {name: value for name, value in (('thread', thread), ('volume', record)) if value is not None}
        result = collector.complete(batch, events, now, **options)
        if result == 'full':
            # Nothing is lost: the reports stay saved in their collection and
            # the summary is tried again on every pass. It is not a dropped
            # report; log each waiting summary once, not on every retry.
            if (label, batch.key) not in self.full_summaries:
                self.full_summaries.add((label, batch.key))
                logger.warning('Outbox full; %s summary waits in its collection for space', label)
            return
        self.full_summaries.discard((label, batch.key))
        if result == 'queued':
            self.state['last_queued'] = now
            if channel_only:
                self._count('channel_only_reports')
            logger.info('Queued %s summary event=%s', label, ','.join(row[2] for row in events))

    def _forget_full_summaries(self, label):
        """Nothing of this kind is due, so none of its summaries waits for space any more.

        A waiting summary whose collection expired or was replaced is never
        completed under its key again; without this its key would stay forever.
        While other collections of the kind keep waiting, such a key stays until
        the kind is idle again (nothing due); it is only a log-once marker.
        """
        self.full_summaries = {entry for entry in self.full_summaries if entry[0] != label}

    def _signing_failed(self, label, error, now):
        """Keep the collection, back off, and log the 1st, 2nd, 4th, 8th... failure."""
        failures = self.signing_failures.get(label, 0) + 1
        self.signing_failures[label] = failures
        self.signing_retry_at[label] = now + min(60, 2 ** min(failures - 1, 6))
        self.signing_errors[label] = f'{type(error).__name__}: {error}'[:1000]
        self.state['last_signing_error'] = self.signing_errors[label]
        if failures & (failures - 1) == 0:
            logger.error(
                '%s summary could not be signed (failure %s); keeping it for a later attempt',
                label,
                failures,
                exc_info=error,
            )

    def _signing_ok(self, label):
        if self.signing_failures.pop(label, None):
            logger.info('%s summaries can be signed again', label)
        self.signing_retry_at.pop(label, None)
        self.signing_errors.pop(label, None)
        # Another kind may still be failing.
        self.state['last_signing_error'] = next(iter(self.signing_errors.values()), None)

    def _full(self):
        self.state['dropped_full'] = self.state.get('dropped_full', 0) + 1
        self.state['last_delivery_error'] = 'Outbox full; received report could not be saved'
        self.state['last_delivery_error_at'] = self.clock()
        logger.error('Outbox full; received report could not be saved')

    def _maintain_collections(self, now):
        # Capacity is shared by signed events and the durable collectors.
        self.nankai.maintain(now)
        if self.typhoons is not None:
            self.typhoons.maintain(now)
        self.marine.maintain(now)

    def _enqueue(self, report, key, event, now, thread=None, volume=(False, None)):
        self._maintain_collections(now)
        try:
            channel_only, record = volume
            events = self._post_events(key, event, is_training_report(report), channel_only)
        except Exception:
            logger.exception('Report discarded report=%s; its channel copy cannot be signed', type(report).__name__)
            self._count('discarded_reports')
            return 'failed'
        result = self.outbox.enqueue_events(key, events, now, thread, record)
        if result == 'queued':
            self.state['last_queued'] = now
            if channel_only:
                self._count('channel_only_reports')
            logger.info('Queued report=%s event=%s', type(report).__name__, ','.join(row[2] for row in events))
            self.wake.set()
        elif result == 'full':
            self._full()
        return result

    def accept(self, report):
        now = self.clock()
        self.state['last_received'] = now
        if not is_publishable(report):
            return 'ignored'
        self._maintain_collections(now)
        result = self.nankai.accept(report, now)
        if result not in ('immediate', 'page'):
            return self._collected(result)
        # A later page of a text whose summary failed is posted on its own,
        # without the decoder's shared assembly of earlier pages.
        page = result == 'page'
        # Invalid/uncollected Nankai input must remain text-only. Topic images
        # are selected only from validated complete/cancellation batches.
        include_image = not isinstance(report, dcr.NankaiTroughEarthquake)
        if not page and self.typhoons is not None:
            result = self.typhoons.accept(report, now)
            if result == 'text':
                include_image = False
            elif result != 'immediate':
                return self._collected(result)
        marine = None
        if not page and isinstance(report, dcr.Marine):
            result = self.marine.accept(report, now)
            if result == 'text':
                include_image = False
            elif result != 'immediate':
                return self._collected(result)
            # A message of a collected issuance lists only its pairs not posted nor superseded.
            marine = self.marine.alone_pairs(report)
        return self._post_alone(report, page, include_image, now, marine)

    def _post_alone(self, report, page, include_image, now, marine=None):
        volume = self._report_volume(report, now)
        thread = None
        if not volume[0]:
            thread = self._thread(lambda: report_thread_keys(report, marine=marine), is_training_report(report), now)
        event = self._report_event(report, page, include_image, marine, self._reply_options(thread))
        if event is None:
            return 'failed'
        result = self._enqueue(report, report_key(report), event, now, thread, volume)
        if marine is not None and result == 'queued':
            # Its listed pairs are posted now.
            self.marine.posted_alone(report, now, marine)
        return result

    def _collected(self, result):
        """Act on a collector's answer for a report it kept (or refused as full)."""
        if result == 'full':
            self._full()
        elif result == 'buffered':
            self.wake.set()
        return result

    def _report_event(self, report, page, include_image, marine=None, reply=None):
        """Sign one report on its own, falling back to plain text; None when it cannot be published.

        ``marine`` names the pairs a marine message's post lists: body, area tags and image show only those.
        """
        entries: tuple = ()
        if marine is not None and not image_matches((report,), marine):
            include_image = False  # The image would show a pair the post does not list.
        if self.images is not None and include_image:
            # On failure _build_event records the error and preserves the text.
            with contextlib.suppress(Exception):
                entries = (image_entry(report),)
        machine_tags = self._machine_tags(lambda: report_tags((report,), marine=marine))
        try:
            if marine is not None:
                message = marine_message(report, marine)
            else:
                message = late_page_message(report) if page else report_message(report)
            event = self._build_event(
                message, entries, include_image=include_image, machine_tags=machine_tags, reply=reply
            )
        except Exception:
            if marine is not None:
                # The decoder's text would list pairs that were posted or superseded.
                logger.exception('Marine message discarded; it cannot be formatted')
                self._count('discarded_reports')
                return None
            # One malformed report must not stop reception of every other
            # report; only a failure to save stops the receiver.
            logger.exception('Report could not be formatted report=%s; publishing text only', type(report).__name__)
            self._count('text_fallbacks')
            try:
                event = self.nostr.build_event(self._text(report), machine_tags=machine_tags, **(reply or {}))
            except Exception:
                logger.exception('Report discarded report=%s; it cannot be published', type(report).__name__)
                self._count('discarded_reports')
                return None
        return event

    async def publish_one(self):
        now = self.clock()
        self._maintain_collections(now)
        self._summarize_nankai(now)
        if self.typhoons is not None:
            self._summarize_typhoons(self.typhoons)
        self._summarize_marine()
        maintenance = self.outbox.maintain(self.clock())
        if maintenance['expired']:
            logger.warning('Expired %s undelivered reports; retry deadline reached', maintenance['expired'])
        record = self.outbox.next_due(self.clock())
        if record is None:
            return False
        event = _verified_event(record)
        if event is None:
            # A damaged saved event can never be sent; resending would hold
            # every later report behind it, and backups could not verify it.
            self.outbox.mark_corrupt(record['key'], self.clock())
            logger.error('Invalid signed event in outbox event=%s; quarantined', record['event_id'])
            return True
        await self._send(record, event)
        return True

    def _summarize_nankai(self, now):
        """Sign the first due Nankai summary into the outbox, if any."""
        batch = None
        if now >= self.signing_retry_at.get('Nankai', 0):
            batch = self.nankai.due(now)
            if batch is None:  # Idle: forget this kind's waiting-summary log markers.
                self._forget_full_summaries('Nankai')
        if batch is not None:
            entries = ()
            if self.images is not None and self.images.supports_nankai_topic:
                try:
                    entries = nankai_topic_entries(batch)
                except Exception as error:
                    logger.warning('Nankai image input unavailable: %s; publishing text', type(error).__name__)
            # Saved pages are not decoded again: that would replay them into
            # the decoder's shared assembly.
            self._summarize(
                self.nankai,
                batch,
                lambda: nankai_summary(batch),
                entries,
                lambda row: nankai_page_message(batch, row['page'], row['text'], row['nmea']),
                'Nankai',
                now,
                lambda: nankai_tags(batch, batch.report_keys),
                lambda row: nankai_tags(batch, (row['report_key'],)),
                # Pages are not decoded again; the issuance holds their classification.
                training=lambda: batch.classification == 7,
                thread_keys=lambda: nankai_thread_keys(batch.group_key, batch.mode, batch.update),
            )

    def _summarize_typhoons(self, typhoons):
        """Sign the first due typhoon summary into the outbox, if any."""
        batch = None
        if self.clock() >= self.signing_retry_at.get('typhoon', 0):
            batch = typhoons.due(self.clock())
            if batch is None:  # Idle: forget this kind's waiting-summary log markers.
                self._forget_full_summaries('typhoon')
        if batch is not None:
            self._summarize(
                typhoons,
                batch,
                lambda: typhoon_summary(batch.reports, update=batch.update),
                batch.entries,
                lambda row: self._text(_saved_report(row)),
                'typhoon',
                self.clock(),
                lambda: report_tags(batch.reports),
                lambda row: report_tags((_saved_report(row),)),
                training=lambda: any(is_training_report(report) for report in batch.reports),
                row_training=lambda row: is_training_report(_saved_report(row)),
                thread_keys=lambda: typhoon_thread_keys(batch.group_key, batch.update),
            )

    def _summarize_marine(self):
        """Sign the first due marine warning post into the outbox, if any."""
        batch = None
        if self.clock() >= self.signing_retry_at.get('marine', 0):
            batch = self.marine.due(self.clock())
            if batch is None:  # Idle: forget this kind's waiting-summary log markers.
                self._forget_full_summaries('marine')
        if batch is not None:
            training = batch.classification == 7
            now = self.clock()
            entries = self._marine_image_entries(batch)
            self._summarize(
                self.marine,
                batch,
                lambda: marine_summary(batch),
                entries,
                lambda row: marine_message(_saved_report(row), batch.row_pairs(row)),
                'marine',
                now,
                lambda: report_tags(batch.reports, marine=batch.pairs),
                lambda row: report_tags((_saved_report(row),), marine=batch.row_pairs(row)),
                training=lambda: training,
                row_training=lambda row: training,
                thread_keys=lambda: marine_thread_keys(
                    batch.group_key, batch.classification, batch.pairs, batch.update
                ),
                volume=lambda: self._marine_volume(batch, now),
            )

    def _marine_image_entries(self, batch):
        """The image shows the body's and area tags' pairs; none if the round's messages hold others.

        An image version that draws the difference also gets the previous issuance's messages.
        """
        entries = batch.image_entries
        if not entries or self.images is None or not self.images.supports_marine_previous:
            return entries
        try:
            return self.images.marine_entries(entries, self.marine.previous_entries(batch))
        except sqlite3.Error:
            raise
        except Exception as error:
            # The difference is optional; it must never stall publishing.
            logger.warning('Previous marine issuance unavailable: %s; image without it', type(error).__name__)
            return entries

    async def _send(self, record, event):
        """Send the outbox head once and record the outcome."""
        try:
            await self.nostr.send(event)
        except RejectedError as error:
            # Retrying gets the same answer and would hold every later report.
            self.outbox.mark_rejected(record['key'], str(error), self.clock())
            self.state['last_delivery_error'] = str(error)[:1000]
            self.state['last_delivery_error_at'] = self.clock()
            logger.error(
                'Delivery rejected event=%s reason=%s; continuing with later reports', record['event_id'], error
            )
        except Exception as error:
            # Any send failure, including unexpected SDK errors, is retried
            # with backoff until the deadline or the attempt limit.
            delay = min(60, 2 ** min(record['attempts'], 6))
            self.outbox.mark_failed(record['key'], str(error), self.clock(), delay)
            self.state['last_delivery_error'] = str(error)[:1000]
            self.state['last_delivery_error_at'] = self.clock()
            # Expected network failures need no traceback; anything else does.
            expected = isinstance(error, (DeliveryError, NostrSdkError, TimeoutError, ConnectionError))
            logger.warning(
                'Delivery failed event=%s attempt=%s retry_in=%ss reason=%s: %s',
                record['event_id'],
                record['attempts'] + 1,
                delay,
                type(error).__name__,
                error,
                exc_info=not expected,
            )
            if record['attempts'] + 1 >= MAX_ATTEMPTS:
                logger.error('Giving up event=%s after %s attempts', record['event_id'], MAX_ATTEMPTS)
        else:
            self.outbox.mark_sent(record['key'], self.clock())
            self.state['last_published'] = self.clock()
            self.state['last_delivery_error'] = None
            logger.info('Published event=%s', record['event_id'])

    async def publisher(self):
        while not self.stop.is_set():
            self.wake.clear()
            if not await self.publish_one():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), timeout=1)

    def receiver_state(self, connected, error):
        self.state['gpsd_connected'] = connected
        self.state['last_receiver_error'] = error

    def save_status(self):
        now = self.clock()
        self.state['nankai_buffered_reports'] = self.nankai.waiting_count()
        if self.typhoons is not None:
            self.state['typhoon_buffered_reports'] = self.typhoons.pending_count()
        else:
            self.state['typhoon_buffered_reports'] = 0
        self.state['marine_buffered_reports'] = self.marine.pending_count()
        self.outbox.set_status_many({**self.state, 'heartbeat': now}, now)

    async def monitor(self):
        last_log = 0
        last_repair = None
        while not self.stop.is_set():
            try:
                connected = await self.nostr.connected()
            except Exception as error:
                logger.warning('Relay status unavailable: %s: %s', type(error).__name__, error, exc_info=True)
                # Unknown counts as disconnected for health, but is not a change.
                self.state['relay_connected'] = False
            else:
                self.state['relay_connected'] = connected
                if connected:
                    # Health treats a delivery error as resolved once the
                    # relay is confirmed after it and nothing waits.
                    self.state['relay_confirmed_at'] = self.clock()
                # The SDK reconnects on its own and logs nothing here: record
                # when the relays became unreachable and when they came back.
                if connected and not self.relay_seen_connected:
                    logger.info('Relay connected')
                elif self.relay_seen_connected and not connected:
                    logger.warning('Relay connection lost; the SDK keeps reconnecting and reports wait in the outbox')
                self.relay_seen_connected = connected
            now = self.clock()
            # Checking every saved frame is costly: do it well within the
            # backup interval (hourly by default), not on every status save.
            if last_repair is None or now - last_repair >= REPAIR_INTERVAL_SECONDS:
                removed = self.nankai.repair_saved()
                if removed:
                    logger.error('Removed %s damaged saved Nankai reports; backups could not verify them', removed)
                last_repair = now
            self.save_status()
            now = self.clock()
            if now - last_log >= 60:
                snapshot = self.outbox.snapshot(now)
                logger.info(
                    'Status gpsd=%s relay=%s pending=%s expired=%s last_received=%s last_published=%s',
                    self.state['gpsd_connected'],
                    self.state['relay_connected'],
                    snapshot['counts']['pending'],
                    snapshot['counts']['expired'],
                    self.state.get('last_received'),
                    self.state.get('last_published'),
                )
                last_log = now
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), timeout=10)


def _verified_event(record):
    """The saved event when its ID, signature and author match the record, else None."""
    try:
        event = Event.from_json(record['event_json'])
        valid = (
            event.id().to_hex() == record['event_id']
            and event.verify()
            and event.author().to_hex() == record['identity']
        )
    except Exception:
        valid = False
    return event if valid else None


def _status_task_ended(task):
    """Log a status publisher that ended with an error; the receiver keeps running without it."""
    if not task.cancelled() and task.exception() is not None:
        logger.error('Status event publisher stopped; no more status events until restart', exc_info=task.exception())


def _receive_on_loop(service, loop, thread_stop):
    """The receiver thread's callback: run accept on the loop that owns the service state and database."""

    async def accept_on_loop(report):
        return service.accept(report)

    def receive(report):
        future = asyncio.run_coroutine_threadsafe(accept_on_loop(report), loop)
        while True:
            try:
                return future.result(timeout=0.5)
            except FutureTimeout:
                if future.done():
                    return future.result()
                if thread_stop.is_set():
                    future.cancel()
                    return

    return receive


async def run(settings, stop=None):
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    with daemon_lock(settings.state_path):
        nostr = Nostr(settings.secret_key, settings.relay_urls)
        if settings.channel is not None:
            logger.info(
                'Channel enabled channel=%s; test and training reports go to it only', settings.channel.event_id
            )
        with Outbox(
            settings.state_path, nostr.identity, settings.dedup_seconds, settings.retry_max_age, settings.max_pending
        ) as outbox:
            service = Service(
                nostr,
                outbox,
                stop,
                images=settings.images,
                typhoon_wait_seconds=settings.typhoon_wait_seconds,
                nankai_wait_seconds=settings.nankai_wait_seconds,
                marine_wait_seconds=settings.marine_wait_seconds,
                channel=settings.channel,
                reply_relay=settings.reply_relay,
                follow_up_replies=settings.follow_up_replies,
                channel_only_repeats=settings.channel_only_repeats,
            )
            service.adopt_channel()
            thread_stop = threading.Event()
            receiver = GpsdReceiver(
                settings.gpsd_host,
                settings.gpsd_port,
                _receive_on_loop(service, loop, thread_stop),
                lambda connected, error: loop.call_soon_threadsafe(service.receiver_state, connected, error),
                thread_stop,
                read_timeout=settings.read_timeout,
            )
            tasks = []
            receiver_task = None
            # Not one of the tasks whose end stops the receiver: the status
            # event must never affect reception or delivery.
            status_task = None
            try:
                await nostr.connect()
                logger.info(
                    'Starting state=%s retry_max_age=%ss dedup=%ss',
                    settings.state_path,
                    settings.retry_max_age,
                    settings.dedup_seconds,
                )
                service.save_status()
                receiver_task = asyncio.create_task(asyncio.to_thread(receiver.run), name='gpsd')
                tasks = [
                    receiver_task,
                    asyncio.create_task(service.publisher(), name='publisher'),
                    asyncio.create_task(service.monitor(), name='monitor'),
                    asyncio.create_task(stop.wait(), name='stop'),
                ]
                if settings.status_event:
                    publisher = StatusPublisher(nostr, service, receiver_version())
                    status_task = asyncio.create_task(publisher.run(stop), name='status-event')
                    status_task.add_done_callback(_status_task_ended)
                    logger.info('Status event enabled kind=%s d=%s', STATUS_KIND, STATUS_IDENTIFIER)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                if not stop.is_set():
                    raise RuntimeError('A background worker stopped unexpectedly')
            finally:
                stop.set()
                receiver.close()
                # The event loop must stay alive until receiver callbacks return.
                others = [t for t in (*tasks, status_task) if t is not None and t is not receiver_task]
                for task in others:
                    task.cancel()
                await asyncio.gather(*others, return_exceptions=True)
                if receiver_task is not None:
                    await asyncio.gather(receiver_task, return_exceptions=True)
                service.state.update(running=False, gpsd_connected=False, relay_connected=False)
                service.save_status()
                await nostr.close()
                logger.info('Stopped; undelivered reports remain in the outbox')


class ChannelCreationError(Exception):
    """--create-channel cannot go on; the message holds no secret and can be shown."""


def channel_creation_path(path):
    """Where --create-channel keeps the signed kind 40 event it sends (next to the state database)."""
    return Path(str(path) + '.channel-creation.json')


def _saved_creation(path, identity):
    """The saved kind 40 event, or None when none is saved; refuses a damaged or foreign one."""
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    try:
        event = Event.from_json(text)
        valid = event.verify() and event.author().to_hex() == identity and event.kind().as_u16() == CREATE_KIND
    except Exception:
        valid = False
    if not valid:
        raise ChannelCreationError(f"{path} does not hold this key's signed kind 40 event; check it before removing it")
    return event


def _save_creation(path, event):
    """Write the event before it is ever sent, so a retry sends the same event (the same ID)."""
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as handle:
        handle.write(event.as_json())
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


async def relay_has_event(url, event, timeout=10):
    """Whether the relay returns this signed event to a reader without a key (as the site reads it)."""
    client = ClientBuilder().build()
    relay = RelayUrl.parse(url)
    try:
        await client.add_relay(relay)
        await client.connect()
        found = await client.fetch_events(
            ReqTarget.single(relay, [Filter().id(event.id())]), timeout=timedelta(seconds=timeout)
        )
        return any(item.id() == event.id() and item.verify() for item in found)
    finally:
        await client.shutdown()


async def create_channel(settings, *, send=True):
    """Sign the channel's kind 40 event once, save it, and (unless send is False) deliver it.

    The signed event is saved (channel_creation_path) before it is sent, under a
    lock, so retries and parallel runs send the same event and never make a
    second channel. Success needs the relay the site reads (settings.channel_relay)
    to return the event. Refused when SHIRASU_CHANNEL_ID is already set.
    Raises ChannelCreationError with a message that can be shown.
    """
    if settings.channel is not None:
        raise ChannelCreationError('SHIRASU_CHANNEL_ID is already set; the channel exists')
    if send and not settings.channel_relay:
        raise ChannelCreationError('No relay to confirm the channel on: set SHIRASU_CHANNEL_RELAY')
    nostr = Nostr(settings.secret_key, settings.relay_urls)
    path = channel_creation_path(settings.state_path)
    lock = Path(str(path) + '.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ChannelCreationError('Another --create-channel is running') from None
        event = _saved_creation(path, nostr.identity)
        if event is None:
            event = nostr.build_channel_creation()
            _save_creation(path, event)
        if not send:
            return event
        try:
            await nostr.connect()
            await nostr.send(event)
        except Exception as error:
            raise ChannelCreationError(
                f'No relay accepted the channel event ({type(error).__name__}); run again to resend the same event'
            ) from None
        finally:
            with contextlib.suppress(Exception):
                await nostr.close()
        try:
            found = await relay_has_event(settings.channel_relay, event)
        except Exception as error:
            found = False
            logger.warning('Channel confirmation failed: %s', type(error).__name__)
        if not found:
            raise ChannelCreationError(
                f'The relay the site reads ({masked_url(settings.channel_relay)}) does not return the channel '
                'event yet; run again to resend the same event'
            )
        return event
