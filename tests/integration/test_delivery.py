"""Exercise the real daemon, decoder, SQLite database and Nostr SDK locally.

Run separately from unit tests:
    python -B -m unittest discover -s tests/integration -v

Every socket is bound to loopback and every daemon uses a generated test key and
temporary state. These tests also work inside a Docker --network none container.
"""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import struct
import sys
import tempfile
import time
import unittest

import azarashi
from nostr_sdk import Event, Keys
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from shirasu.backup import create_backup, verify_backup
from shirasu.outbox import Outbox
from shirasu.service import Nostr, Service
from shirasu.status_event import StatusPublisher


ROOT = Path(__file__).resolve().parents[2]
DCR_NMEA = '$QZQSM,55,C6AF89A820000324000050400548C5E2C000000003DFF8001C00001185443FC*05'
# A one-message report posted at once (a marine warning waits for the rest of its issuance).
WEATHER_NMEA = '$QZQSM,57,C6AD54E0170001B02EE0B03E800000000000000000000000000000101089374*08'


def ubx_frame(sentence):
    """Encode a valid UBX-RXM-SFRBX frame around the QZSS L1S data words."""
    data = bytes.fromhex(sentence.split(',')[2].split('*')[0] + '0')
    # gnssId=QZSS, svId=1 (PRN183), sigId=L1S, eight little-endian words.
    payload = bytes((5, 1, 1, 0, 8, 0, 2, 0))
    payload += b''.join(data[offset : offset + 4][::-1] for offset in range(0, 32, 4))
    message = b'\xb5\x62\x02\x13' + struct.pack('<H', len(payload)) + payload
    a = b = 0
    for value in message[2:]:
        a = (a + value) & 255
        b = (b + a) & 255
    frame = message + bytes((a, b))
    # Fail immediately if a future decoder no longer accepts the test fixture.
    assert azarashi.decode(frame, msg_type='ublox').raw == azarashi.decode(sentence).raw
    return frame


