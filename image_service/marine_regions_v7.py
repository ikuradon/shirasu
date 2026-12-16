"""Marine warnings for image v7: a colour per warning kind and the change since the previous issuance.

The v2-v6 adapter (marine_regions.py) stays frozen: it gives every warning one
colour, and the shared painter refuses a wide area and one of its members in
different colours. v7 expands every received code to its member areas here,
fills each member with its strongest warning, and names every warning in the
list. Given the previous issuance's telegrams too, it compares (area, warning)
pairs member by member, so a wide code and its members compare alike.
"""

from dataclasses import dataclass

from azarashi.definitions.qzss.dcr.marine_forecast_region import marine_forecast_region
from azarashi.definitions.qzss.dcr.marine_warning_code import marine_warning_code
from azarashi.reports import dcr

from image_service import region_map as geography
from image_service.regional_reports import _reports


RELEASE = 0
# Strongest first. Typhoon > storm > gale > wind are one hazard in four steps;
# swell, icing, fog and the other warning are different hazards, ranked only
# to choose one fill where an area has several.
ORDER = (23, 22, 21, 20, 12, 10, 11, 31)
# Wind steps share one hue family and darken with strength; the others have
# their own hue. tests/images/test_marine_v7.py tables the contrast of each
# against the sea, the land and the right panel.
COLORS = {
    23: '#d94ad0',
    22: '#ff6a4d',
    21: '#ffb347',
    20: '#fff07a',
    12: '#5fa8ff',
    10: '#8fe3f2',
    11: '#c4b5fd',
    31: '#8bd99b',
    RELEASE: '#a7b1ba',
}
LABELS = {
    **{code: marine_warning_code[code].removeprefix('海上') for code in ORDER if code != 31},
    31: 'その他の警報',
    RELEASE: '警報解除',
}
RANK = {code: index for index, code in enumerate((*ORDER, RELEASE))}
KNOWN = frozenset(RANK)


@dataclass(frozen=True)
class Entry:
    """One received area with one warning, as listed beside the map."""

    code: int
    name: str
    warning: int
    new: bool = False


@dataclass(frozen=True)
class Dropped:
    """An area under a warning in the previous issuance and absent from this one."""

    code: int
    name: str


@dataclass(frozen=True)
class MarinePlan:
    codes: tuple[int, ...]  # received area codes, ascending
    warnings: dict  # received code -> warnings, strongest first
    fills: dict  # member area -> the warning that colours it
    entries: tuple[Entry, ...]  # by warning (strongest first), then area code
    new_areas: frozenset  # member areas with a warning the previous issuance lacked
    dropped: tuple[Dropped, ...]  # wholly dropped received codes or members, ascending
    dropped_areas: frozenset  # member areas drawn as dashed outlines
    previous_time: object = None  # the previous issuance's report time, if given

    @property
    def compared(self):
        return self.previous_time is not None

    def drawn_warnings(self):
        """The kinds that fill an area on the map, strongest first."""
        return tuple(sorted(set(self.fills.values()), key=RANK.__getitem__))


def _strongest(warnings):
    return min(warnings, key=RANK.__getitem__)


def _received(reports):
    """Received code -> warnings, in received order without repeats."""
    regions = {}
    for report in reports:
        for code, warning in zip(report.marine_forecast_regions_raw, report.marine_warning_codes_raw, strict=True):
            if type(code) is not int or code not in marine_forecast_region or code == 10000 or warning not in KNOWN:
                raise ValueError('Unknown marine area or warning')
            values = regions.setdefault(code, [])
            if warning not in values:
                values.append(warning)
    if not regions:
        raise ValueError('No marine forecast areas')
    return regions


def _members(regions):
    """Member area -> every warning received for it, directly or by a wide code."""
    members = {}
    for code, warnings in regions.items():
        for member in geography._expand('marine', code):
            values = members.setdefault(member, set())
            values.update(warnings)
    return members


def marine_plan(reports, previous=()):
    """Plan the current issuance, compared with ``previous`` when given.

    ``reports`` are one issuance's telegrams; ``previous`` are the previous
    issuance's, which v7 uses for the comparison only. A previous issuance
    that is not a valid, older one of the same kind (an unknown area or
    warning, for example) is not compared: it never changes the current map.
    """
    reports = _reports(reports, dcr.Marine)
    regions = _received(reports)
    members = _members(regions)
    fills = {member: _strongest(warnings) for member, warnings in members.items()}
    previous_time, previous_members, before = None, {}, {}
    if previous:
        try:
            previous = _reports(previous, dcr.Marine)
            if (
                previous[0].report_classification_no != reports[0].report_classification_no
                or previous[0].report_time >= reports[0].report_time
            ):
                raise ValueError('Mixed or cancelled regional announcement')
            before = _received(previous)
            previous_members = _members(before)
            previous_time = previous[0].report_time
        except ValueError:
            previous_time, previous_members, before = None, {}, {}

    def warned(warnings):
        return {warning for warning in warnings if warning != RELEASE}

    new_areas = frozenset(
        member
        for member, warnings in members.items()
        if previous_time is not None and warned(warnings) - warned(previous_members.get(member, ()))
    )
    entries = []
    for code, warnings in regions.items():
        for warning in warnings:
            new = (
                previous_time is not None
                and warning != RELEASE
                and any(warning not in previous_members.get(member, ()) for member in geography._expand('marine', code))
            )
            entries.append(Entry(code, marine_forecast_region[code], warning, new))
    entries.sort(key=lambda entry: (RANK[entry.warning], entry.code))
    dropped_areas = frozenset(
        member for member, warnings in previous_members.items() if warned(warnings) and member not in members
    )
    dropped, named = [], set()
    # Name a previous wide code when all its members dropped, else each member.
    for code in sorted(before):
        expanded = set(geography._expand('marine', code))
        if warned(before[code]) and expanded <= dropped_areas and not expanded <= named:
            dropped.append(Dropped(code, marine_forecast_region[code]))
            named.update(expanded)
    for member in sorted(dropped_areas - named):
        dropped.append(Dropped(member, marine_forecast_region[member]))
    dropped.sort(key=lambda item: item.code)
    return MarinePlan(
        codes=tuple(sorted(regions)),
        warnings={code: tuple(sorted(warnings, key=RANK.__getitem__)) for code, warnings in regions.items()},
        fills=fills,
        entries=tuple(entries),
        new_areas=new_areas,
        dropped=tuple(dropped),
        dropped_areas=dropped_areas,
        previous_time=previous_time,
    )
