#!/usr/bin/env python3
"""Write the site's map sample posts (site/tests/fixtures/map-sample.json) from the public recordings.

Each post is signed by a throwaway key with the receiver's own text and tags
(shirasu.service.Nostr.build_event, shirasu/reports/tags.py), so the page's
tag reader is tested against what the receiver really signs. The page shows
them only with ?map=sample (a local preview, never fetched in production) and
moves them into the last 72 hours by their "age". One post without machine
tags stands for posts made before them, and one for a post whose area labels
were left out (truncated).

usage (from the repository root): python3 tools/preview/site_map_sample.py
"""

import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azarashi.reports import dcr  # noqa: E402
from nostr_sdk import Keys  # noqa: E402

from shirasu import service  # noqa: E402
from shirasu.outbox import report_key  # noqa: E402
from shirasu.reports.format import report_message  # noqa: E402
from shirasu.reports.tags import AREA, report_tags  # noqa: E402
from shirasu.reports.typhoon import typhoon_summary  # noqa: E402
from tests.qzqsm_samples import decode_reports, manifest  # noqa: E402


OUTPUT = ROOT / 'site' / 'tests' / 'fixtures' / 'map-sample.json'
HOURS = 70
PER_TYPE = 4


def _reports():
    """Distinct reports, at most PER_TYPE of each kind (every typhoon point, for the summary)."""
    seen, counts, result = set(), {}, []
    for name in manifest()['recordings']:
        for report in decode_reports(name):
            if not service.is_publishable(report) or isinstance(report, dcr.NankaiTroughEarthquake):
                continue
            key, kind = report_key(report), type(report).__name__
            if key in seen or (counts.get(kind, 0) >= PER_TYPE and not isinstance(report, dcr.Typhoon)):
                continue
            seen.add(key)
            counts[kind] = counts.get(kind, 0) + 1
            result.append(report)
    return result


def _event(nostr, message, tags):
    event = nostr.build_event(message, machine_tags=service.machine_event_tags(tags))
    return json.loads(event.as_json())


def build():
    nostr = service.Nostr.__new__(service.Nostr)
    nostr.keys = Keys.generate()
    reports = _reports()
    typhoons = [report for report in reports if isinstance(report, dcr.Typhoon) and report.information_type_no != 2]
    # The points of one issuance (one typhoon, one report time) make one summary.
    issuances = {}
    for report in typhoons:
        issuances.setdefault((report.typhoon_number_raw, report.report_time), []).append(report)
    track = max(issuances.values(), key=len)
    events = [
        {'note': 'one report', 'event': _event(nostr, report_message(report), report_tags((report,)))}
        for report in reports
        if not isinstance(report, dcr.Typhoon)
    ]
    events.append({'note': 'typhoon summary', 'event': _event(nostr, typhoon_summary(track), report_tags(track))})
    volcano = next(report for report in reports if isinstance(report, dcr.Volcano))
    # What bounded() keeps at its second stage: no area labels, the values to draw and the mark.
    tags = [tag for tag in report_tags((volcano,)) if tag[-1] != AREA and tag != ['L', AREA]] + [['truncated', '1']]
    events.append({'note': 'truncated area labels', 'event': _event(nostr, report_message(volcano), tags)})
    old = json.loads((ROOT / 'site' / 'tests' / 'fixtures' / 'events.json').read_text(encoding='utf-8'))[0]
    events.append({'note': 'before machine tags', 'event': old})
    step = HOURS * 3600 // len(events)
    for index, item in enumerate(events):
        item['age'] = 300 + index * step
    return events


def main():
    events = build()
    OUTPUT.write_text(json.dumps(events, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(f'wrote {len(events)} sample posts to {OUTPUT.relative_to(ROOT)}', file=sys.stderr)


if __name__ == '__main__':
    main()