class Gpsd:
    def __init__(self):
        self.accepted = asyncio.Queue()
        self.connections = set()
        self.tasks = set()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        self.connections.add(writer)
        self.tasks.add(asyncio.current_task())
        try:
            watch = await asyncio.wait_for(reader.readline(), timeout=5)
            if watch != b'?WATCH={"enable":true,"raw":2};\n':
                raise AssertionError(f'Unexpected GPSD command: {watch!r}')
            await self.accepted.put(writer)
            await reader.read()
        except (ConnectionError, TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self.connections.discard(writer)
            self.tasks.discard(asyncio.current_task())

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        for writer in tuple(self.connections):
            writer.close()
        await asyncio.gather(*tuple(self.tasks), return_exceptions=True)


class Relay:
    def __init__(self):
        self.mode = 'ack'
        # Kinds whose events are received but never acknowledged, in any mode.
        self.hold_kinds = set()
        self.received = asyncio.Queue()
        self.accepted = asyncio.Queue()
        self.events = []
        self.connections = set()
        self.port = 0

    async def start(self):
        self.server = await serve(self.handle, '127.0.0.1', self.port, ping_interval=None, close_timeout=1)
        self.port = self.server.sockets[0].getsockname()[1]

    async def go_offline(self):
        # Like a network outage: connections drop without a close handshake and
        # new connections fail until the relay is started again on the same port.
        for websocket in tuple(self.connections):
            websocket.transport.abort()
        await self.close()

    async def handle(self, websocket):
        self.connections.add(websocket)
        await self.accepted.put(websocket)
        try:
            async for raw in websocket:
                message = json.loads(raw)
                if message[0] != 'EVENT':
                    continue
                event = message[1]
                self.events.append(event)
                await self.received.put(event)
                if self.mode == 'disconnect_once':
                    self.mode = 'ack'
                    # The relay received the event, but the sender never gets its ACK.
                    websocket.transport.abort()
                    return
                if self.mode == 'ack' and event['kind'] not in self.hold_kinds:
                    await websocket.send(json.dumps(['OK', event['id'], True, '']))
                # "hold" deliberately leaves a received event unacknowledged.
        except ConnectionClosed:
            pass
        finally:
            self.connections.discard(websocket)

    async def close(self):
        self.server.close()
        await self.server.wait_closed()


class DeliveryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='shirasu-fault-')
        self.addCleanup(self.directory.cleanup)
        self.directory_path = Path(self.directory.name)
        self.path = self.directory_path / 'state.sqlite3'
        self.log_path = self.directory_path / 'daemon.log'
        self.process = None
        self.gpsd = Gpsd()
        await self.gpsd.start()
        self.addAsyncCleanup(self.gpsd.close)
        self.relay = Relay()
        await self.relay.start()
        self.addAsyncCleanup(self.relay.close)
        self.addAsyncCleanup(self.stop_daemon)
        shutil.copytree(
            ROOT / 'shirasu', self.directory_path / 'shirasu', ignore=shutil.ignore_patterns('__pycache__', '*.pyc')
        )
        self.keys = Keys.generate()
        secret = self.directory_path / 'shirasu_nsec'
        secret.write_text(self.keys.secret_key().to_bech32() + '\n', encoding='utf-8')
        self.settings = {
            'SHIRASU_NOSTR_SECRET_KEY_FILE': str(secret),
            'SHIRASU_RELAY_URLS': f'ws://127.0.0.1:{self.relay.port}',
            'SHIRASU_GPSD_HOST': '127.0.0.1',
            'SHIRASU_GPSD_PORT': str(self.gpsd.port),
            'SHIRASU_GPSD_READ_TIMEOUT': '60',
        }

    def records(self):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM events ORDER BY rowid')]

    async def wait_for(self, predicate, label, timeout=30):
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result = predicate()
            if result:
                return result
            if self.process is not None and self.process.returncode is not None:
                self.fail(f'Daemon exited with {self.process.returncode}:\n{self.log_path.read_text()}')
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(f'Timed out waiting for {label}:\n{self.log_path.read_text()}')
            await asyncio.sleep(0.05)

    async def next_event(self, timeout=30):
        try:
            event = await asyncio.wait_for(self.relay.received.get(), timeout=timeout)
        except TimeoutError:
            self.fail(f'Timed out waiting for a relay event:\n{self.log_path.read_text()}')
        parsed = Event.from_json(json.dumps(event))
        self.assertTrue(parsed.verify())
        self.assertEqual(parsed.author().to_hex(), self.keys.public_key().to_hex())
        return event

    async def start_daemon(self):
        # Execute a copy: the daemon cannot read a deployment's config.py by accident.
        env = {
            'PATH': os.environ.get('PATH', ''),
            'PYTHONUNBUFFERED': '1',
            'PYTHONDONTWRITEBYTECODE': '1',
            'SHIRASU_STATE_PATH': str(self.path),
            **self.settings,
        }
        with self.log_path.open('ab') as output:
            self.process = await asyncio.create_subprocess_exec(
                sys.executable,
                '-B',
                '-m',
                'shirasu',
                cwd=self.directory_path,
                env=env,
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
        writer = await asyncio.wait_for(self.gpsd.accepted.get(), timeout=10)
        await asyncio.wait_for(self.relay.accepted.get(), timeout=10)
        return writer

    async def stop_daemon(self):
        if self.process is None:
            return
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
                self.fail(f'Daemon did not stop after SIGTERM:\n{self.log_path.read_text()}')
            self.assertEqual(self.process.returncode, 0, self.log_path.read_text())
        self.process = None

    async def send_report(self, writer, sentence):
        writer.write(ubx_frame(sentence))
        await writer.drain()

    async def assert_duplicate_is_suppressed(self, writer, sentence, sent_count):
        before = self.records()[0]['last_seen']
        await self.send_report(writer, sentence)
        await self.wait_for(lambda: self.records()[0]['last_seen'] > before, 'duplicate reception')
        self.assertEqual(len(self.records()), sent_count)
        self.assertTrue(all(row['state'] == 'sent' for row in self.records()))

    async def test_gpsd_disconnect_reconnects_and_delivers_later_report(self):
        writer = await self.start_daemon()
        await self.send_report(writer, DCR_NMEA)
        first = await self.next_event()
        await self.wait_for(lambda: self.records()[0]['state'] == 'sent', 'first ACK commit')

        writer.close()
        await writer.wait_closed()
        reconnected = await asyncio.wait_for(self.gpsd.accepted.get(), timeout=10)
        await self.send_report(reconnected, WEATHER_NMEA)
        second = await self.next_event()
        await self.wait_for(
            lambda: len(self.records()) == 2 and all(row['state'] == 'sent' for row in self.records()),
            'second ACK commit',
        )

        self.assertNotEqual(first['id'], second['id'])
        await self.assert_duplicate_is_suppressed(reconnected, DCR_NMEA, 2)
        self.assertEqual(len(self.relay.events), 2)

    async def test_channel_gets_normal_reports_after_kind_1_and_training_reports_only(self):
        channel_id = 'cd' * 32
        self.settings['SHIRASU_CHANNEL_ID'] = channel_id
        writer = await self.start_daemon()
        await self.send_report(writer, WEATHER_NMEA)
        post, copy = await self.next_event(), await self.next_event()
        self.assertEqual((post['kind'], copy['kind']), (1, 42))
        self.assertEqual(copy['tags'], [['e', channel_id, self.settings['SHIRASU_RELAY_URLS'], 'root'], *post['tags']])
        self.assertEqual((copy['content'], copy['created_at']), (post['content'], post['created_at']))
        # DCR_NMEA is a training report: only its channel copy is sent.
        await self.send_report(writer, DCR_NMEA)
        drill = await self.next_event()
        self.assertEqual(drill['kind'], 42)
        self.assertIn(['t', '訓練'], drill['tags'])
        await self.wait_for(
            lambda: len(self.records()) == 3 and all(row['state'] == 'sent' for row in self.records()),
            'channel ACK commits',
        )
        self.assertEqual([row['key'].endswith(':channel') for row in self.records()], [False, True, True])
        self.assertEqual(len(self.relay.events), 3)

    async def test_relay_disconnect_before_ack_retries_the_same_signed_event(self):
        self.relay.mode = 'disconnect_once'
        writer = await self.start_daemon()
        await self.send_report(writer, DCR_NMEA)
        first = await self.next_event()
        # Intake remains live while the first event has no acknowledgment.
        await self.send_report(writer, WEATHER_NMEA)
        await self.wait_for(lambda: len(self.records()) == 2, 'second durable report')

        async with asyncio.timeout(30):
            retried = await self.next_event()
            self.assertEqual(retried, first)
            # The SDK can flush an already buffered retry when reconnecting. Every
            # copy must retain the exact same event, regardless of retry count.
            later = await self.next_event()
            while later['id'] == first['id']:
                self.assertEqual(later, first)
                later = await self.next_event()
        self.assertNotEqual(later['id'], first['id'])
        await self.wait_for(lambda: all(row['state'] == 'sent' for row in self.records()), 'recovery ACKs')
        self.assertGreaterEqual(self.records()[0]['attempts'], 1)
        self.assertTrue(all(event == first for event in self.relay.events[:-1]))
        self.assertEqual(self.relay.events[-1], later)

    async def test_unreachable_relay_is_reconnected_and_delivers_the_waiting_event(self):
        # Seen in production: while the relay could not be reached, every send
        # failed at once with "relay not connected"; the SDK must reconnect by
        # itself and the same signed event must then be delivered.
        writer = await self.start_daemon()
        await self.send_report(writer, DCR_NMEA)
        await self.next_event()
        await self.wait_for(lambda: self.records()[0]['state'] == 'sent', 'first ACK commit')
        await self.wait_for(lambda: 'Relay connected' in self.log_path.read_text(), 'connection log')

        await self.relay.go_offline()
        await self.send_report(writer, WEATHER_NMEA)
        # The first send can still wait for an ACK (10 s) and the SDK reports
        # "relay not connected" only after a failed reconnection attempt
        # (every 10 s, plus up to 3 s of jitter): leave room for both.
        await self.wait_for(
            lambda: 'reason=relay not connected' in self.log_path.read_text(),
            'send failing while the relay is unreachable',
            timeout=90,
        )
        await self.wait_for(
            lambda: 'Relay connection lost' in self.log_path.read_text(), 'lost connection log', timeout=60
        )
        queued = self.records()[1]
        self.assertEqual(queued['state'], 'pending')
        self.assertGreaterEqual(queued['attempts'], 1)

        await self.relay.start()
        # SDK reconnection (at most 60 s plus 3 s jitter) and the outbox retry
        # backoff (at most 60 s) both have to pass.
        delivered = await self.next_event(timeout=150)
        self.assertEqual(delivered, json.loads(queued['event_json']))
        await self.wait_for(lambda: self.records()[1]['state'] == 'sent', 'ACK after reconnection', timeout=60)
        await self.wait_for(
            lambda: self.log_path.read_text().count('Relay connected') == 2, 'restored connection log', timeout=60
        )

    async def test_sigkill_before_ack_restores_same_event_and_suppresses_reception(self):
        self.relay.mode = 'hold'
        writer = await self.start_daemon()
        await self.send_report(writer, DCR_NMEA)
        first = await self.next_event()
        record = self.records()[0]
        self.assertEqual(record['state'], 'pending')
        self.assertEqual(json.loads(record['event_json']), first)

        self.process.kill()
        await asyncio.wait_for(self.process.wait(), timeout=5)
        self.assertEqual(self.process.returncode, -signal.SIGKILL)
        self.assertEqual(self.records()[0]['event_json'], record['event_json'])
        self.assertEqual(self.records()[0]['state'], 'pending')

        self.relay.mode = 'ack'
        writer = await self.start_daemon()
        retried = await self.next_event()
        self.assertEqual(retried, first)
        await self.wait_for(lambda: self.records()[0]['state'] == 'sent', 'restart ACK commit')
        await self.assert_duplicate_is_suppressed(writer, DCR_NMEA, 1)
        self.assertEqual(len(self.relay.events), 2)

    async def test_new_database_restored_from_backup_preserves_pending_and_sent_events(self):
        writer = await self.start_daemon()
        await self.send_report(writer, DCR_NMEA)
        sent = await self.next_event()
        await self.wait_for(lambda: self.records()[0]['state'] == 'sent', 'sent event before backup')
        self.relay.mode = 'hold'
        await self.send_report(writer, WEATHER_NMEA)
        pending = await self.next_event()
        records = self.records()
        self.assertEqual([row['state'] for row in records], ['sent', 'pending'])

        archive = self.directory_path / 'backup.sqlite3'
        summary = create_backup(self.path, archive)
        self.assertEqual(summary['counts'], {'pending': 1, 'sent': 1, 'expired': 0, 'rejected': 0, 'corrupt': 0})
        await self.stop_daemon()
        self.assertEqual(verify_backup(archive), summary)
        original_path = self.path
        self.path = self.directory_path / 'restored.sqlite3'
        shutil.copyfile(archive, self.path)
        self.assertEqual([row['event_json'] for row in self.records()], [row['event_json'] for row in records])

        self.relay.mode = 'ack'
        writer = await self.start_daemon()
        self.assertEqual(await self.next_event(), pending)
        await self.wait_for(
            lambda: all(row['state'] == 'sent' for row in self.records()), 'restored pending ACK commit'
        )
        await self.assert_duplicate_is_suppressed(writer, DCR_NMEA, 2)
        self.assertEqual(self.relay.events, [sent, pending, pending])
        self.assertTrue(original_path.exists())


class StatusEventIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """The status event and reports share the real SDK client and one relay connection."""

    async def asyncSetUp(self):
        self.relay = Relay()
        self.relay.hold_kinds = {30078}
        await self.relay.start()
        self.addAsyncCleanup(self.relay.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.nostr = Nostr(Keys.generate().secret_key().to_hex(), f'ws://127.0.0.1:{self.relay.port}')
        await self.nostr.connect()
        self.addAsyncCleanup(self.nostr.close)
        self.outbox = Outbox(Path(directory.name) / 'state.sqlite3', self.nostr.identity)
        self.addCleanup(self.outbox.close)
        self.service = Service(self.nostr, self.outbox, asyncio.Event())
        self.service.state.update(gpsd_connected=True, relay_connected=True, last_received=time.time())
        self.service.save_status()

    async def test_reports_are_delivered_while_the_status_ack_is_held_and_the_send_can_be_cancelled(self):
        status = asyncio.create_task(StatusPublisher(self.nostr, self.service, 'test').publish_once())
        held = await asyncio.wait_for(self.relay.received.get(), timeout=10)
        self.assertEqual((held['kind'], held['tags']), (30078, [['d', 'shirasu/status']]))
        for nmea in (DCR_NMEA, WEATHER_NMEA):
            self.assertEqual(self.service.accept(azarashi.decode(nmea)), 'queued')
            # Well inside the held send's 10 s OK timeout: delivery does not wait for it.
            self.assertTrue(await asyncio.wait_for(self.service.publish_one(), timeout=3))
            delivered = await asyncio.wait_for(self.relay.received.get(), timeout=3)
            self.assertEqual(delivered['kind'], 1)
        self.assertEqual(self.outbox.snapshot(time.time())['counts']['sent'], 2)
        self.assertFalse(status.done())
        status.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(status, timeout=5)
        self.assertNotIn('status_event_failures', self.service.state)
        self.assertIsNone(self.service.state.get('last_delivery_error'))
        # The client still delivers after the cancelled send.
        await asyncio.wait_for(self.nostr.send(self.nostr.build_event('after cancel')), timeout=10)
        self.assertEqual((await self.relay.received.get())['content'], 'after cancel')


if __name__ == '__main__':
    unittest.main()
