#!/usr/bin/env python3
"""Start the packaged image service as deployed and fetch freshly signed images.

Run inside the image under test; it uses a random key and loopback HTTP only.
"""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

from shirasu.images.protocol import SUPPORTED_VERSIONS, WEBP_VERSIONS, make_path


RECORD = ('$QZQSM,58,53ADF5A111800283FC5083541042820D5047EA17994309A8622000113240198*7B', 1794121200000)
ORIGIN = 'http://127.0.0.1:8080'


def get(path, headers=None):
    request = urllib.request.Request(ORIGIN + path, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def main():
    key = secrets.token_bytes(32)
    server = subprocess.Popen(
        [sys.executable, '-B', '-m', 'image_service', '--serve', '--host', '0.0.0.0', '--port', '8080'],
        env=dict(os.environ, SHIRASU_IMAGE_KEYS=json.dumps({'check': key.hex()})))
    try:
        status = None
        # The server answers 503 while it preloads map data (about 20 s).
        for _ in range(240):
            try:
                status, _, _ = get('/healthz')
            except OSError:
                status = None
            if status not in (None, 503):
                break
            time.sleep(0.5)
        if status != 200:
            raise SystemExit('/healthz returned ' + str(status))
        checked = []
        for version, encoding in [*((version, 'png') for version in SUPPORTED_VERSIONS),
                                  *((version, 'w1') for version in WEBP_VERSIONS)]:
            path = make_path((RECORD,), 'check', key, version=version, encoding=encoding)
            status, headers, body = get(path)
            mime = 'image/png' if encoding == 'png' else 'image/webp'
            etag = '"' + hashlib.sha256(body).hexdigest() + '"'
            if status != 200 or headers['Content-Type'] != mime or headers['ETag'] != etag:
                raise SystemExit(f'{version}/{encoding} returned {status} {headers["Content-Type"]}')
            if get(path, {'If-None-Match': etag})[0] != 304:
                raise SystemExit(f'{version}/{encoding} did not revalidate')
            checked.append(f'{version}/{encoding}')
        print('Image container served ' + ', '.join(checked), flush=True)
    finally:
        server.terminate()
        server.wait(timeout=30)


if __name__ == '__main__':
    main()
