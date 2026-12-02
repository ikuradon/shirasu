#!/usr/bin/env python3
"""Loopback stand-ins for GPSD and one Nostr relay, for hardened Compose checks.

Run inside the test image with host networking. GPSD sends one synthetic QZSS
report when the receiver connects and repeats it, so the receiver stays
healthy; the relay acknowledges every event. Nothing leaves the loopback.
"""

import argparse
import asyncio
import json

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from tests.integration.test_delivery import DCR_NMEA, ubx_frame


async def gpsd(reader, writer, interval):
    try:
        if await asyncio.wait_for(reader.readline(), timeout=10) != b'?WATCH={"enable":true,"raw":2};\n':
            raise SystemExit('Unexpected GPSD command')
        print('gpsd: receiver connected', flush=True)
        while True:
            writer.write(ubx_frame(DCR_NMEA))
            await writer.drain()
            await asyncio.sleep(interval)
    except (ConnectionError, TimeoutError):
        pass
    finally:
        writer.close()


async def relay(websocket):
    print('relay: receiver connected', flush=True)
    try:
        async for raw in websocket:
            message = json.loads(raw)
            if message[0] == 'EVENT':
                print('relay: event ' + message[1]['id'], flush=True)
                await websocket.send(json.dumps(['OK', message[1]['id'], True, '']))
    except ConnectionClosed:
        pass


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gpsd-port', type=int, required=True)
    parser.add_argument('--relay-port', type=int, required=True)
    parser.add_argument('--interval', type=float, default=20)
    args = parser.parse_args(argv)
    server = await asyncio.start_server(lambda r, w: gpsd(r, w, args.interval), '127.0.0.1', args.gpsd_port)
    async with server, serve(relay, '127.0.0.1', args.relay_port, ping_interval=None):
        print('peers: ready', flush=True)
        await asyncio.Future()


if __name__ == '__main__':
    asyncio.run(main())
