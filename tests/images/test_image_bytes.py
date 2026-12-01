"""Published URLs must keep returning the same bytes: v1-v5 PNG and v5 w1.

The SHA-256 baseline is recorded on amd64, the architecture of the image
service in production; arm64 renders some of these images differently.
Regenerate it after an intentional change, see docs/development.md.
"""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import platform
import unittest

HAS_RENDERER = all(importlib.util.find_spec(name) for name in ('azarashi', 'matplotlib', 'numpy'))
if HAS_RENDERER:
    from image_service import render, render_preview, render_v2, render_v3, render_v4
    from tools.preview.gallery_catalog import load_cases

BASELINE = Path(__file__).with_name('image_bytes_amd64.json')
# One gallery case per report category, plus a release and a cancellation.
CASES = ('typhoon-track', 'hypocenter', 'weather', 'eew', 'seismic-intensity', 'tsunami-release',
         'volcano', 'ash-detail', 'flood-issue', 'nwp', 'marine', 'dcx-municipality',
         'dcx-prefectures', 'dcx-ellipse', 'dcx-outside-japan', 'weather-cancel', 'nankai-cancel')


def current():
    cases = {case.slug: case.records for case in load_cases()}
    renderers = {'v1/png': render.render, 'v2/png': render_v2.render, 'v3/png': render_v3.render,
                 'v4/png': render_v4.render, 'v5/png': render_preview.render}
    result = {}
    for slug in CASES:
        for name, draw in renderers.items():
            result[f'{name}/{slug}'] = sha256(draw(cases[slug]).png).hexdigest()
        result[f'v5/w1/{slug}'] = sha256(render_preview.render_webp(cases[slug]).data).hexdigest()
    return result


@unittest.skipUnless(HAS_RENDERER, 'Image bytes need the isolated image renderer')
@unittest.skipUnless(platform.machine() == 'x86_64', 'The baseline is recorded on amd64')
class ImageBytesTests(unittest.TestCase):
    maxDiff = None

    def test_published_versions_render_the_recorded_bytes(self):
        self.assertEqual(current(), json.loads(BASELINE.read_text()))


if __name__ == '__main__':  # Rewrites the baseline from this machine.
    BASELINE.write_text(json.dumps(current(), indent=2) + '\n')
