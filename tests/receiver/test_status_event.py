"""The public status event: its content, its interval and its separation from report delivery."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import azarashi
from nostr_sdk import Keys

from shirasu import service as main
from shirasu import status_event
from shirasu.health import HEARTBEAT_STALE_SECONDS, healthy, public_state
from shirasu.metrics import Collector
from shirasu.outbox import Outbox, read_status
from tests.receiver.test_main import DCR_NMEA, RECEIVED_AT, Clock, fake_nostr


NOW = 1_796_358_042.5
# Things the receiver knows that must never reach the public event.
PRIVATE = (
    'gpsd.private.example',
    '192.0.2.7',
    'relay-user',
    'token=secret',
    '/data/state.sqlite3',
    'Connection refused',
    'Errno',
)


def snapshot(pending_age=None, **status):
    state = {'running': True, 'gpsd_connected': True, 'relay_connected': True, 'heartbeat': NOW, 'last_received': NOW}
    state.update(status)
    return {
        'status': state,
        'counts': {'pending': 0 if pending_age is None else 1},
        'oldest_pending_age_seconds': pending_age,
    }


class PublicStateTests(unittest.TestCase):
    def test_ok_is_exactly_the_health_check(self):
        self.assertEqual(public_state(snapshot(), NOW), 'ok')
        self.assertTrue(healthy(snapshot(), NOW))

    def test_down_when_reports_cannot_come_in_or_go_out(self):
        cases = {
            'gpsd disconnected': snapshot(gpsd_connected=False),
            'nothing received': snapshot(last_received=NOW - HEARTBEAT_STALE_SECONDS),
            'never received': snapshot(last_received=0),
            'relay disconnected': snapshot(relay_connected=False),
        }
        for name, state in cases.items():
            with self.subTest(name):
                self.assertFalse(healthy(state, NOW))
                self.assertEqual(public_state(state, NOW), 'down')

    def test_degraded_for_every_other_unhealthy_state(self):
        cases = {
            'report pending too long': snapshot(pending_age=HEARTBEAT_STALE_SECONDS),
            'unresolved delivery error': snapshot(
                pending_age=1, last_delivery_error='Connection refused', last_delivery_error_at=NOW - 1
            ),
        }
        for name, state in cases.items():
            with self.subTest(name):
                self.assertFalse(healthy(state, NOW))
                self.assertEqual(public_state(state, NOW), 'degraded')


class ContentTests(unittest.TestCase):
    def test_only_four_fields_with_the_receipt_rounded_down_to_the_minute(self):
        content = json.loads(status_event.status_content('ok', NOW, 3, 'abcdef012345'))
        self.assertEqual(
            content, {'state': 'ok', 'last_received_at': 1_796_358_000, 'pending': 3, 'version': 'abcdef012345'}
        )

    def test_no_receipt_yet_is_null(self):
        for value in (None, 0, 'x'):
            with self.subTest(value=value):
                self.assertIsNone(json.loads(status_event.status_content('down', value, 0, 'v'))['last_received_at'])

    def test_version_is_a_short_hash_of_the_package_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'a.py').write_text('x = 1\n')
            first = status_event.receiver_version(root)
            self.assertRegex(first, r'^[0-9a-f]{12}$')
            self.assertEqual(status_event.receiver_version(root), first)
            (root / 'a.py').write_text('x = 2\n')
            self.assertNotEqual(status_event.receiver_version(root), first)
            changed = status_event.receiver_version(root)
            # A linked file is not read: neither outside files nor dangling links count.
            (root / 'outside.py').symlink_to(Path(directory) / 'missing.py')
            self.assertEqual(status_event.receiver_version(root), changed)
            with patch.object(Path, 'read_bytes', side_effect=PermissionError):
                self.assertEqual(status_event.receiver_version(root), 'unknown')
        self.assertRegex(status_event.receiver_version(), r'^[0-9a-f]{12}$')


class PublisherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.clock = Clock()
        self.clock.now = NOW
        self.keys = Keys.generate()
        self.nostr = fake_nostr()
        self.nostr.build_status_event = lambda content: main.Nostr.build_status_event(
            SimpleNamespace(keys=self.keys), content
        )
        self.outbox = Outbox(self.path, self.nostr.identity)
        self.addCleanup(lambda: self.outbox.close())
        self.stop = asyncio.Event()
        self.service = main.Service(self.nostr, self.outbox, self.stop, clock=self.clock)
        self.service.state.update(
            gpsd_connected=True,
            relay_connected=True,
            last_received=NOW - 30,
            # Private details the service records for its own logs and CLI.
            last_receiver_error='gpsd.private.example (192.0.2.7): Connection refused',
            last_image_error='[Errno 2] /data/state.sqlite3',
            relay_url='wss://relay-user@relay.private.example/?token=secret',
        )
        self.service.save_status()
        self.publisher = status_event.StatusPublisher(self.nostr, self.service, 'abcdef012345')
        self.enterContext(patch.object(main, 'logger'))
        self.log = self.enterContext(patch.object(status_event, 'logger'))

    async def test_event_is_replaceable_application_data_with_only_the_status(self):
        self.assertTrue(await self.publisher.publish_once())
        event = self.nostr.send.await_args.args[0]
        self.assertEqual(event.kind().as_u16(), 30078)
        self.assertEqual([tag.to_vec() for tag in event.tags()], [['d', 'shirasu/status']])
        self.assertEqual(event.author().to_hex(), self.keys.public_key().to_hex())
        self.assertTrue(event.verify())
        self.assertEqual(
            json.loads(event.content()),
            {'state': 'ok', 'last_received_at': 1_796_358_000, 'pending': 0, 'version': 'abcdef012345'},
        )
        text = event.as_json()
        for private in PRIVATE:
            self.assertNotIn(private, text)
        self.assertEqual(self.service.state['status_event_published'], NOW)

    async def test_state_and_pending_count_follow_the_saved_status(self):
        report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)
        self.service.state['last_received'] = NOW - 1
        self.assertEqual(self.service.accept(report), 'queued')
        self.service.state['gpsd_connected'] = False
        # The saved status decides, as for the health check and the metrics.
        await self.publisher.publish_once()
        content = json.loads(self.nostr.send.await_args.args[0].content())
        self.assertEqual((content['state'], content['pending']), ('ok', 1))
        self.service.save_status()
        await self.publisher.publish_once()
        content = json.loads(self.nostr.send.await_args.args[0].content())
        self.assertEqual((content['state'], content['pending']), ('down', 1))

    async def test_sends_after_a_minute_then_every_five_minutes(self):
        self.assertEqual((status_event.STATUS_FIRST_DELAY_SECONDS, status_event.STATUS_INTERVAL_SECONDS), (60, 300))
        waits = []

        async def wait_for(awaitable, timeout):
            waits.append(timeout)
            awaitable.close()
            raise TimeoutError

        def sent(event):
            if self.nostr.send.await_count == 3:
                self.stop.set()

        self.nostr.send.side_effect = sent
        with patch.object(status_event.asyncio, 'wait_for', wait_for):
            await self.publisher.run(self.stop)
        self.assertEqual(waits, [60, 300, 300])
        self.assertEqual(self.nostr.send.await_count, 3)

    async def test_stop_while_waiting_sends_nothing(self):
        self.stop.set()
        await self.publisher.run(self.stop)
        self.nostr.send.assert_not_awaited()

    async def test_failure_is_logged_and_counted_but_leaves_delivery_and_health_alone(self):
        report = azarashi.decode(DCR_NMEA, timestamp=RECEIVED_AT)
        self.service.state['last_received'] = NOW
        self.assertEqual(self.service.accept(report), 'queued')
        before = self.outbox.snapshot(NOW)
        self.nostr.send.side_effect = main.DeliveryError('No Nostr relay accepted the event')
        for _ in range(2):
            self.assertFalse(await self.publisher.publish_once())
        self.assertEqual(self.service.state['status_event_failures'], 2)
        self.assertNotIn('status_event_published', self.service.state)
        self.assertEqual(self.log.warning.call_count, 2)
        # The outbox is untouched: no attempt, no error, no status event saved.
        after = self.outbox.snapshot(NOW)
        self.assertEqual(after['counts'], before['counts'])
        self.assertEqual(after['retrying_head_age_seconds'], 0)
        self.assertIsNone(self.service.state.get('last_delivery_error'))
        self.service.save_status()
        self.assertTrue(healthy(read_status(self.path, NOW), NOW))
        # The waiting report is still delivered as usual.
        self.nostr.send.side_effect = None
        self.assertTrue(await self.service.publish_one())
        self.assertEqual(self.outbox.snapshot(NOW)['counts']['sent'], 1)

    async def test_unexpected_errors_and_timeouts_are_failures_too(self):
        cases = {
            'content': patch.object(self.publisher, 'content', side_effect=RuntimeError('database')),
            'send': patch.object(self.nostr, 'send', AsyncMock(side_effect=TimeoutError)),
        }
        for name, context in cases.items():
            with self.subTest(name), context:
                self.assertFalse(await self.publisher.publish_once())
        self.assertEqual(self.service.state['status_event_failures'], 2)

    async def test_failures_reach_the_metrics(self):
        self.nostr.send.side_effect = main.DeliveryError('down')
        await self.publisher.publish_once()
        self.nostr.send.side_effect = None
        self.clock.now = NOW + 300
        self.service.state['last_received'] = NOW + 299
        self.service.save_status()
        await self.publisher.publish_once()
        self.service.save_status()
        values = Collector(self.path, clock=self.clock).collect()
        self.assertEqual(values['status_event_failures_total'], 1)
        self.assertEqual(values['status_event_published_timestamp_seconds'], NOW + 300)
        self.assertEqual(values['healthy'], 1)


class SettingTests(unittest.TestCase):
    config = SimpleNamespace(
        SECRET_KEY='unused-test-key', RELAY_URLS='wss://relay.example.test', GPSD_HOST='gpsd', GPSD_PORT=2947
    )

    def test_disabled_unless_set_to_one(self):
        for value, expected in (('', False), ('0', False), ('1', True), ('true', True), (' OFF ', False)):
            with self.subTest(value=value), patch.dict(os.environ, {'SHIRASU_STATUS_EVENT': value}, clear=True):
                self.assertIs(main.Settings.load(self.config).status_event, expected)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIs(main.Settings.load(self.config).status_event, False)

    def test_other_values_stop_the_start(self):
        with (
            patch.dict(os.environ, {'SHIRASU_STATUS_EVENT': 'maybe'}, clear=True),
            self.assertRaisesRegex(ValueError, 'SHIRASU_STATUS_EVENT must be 1 or 0'),
        ):
            main.Settings.load(self.config)

    def test_fingerprint_shows_the_switch(self):
        keys = Keys.generate().secret_key().to_hex()
        for enabled, line in ((False, 'status_event=disabled'), (True, 'status_event=enabled')):
            settings = main.Settings(keys, 'wss://relay.example.test', 'gpsd', 2947, status_event=enabled)
            self.assertIn(line, main.settings_fingerprint(settings))


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite3'
        self.nostr = fake_nostr()
        self.enterContext(patch.object(main, 'Nostr', return_value=self.nostr))
        self.log = self.enterContext(patch.object(main, 'logger'))
        self.enterContext(patch.object(asyncio.get_running_loop(), 'add_signal_handler'))

    def settings(self, enabled):
        return main.Settings(
            'unused-test-key',
            'wss://relay.example.test',
            'gpsd.example.test',
            2947,
            state_path=str(self.path),
            status_event=enabled,
        )

    async def run_briefly(self, settings):
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        class Receiver:
            def __init__(self, host, port, on_report, on_state, thread_stop, **kwargs):
                self.stop = thread_stop

            def run(self):
                time.sleep(0.2)
                loop.call_soon_threadsafe(stop.set)
                self.stop.wait(3)

            def close(self):
                self.stop.set()

        with patch.object(main, 'GpsdReceiver', Receiver):
            await asyncio.wait_for(main.run(settings, stop), timeout=3)

    async def test_a_crashing_status_publisher_does_not_stop_the_receiver(self):
        publisher = Mock(run=AsyncMock(side_effect=RuntimeError('status bug')))
        with patch.object(main, 'StatusPublisher', return_value=publisher) as factory:
            await self.run_briefly(self.settings(True))
        factory.assert_called_once()
        publisher.run.assert_awaited_once()
        # Not silently collected: the end of the publisher is logged with its error.
        self.log.error.assert_called_once()
        self.assertIn('Status event publisher stopped', self.log.error.call_args.args[0])
        self.assertIsInstance(self.log.error.call_args.kwargs['exc_info'], RuntimeError)
        self.assertFalse(read_status(self.path)['status']['running'])

    async def test_a_waiting_status_publisher_is_cancelled_at_shutdown(self):
        await self.run_briefly(self.settings(True))
        self.nostr.send.assert_not_awaited()
        self.log.error.assert_not_called()
        self.nostr.close.assert_awaited_once()

    async def test_disabled_means_no_publisher(self):
        with patch.object(main, 'StatusPublisher') as factory:
            await self.run_briefly(self.settings(False))
        factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
