"""Offline previews and a small threaded WSGI server."""

import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--records', type=Path, help='JSON array of {nmea, received_ms} records')
    group.add_argument('--serve', action='store_true', help='serve over HTTP; requires SHIRASU_IMAGE_KEYS')
    parser.add_argument('--output', type=Path, help='new PNG output path for an offline preview')
    parser.add_argument('--host', default='127.0.0.1', help='listen address for --serve (default: 127.0.0.1)')
    parser.add_argument('--port', type=int, default=8080)
    rendering = parser.add_mutually_exclusive_group()
    rendering.add_argument(
        '--version',
        choices=('v1', 'v2', 'v3', 'v4'),
        default=None,
        help='published renderer for offline output (default: v1)',
    )
    rendering.add_argument('--preview', action='store_true', help='use unpublished offline renderer')
    parser.add_argument(
        '--cancel-reference',
        type=Path,
        help='independently confirmed original records JSON for a cancellation; --preview only',
    )
    args = parser.parse_args()
    if args.cancel_reference and (not args.preview or not args.records):
        parser.error('--cancel-reference requires --preview and --records; confirm the original independently')
    if args.serve:
        if args.preview:
            parser.error('--preview requires --records; unpublished images are offline only')
        if args.output:
            parser.error('--output requires --records')
        from socketserver import ThreadingMixIn
        from threading import BoundedSemaphore
        from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

        from image_service import preload
        from image_service.app import app

        preload.limit_memory()
        from shirasu.images.versions import RENDERERS

        class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
            # Renderers share one lock (conditional GETs render too), so threads
            # only let health checks through while a slot is free. Bound them;
            # further connections wait in the listen queue and are refused beyond it.
            daemon_threads = True
            request_queue_size = 16
            slots = BoundedSemaphore(8)

            def process_request(self, request, client_address):
                self.slots.acquire()
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    self.slots.release()
                    raise

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                    # After an image response: keep the process near its preloaded size.
                    preload.release_after_request()
                finally:
                    self.slots.release()

            def handle_error(self, request, client_address):
                # Timed-out or dropped clients are expected; keep other errors.
                if not isinstance(sys.exc_info()[1], OSError):
                    super().handle_error(request, client_address)

        class QuietHandler(WSGIRequestHandler):
            timeout = 30  # seconds for each socket read or write, not for rendering

            def log_message(self, format, *args):
                # Signed URLs contain report payloads; omit access logging.
                pass

        with make_server(
            args.host, args.port, app, server_class=ThreadingWSGIServer, handler_class=QuietHandler
        ) as server:
            print(f'Image service listening on http://{args.host}:{server.server_port}', flush=True)
            # Load map data now rather than in the first requests; /healthz
            # answers 503 until it is loaded.
            preload.start(RENDERERS.values())
            server.serve_forever()
    else:
        if not args.output:
            parser.error('--records requires --output')
        if args.preview:
            from importlib.util import find_spec

            if find_spec('image_service.render_preview') is None:
                parser.error('Preview sources are not included in this package')
            from image_service.render_preview import render
        elif args.version in (None, 'v1'):
            from image_service.render import render
        elif args.version == 'v2':
            from image_service.render_v2 import render
        elif args.version == 'v3':
            from image_service.render_v3 import render
        else:
            from image_service.render_v4 import render
        records = json.loads(args.records.read_text())
        options = {}
        if args.cancel_reference:
            reference = json.loads(args.cancel_reference.read_text())
            options['cancel_reference'] = [(row['nmea'], row['received_ms']) for row in reference]
        image = render([(row['nmea'], row['received_ms']) for row in records], **options)
        with args.output.open('xb') as destination:
            destination.write(image.png)
        print(f'{image.category}: {args.output}')


if __name__ == '__main__':
    main()
