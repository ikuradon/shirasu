"""WSGI entrypoint for the image service; images are never stored."""

import hashlib
from importlib import import_module
import os

from image_service import preload
from shirasu.images.protocol import (
    MAX_PATH_LENGTH,
    SUPPORTED_VERSIONS,
    load_keys,
    parse_path,
    path_encoding,
    path_version,
)
from shirasu.images.versions import RENDERERS, WEBP_VERSIONS


def app(environ, start_response):
    method = environ.get('REQUEST_METHOD', 'GET')
    path = environ.get('PATH_INFO', '')

    def respond(status, data, headers=()):
        start_response(status, [('Content-Length', str(len(data))), *headers])
        return [] if method == 'HEAD' else [data]

    def error(status, message, extra=()):
        return respond(
            status,
            (message + '\n').encode(),
            [('Content-Type', 'text/plain; charset=utf-8'), ('Cache-Control', 'no-store'), *extra],
        )

    if method not in ('GET', 'HEAD'):
        return error('405 Method Not Allowed', 'method not allowed', [('Allow', 'GET, HEAD')])
    if environ.get('QUERY_STRING'):
        return error('400 Bad Request', 'query parameters are not supported')
    if len(path) > MAX_PATH_LENGTH:
        return error('414 URI Too Long', 'image URL is too long')
    if path != '/healthz' and not path.startswith(tuple(f'/{version}/' for version in SUPPORTED_VERSIONS)):
        return error('404 Not Found', 'not found')
    try:
        keys = load_keys(os.environ.get('SHIRASU_IMAGE_KEYS', ''))
    except ValueError:
        return error('503 Service Unavailable', 'image service is not configured')
    if path == '/healthz':
        state = preload.status()
        if state == 'loading':
            # Images are still served meanwhile; the first ones just wait for the data.
            return error('503 Service Unavailable', 'renderer is loading map data', [('Retry-After', '10')])
        if state == 'failed':
            return error('503 Service Unavailable', 'renderer is unavailable')
        try:
            for version, module in RENDERERS.items():
                renderer = import_module(module)
                renderer.verify_assets()
                if version in WEBP_VERSIONS:
                    renderer.verify_webp_encoder()
        except Exception:
            return error('503 Service Unavailable', 'renderer is unavailable')
        return respond('200 OK', b'ok\n', [('Content-Type', 'text/plain'), ('Cache-Control', 'no-store')])
    try:
        records = parse_path(path, keys)
    except ValueError:
        return error('403 Forbidden', 'invalid image URL')
    try:
        renderer = import_module(RENDERERS[path_version(path)])
        encoding = path_encoding(path)
        preload.note_render()
        if encoding == 'png':
            image = renderer.render(records)
            data, mime = image.png, 'image/png'
        else:
            image = renderer.render_webp(records)
            data, mime = image.data, image.mime
            # An encoder failure or wrong result must never publish a PNG (or
            # a truncated/different format) under an immutable WebP URL.
            if (
                mime != 'image/webp'
                or not isinstance(data, bytes)
                or len(data) < 20
                or data[:4] != b'RIFF'
                or data[8:12] != b'WEBP'
                or int.from_bytes(data[4:8], 'little') != len(data) - 8
                or data[12:16] not in (b'VP8L', b'VP8X')
            ):
                raise RuntimeError('Unexpected WebP encoder result')
    except (ValueError, OverflowError):
        preload.note_render(False)
        return error('400 Bad Request', 'invalid report bundle')
    except Exception:
        # Never reflect signed payloads, NMEA text, key IDs or secrets in errors.
        return error('503 Service Unavailable', 'renderer is unavailable')
    tag = '"' + hashlib.sha256(data).hexdigest() + '"'
    headers = [
        ('Content-Type', mime),
        ('X-Content-Type-Options', 'nosniff'),
        ('Cache-Control', 'public, max-age=31536000, immutable'),
        ('ETag', tag),
    ]
    if environ.get('HTTP_IF_NONE_MATCH') == tag:
        start_response('304 Not Modified', headers)
        return []
    return respond('200 OK', data, headers)
