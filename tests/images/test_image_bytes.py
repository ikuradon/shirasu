"""Published URLs must keep returning the same bytes: v1-v7 PNG and v5-v7 w1.

v6 is v5 with the logo, so pull requests compare it on a sample (v6_sample):
one case per category, a long legend, the cancellations over a map (their
locator moves up for the logo) and the synthetic edges. Releases set
SHIRASU_ALL_V6_IMAGE_BYTES=1 and compare every v6 image; the baseline always
holds all of them.

v7 draws marine warnings that are not cancellations itself and is v6 for
everything else, so its baseline holds the same sample, every case with such a
telegram (picked by what its records decode to) and issuances with a previous
one (v7_cases); every run compares all of it.

The SHA-256 baseline is recorded on amd64, the architecture of the image
service in production; arm64 renders some of these images differently.
CI sets SHIRASU_REQUIRE_IMAGE_BYTES=1 on its amd64 jobs, so a missing
renderer or another architecture fails there instead of being skipped.
Regenerate it after an intentional change, see docs/development.md.

Besides one gallery case per category, the corpus covers every other gallery
case, recorded broadcasts (single reports of each category in the public logs
and every multi-report announcement) and synthetic edges: a typhoon track across
the 180th meridian and regions the renderers cannot place, which must fall
back to an earlier generation exactly as before. A renderer error is part of
the published behaviour too and is recorded as such.
"""

from collections import defaultdict
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import platform
import unittest


HAS_RENDERER = all(importlib.util.find_spec(name) for name in ('azarashi', 'matplotlib', 'numpy'))
if HAS_RENDERER:
    from azarashi.reports import dcr

    from image_service import render, render_preview, render_v2, render_v3, render_v4, render_v6, render_v7
    from shirasu.images.publication import image_entry
    from tests.images.test_image_renderer import TYPHOON, change_fields
    from tests.images.test_marine_v7 import CURRENT_FRAMES, PREVIOUS_FRAMES, decode, issuance, national, recorded
    from tests.qzqsm_samples import decode_reports, manifest
    from tools.preview.gallery_catalog import load_cases

AMD64 = platform.machine() == 'x86_64'
REQUIRED = os.environ.get('SHIRASU_REQUIRE_IMAGE_BYTES') == '1'
ALL_V6 = os.environ.get('SHIRASU_ALL_V6_IMAGE_BYTES') == '1'
BASELINE = Path(__file__).with_name('image_bytes_amd64.json')
# One gallery case per report category, plus releases and cancellations.
CASES = (
    'typhoon-track',
    'hypocenter',
    'weather',
    'eew',
    'seismic-intensity',
    'tsunami-warning',
    'tsunami-release',
    'volcano',
    'ash-detail',
    'flood-issue',
    'nwp',
    'marine',
    'dcx-municipality',
    'dcx-prefectures',
    'dcx-ellipse',
    'dcx-outside-japan',
    'weather-cancel',
    'nankai-advisory',
    'nankai-cancel',
)


SINGLE_REPORTS = 3  # per recording and category
UNKNOWN_WEATHER_REGION = (61, 19, 524287)  # weather-many's first region code, undefined


def _dateline_typhoon():
    """The gallery track moved across 180 degrees, from 176E to 175W."""
    longitudes = (176, 178, 179, -179, -177, -175)
    return tuple(
        (change_fields(nmea, [(122, 1, int(lon < 0)), (123, 8, abs(lon))]), received)
        for (nmea, received), lon in zip(TYPHOON, longitudes, strict=True)
    )


def cases():
    """Every compared bundle by name, in a fixed order."""
    gallery = {case.slug: tuple(case.records) for case in load_cases()}
    # A complete Nankai announcement is signed as its first page only (nankai_topic_entries).
    for slug in ('nankai-advisory', 'nankai-ended'):
        gallery[slug] = gallery[slug][:1]
    result = {slug: gallery[slug] for slug in CASES}
    result.update((f'gallery-{slug}', records) for slug, records in gallery.items() if slug not in CASES)
    for name in manifest()['recordings']:
        by_type, announcements = defaultdict(list), defaultdict(list)
        for report in decode_reports(name):
            category = type(report).__name__
            if category in ('NankaiTroughEarthquake', 'NullMsg'):
                continue
            by_type[category].append(image_entry(report))
            if hasattr(report, 'report_classification_no'):
                # One announcement (and one typhoon) per image, as the receiver bundles them.
                announcements[
                    (
                        category,
                        report.report_time,
                        report.report_classification_no,
                        report.information_type_no,
                        getattr(report, 'typhoon_number_raw', None),
                    )
                ].append(image_entry(report))
        for category, entries in sorted(by_type.items()):
            for index, entry in enumerate(entries[:SINGLE_REPORTS]):
                result[f'recorded-{name}-{category}-{index}'] = (entry,)
        bundles = [entries for entries in announcements.values() if len(entries) > 1]
        for index, entries in enumerate(bundles):
            result[f'recorded-{name}-bundle-{index}'] = tuple(entries)
    result['edge-dateline-typhoon'] = _dateline_typhoon()
    weather = gallery['weather-many']
    result['edge-unknown-weather-region'] = (
        (change_fields(weather[0][0], [UNKNOWN_WEATHER_REGION]), weather[0][1]),
        *weather[1:],
    )
    return result


