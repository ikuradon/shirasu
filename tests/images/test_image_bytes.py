"""Published URLs must keep returning the same bytes: v1-v5 PNG and v5 w1.

The SHA-256 baseline is recorded on amd64, the architecture of the image
service in production; arm64 renders some of these images differently.
CI sets SHIRASU_REQUIRE_IMAGE_BYTES=1 on its amd64 jobs, so a missing
renderer or another architecture fails there instead of being skipped.
Regenerate it after an intentional change, see docs/development.md.
"""

from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import platform
import unittest


HAS_RENDERER = all(importlib.util.find_spec(name) for name in ('azarashi', 'matplotlib', 'numpy'))
if HAS_RENDERER:
    from image_service import render, render_preview, render_v2, render_v3, render_v4
    from tools.preview.gallery_catalog import load_cases

AMD64 = platform.machine() == 'x86_64'
REQUIRED = os.environ.get('SHIRASU_REQUIRE_IMAGE_BYTES') == '1'
BASELINE = Path(__file__).with_name('image_bytes_amd64.json')
# One gallery case per report category, plus releases and cancellations.
CASES = ('typhoon-track', 'hypocenter', 'weather', 'eew', 'seismic-intensity', 'tsunami-warning',
         'tsunami-release', 'volcano', 'ash-detail', 'flood-issue', 'nwp', 'marine', 'dcx-municipality',
         'dcx-prefectures', 'dcx-ellipse', 'dcx-outside-japan', 'weather-cancel', 'nankai-advisory',
         'nankai-cancel')


def image_hashes():
    cases = {case.slug: case.records for case in load_cases()}
    # A complete Nankai announcement is signed as its first page only (nankai_topic_entries).
    cases['nankai-advisory'] = cases['nankai-advisory'][:1]
    renderers = {'v1/png': render.render, 'v2/png': render_v2.render, 'v3/png': render_v3.render,
                 'v4/png': render_v4.render, 'v5/png': render_preview.render}
    result = {}
    for slug in CASES:
        for name, draw in renderers.items():
            result[f'{name}/{slug}'] = sha256(draw(cases[slug]).png).hexdigest()
        result[f'v5/w1/{slug}'] = sha256(render_preview.render_webp(cases[slug]).data).hexdigest()
    return result


@unittest.skipUnless(REQUIRED or (HAS_RENDERER and AMD64), 'The baseline is compared on amd64 with the renderer')
class ImageBytesTests(unittest.TestCase):
    maxDiff = None

    def test_published_versions_render_the_recorded_bytes(self):
        self.assertTrue(HAS_RENDERER and AMD64, 'Image bytes are compared with the renderer on amd64 only')
        expected, actual = json.loads(BASELINE.read_text()), image_hashes()
        changed = {key: {'expected': expected.get(key), 'actual': actual.get(key)}
                   for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key)}
        self.assertEqual(changed, {})


if __name__ == '__main__':  # Rewrites the baseline from this machine.
    if not AMD64:
        raise SystemExit('The baseline is recorded on amd64 only')
    BASELINE.write_text(json.dumps(image_hashes(), indent=2) + '\n')