def _hash(draw, records):
    try:
        return sha256(draw(records)).hexdigest()
    except Exception as error:  # The same refusal is part of the published behaviour.
        return 'error:' + type(error).__name__


def v6_sample():
    return (
        *CASES,
        'gallery-weather-many',
        'gallery-weather-cancel-area',
        'gallery-weather-cancel-reference',
        'gallery-dcx-wards',
        'edge-dateline-typhoon',
        'edge-unknown-weather-region',
    )


def _has_marine_warning(records):
    """Whether any telegram is a marine warning that v7 draws itself (not a cancellation)."""
    return any(type(report) is dcr.Marine and report.information_type_no in (0, 1) for report in decode(records))


def v7_cases(every):
    """The bundles compared as v7: the v6 sample, every marine warning and issuances with a previous one."""
    sample = set(v6_sample())
    result = {slug: records for slug, records in every.items() if slug in sample or _has_marine_warning(records)}
    current, previous = national(30, 30)
    result.update(
        {
            # The public recording's 11:35 issuance, compared with the 05:35 one.
            'v7-marine-previous': tuple(recorded(CURRENT_FRAMES + PREVIOUS_FRAMES)),
            'v7-marine-national-previous': (*issuance(current), *issuance(previous, hour=2, minute=35)),
            # Areas only v7 can map: a wide code with a differently coloured member, and warning code 31.
            'v7-marine-wide-member': tuple(issuance([(3100, 0), (3110, 11)])),
            'v7-marine-other-warning': tuple(issuance([(2010, 31)])),
        }
    )
    return result


def image_hashes(*, all_v6=True):
    renderers = {
        'v1/png': lambda r: render.render(r).png,
        'v2/png': lambda r: render_v2.render(r).png,
        'v3/png': lambda r: render_v3.render(r).png,
        'v4/png': lambda r: render_v4.render(r).png,
        'v5/png': lambda r: render_preview.render(r).png,
        'v5/w1': lambda r: render_preview.render_webp(r).data,
        'v6/png': lambda r: render_v6.render(r).png,
        'v6/w1': lambda r: render_v6.render_webp(r).data,
    }
    result, sample = {}, set(v6_sample())
    every = cases()
    for slug, records in every.items():
        for name, draw in renderers.items():
            if all_v6 or not name.startswith('v6/') or slug in sample:
                result[f'{name}/{slug}'] = _hash(draw, records)
    for slug, records in v7_cases(every).items():
        result[f'v7/png/{slug}'] = _hash(lambda r: render_v7.render(r).png, records)
        result[f'v7/w1/{slug}'] = _hash(lambda r: render_v7.render_webp(r).data, records)
    return result


@unittest.skipUnless(REQUIRED or (HAS_RENDERER and AMD64), 'The baseline is compared on amd64 with the renderer')
class ImageBytesTests(unittest.TestCase):
    maxDiff = None

    def test_published_versions_render_the_recorded_bytes(self):
        self.assertTrue(HAS_RENDERER and AMD64, 'Image bytes are compared with the renderer on amd64 only')
        expected, actual = json.loads(BASELINE.read_text()), image_hashes(all_v6=ALL_V6)
        if not ALL_V6:
            # The baseline keeps every v6 image; a pull request compares the sample.
            sample = set(v6_sample())
            expected = {
                key: value
                for key, value in expected.items()
                if not key.startswith('v6/') or key.split('/', 2)[2] in sample
            }
        changed = {
            key: {'expected': expected.get(key), 'actual': actual.get(key)}
            for key in expected.keys() | actual.keys()
            if expected.get(key) != actual.get(key)
        }
        self.assertEqual(changed, {})


if __name__ == '__main__':  # Rewrites the baseline from this machine.
    if not AMD64:
        raise SystemExit('The baseline is recorded on amd64 only')
    BASELINE.write_text(json.dumps(image_hashes(), indent=2) + '\n')
