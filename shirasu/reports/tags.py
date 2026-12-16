"""Machine-readable Nostr tags for a post, made only from the decoded reports it carries.

The tags let relays and maps filter and draw posts without parsing the text
(docs/specification.md「機械が読めるタグ」). They are built from decoder fields
and the report key alone: never from gpsd, the receiver's position or name,
receipt seconds, satellites, settings or the release. Codes are the decoder's
raw values; a wide area is not expanded into its members.

Single-letter tags (``L``/``l`` labels of NIP-32 and the ``g`` geohash) can be
filtered by relays; the longer tags carry the values a map draws.
"""

from datetime import UTC, datetime
import json
import math
from typing import NamedTuple

from azarashi.definitions.qzss.dcx.ex1_target_area_code import ex1_target_area_code_ja
from azarashi.reports import dcr, dcx

from shirasu.channel import is_training_report
from shirasu.outbox import VolumeRecord, report_key
from shirasu.reports.publication import DCR_TAGS, DCX_TAGS, area_hashtags


SCHEMA = '1'
TYPE = 'shirasu.type'
FLAG = 'shirasu.flag'
AREA = 'shirasu.area'
PREFECTURE = 'ISO-3166-2'
# A typhoon summary of 32 points needs about 170; the site accepts 256 with hashtags and imeta.
MAX_TAGS = 200
MAX_BYTES = 16384
# One ["area", system, level, code...] tag keeps at most 16 elements.
AREA_CODES_PER_TAG = 13
DCR_TYPES = {
    1: 'eew',
    2: 'hypocenter',
    3: 'intensity',
    4: 'nankai',
    5: 'tsunami',
    6: 'nwpt',
    8: 'volcano',
    9: 'ashfall',
    10: 'weather',
    11: 'flood',
    12: 'typhoon',
    14: 'marine',
}
DCX_TYPES = {dcx.JAlert: 'j-alert', dcx.LAlert: 'l-alert', dcx.MTInfo: 'mt-info', dcx.OutsideJapan: 'outside-japan'}
DCR_STATES = {0: 'issued', 1: 'correction', 2: 'cancel'}
DCX_STATES = {0: 'test', 1: 'alert', 2: 'update', 3: 'all-clear'}
_GEOHASH = '0123456789bcdefghjkmnpqrstuvwxyz'
# Format v1 (docs/specification.md「機械が読めるタグ」): these systems keep their
# standard width with leading zeros; every other code is plain decimal.
CODE_WIDTHS = {'city': 7, 'weather': 6, 'flood': 12}
# Decimal places of the drawn values.
COORDINATE_PLACES = 4
AXIS_PLACES = 3
AZIMUTH_PLACES = 4
_EX9_PREFECTURE_SHIFT = 17
# Dw=0: the marine warning of a region is cleared (海上警報解除).
_MARINE_CLEAR = 0
# Marine warning codes an addendum must show at the top level: storm and typhoon.
_MARINE_SEVERE = (22, 23)


def geohash(lat, lon, precision):
    """Standard geohash of a point, ``precision`` characters long."""
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError('Coordinates out of range')
    ranges = ([-90.0, 90.0], [-180.0, 180.0])
    result, value, bits, longitude = '', 0, 0, True
    while len(result) < precision:
        bounds, coordinate = (ranges[1], lon) if longitude else (ranges[0], lat)
        middle = (bounds[0] + bounds[1]) / 2
        value <<= 1
        if coordinate >= middle:
            value |= 1
            bounds[0] = middle
        else:
            bounds[1] = middle
        longitude, bits = not longitude, bits + 1
        if bits == 5:
            result, value, bits = result + _GEOHASH[value], 0, 0
    return result


def _int(value):
    if type(value) is not int:
        raise ValueError('An integer decoder field is required')
    return value


def _codes(values):
    if not isinstance(values, (list, tuple)):
        raise ValueError('A list of codes is required')
    return [_int(value) for value in values]


def _pairs(codes, levels):
    codes, levels = _codes(codes), list(levels)
    if len(codes) != len(levels):
        raise ValueError('Codes and levels must have equal lengths')
    return zip(codes, levels, strict=True)


def _time(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return str(int(value.astimezone(UTC).timestamp()))


def _degrees(raw):
    if not isinstance(raw, dict):
        raise ValueError('Coordinates are required')
    lat = _int(raw['lat_d']) + _int(raw['lat_m']) / 60 + _int(raw['lat_s']) / 3600
    lon = _int(raw['lon_d']) + _int(raw['lon_m']) / 60 + _int(raw['lon_s']) / 3600
    return (-lat if _int(raw['lat_ns']) else lat), (-lon if _int(raw['lon_ew']) else lon)


def code_text(system, code):
    """An area code as v1 writes it: zero-padded to its system's width, else plain decimal."""
    code = _int(code)
    text = str(code)
    width = CODE_WIDTHS.get(system)
    if code < 0 or (width is not None and len(text) > width):
        raise ValueError('Area code out of range')
    return text if width is None else text.zfill(width)


def decimal_text(value, places):
    """A number rounded to ``places`` decimals (the nearest of the binary value); never ``-0``."""
    text = f'{value:.{places}f}'
    return f'{0:.{places}f}' if float(text) == 0 else text


def _prefecture(code):
    return code if 1 <= code <= 47 else None


class _Tags:
    def __init__(self):
        self.labels: dict[str, list[str]] = {}
        self.levels: dict[tuple[str, str], list[str]] = {}
        self.tags: list[list[str]] = []
        self.geohashes: list[str] = []
        # The (warning, region) pairs a marine post lists, or None for every pair of its messages.
        self.marine: set[tuple[int, int]] | None = None

    def label(self, namespace, value):
        values = self.labels.setdefault(namespace, [])
        if value not in values:
            values.append(value)

    def add(self, *values):
        tag = [str(value) for value in values]
        if tag not in self.tags:
            self.tags.append(tag)

    def time(self, name, value):
        text = _time(value)
        if text is not None:
            self.add(name, text)

    def area(self, system, code, level=None, prefecture=None):
        """A transmitted area: a label to filter on and, with a level, a value to draw."""
        text = code_text(system, code)
        if system != 'pref':
            self.label(AREA, f'{system}:{text}')
        if prefecture is not None:
            self.label(PREFECTURE, f'JP-{prefecture:02d}')
        if level is not None:
            codes = self.levels.setdefault((system, str(level)), [])
            if text not in codes:
                codes.append(text)

    def point(self, kind, lat, lon, precision, *values):
        """A point: its rounded coordinates, and the geohash of exactly those (so both name one cell)."""
        lat_text, lon_text = decimal_text(lat, COORDINATE_PLACES), decimal_text(lon, COORDINATE_PLACES)
        code = geohash(float(lat_text), float(lon_text), precision)
        # Every prefix, so a relay can filter at any precision with #g.
        for length in range(2, precision + 1):
            if code[:length] not in self.geohashes:
                self.geohashes.append(code[:length])
        self.add('point', kind, lat_text, lon_text, *values)

    def result(self, stage=0):
        """All tags, or fewer at a later stage (see bounded())."""
        tags = [['shirasu', SCHEMA]]
        for namespace, values in self.labels.items():
            if namespace == AREA and stage >= 1:
                values = [value for value in values if not value.startswith('city:')] if stage == 1 else []
            if namespace == AREA and stage >= 1 and not values:
                continue
            tags.append(['L', namespace])
            tags.extend(['l', value, namespace] for value in values)
        if stage < 3:
            for (system, level), codes in self.levels.items():
                for start in range(0, len(codes), AREA_CODES_PER_TAG):
                    tags.append(['area', system, level, *codes[start : start + AREA_CODES_PER_TAG]])
            tags.extend(['g', code] for code in self.geohashes)
        tags.extend(tag for tag in self.tags if stage < 3 or tag[0] not in ('point', 'quake', 'volcano'))
        if stage:
            tags.append(['truncated', '1'])
        return tags


def _size(tags):
    return len(json.dumps(tags, ensure_ascii=False, separators=(',', ':')).encode())


def bounded(builder):
    """Keep a post within MAX_TAGS tags and MAX_BYTES of tag JSON.

    One QZQSM names at most 80 areas and a typhoon summary 32 points, so this only guards against the
    unexpected: municipality labels go first, then the other area labels, then
    the values to draw. The type, state, identifiers and times always stay.
    """
    for stage in range(4):
        tags = builder.result(stage)
        if len(tags) <= MAX_TAGS and _size(tags) <= MAX_BYTES:
            return tags
    raise ValueError('Machine tags exceed their limits')


def _eew(tags, report):
    tags.time('onset', report.occurrence_time_of_earthquake)
    values = (
        report.seismic_epicenter_raw,
        report.magnitude_raw,
        report.depth_of_hypocenter_raw,
        report.seismic_intensity_lower_limit_raw,
        report.seismic_intensity_upper_limit_raw,
    )
    tags.add('quake', *(_int(value) for value in values))
    for code in _codes(report.eew_forecast_regions_raw):
        tags.area('eew', code)


def _hypocenter(tags, report):
    tags.time('onset', report.occurrence_time_of_earthquake)
    depth, magnitude = _int(report.depth_of_hypocenter_raw), _int(report.magnitude_raw)
    lat, lon = _degrees(report.coordinates_of_hypocenter_raw)
    tags.point('hypocenter', lat, lon, 5, depth, magnitude)
    tags.add('quake', _int(report.seismic_epicenter_raw), magnitude, depth)


def _intensity(tags, report):
    tags.time('onset', report.occurrence_time_of_earthquake)
    for code, level in _pairs(report.prefectures_raw, report.seismic_intensities_raw):
        tags.area('pref', code, _int(level), _prefecture(code))


def _tsunami(tags, report):
    warning = _int(report.tsunami_warning_code_raw)
    for code, height in _pairs(report.tsunami_forecast_regions_raw, report.tsunami_heights_raw):
        tags.area('tsunami', code, f'{warning}/{_int(height)}')


def _nwpt(tags, report):
    for code, height in _pairs(report.coastal_regions_raw, report.tsunami_heights_raw):
        tags.area('nwpt', code, _int(height))


def _volcano(tags, report):
    tags.time('onset', report.activity_time)
    volcano, warning = _int(report.volcano_name_raw), _int(report.volcanic_warning_code_raw)
    tags.add('volcano', volcano, warning)
    tags.area('volcano', volcano)
    for code in _codes(report.local_governments_raw):
        tags.area('city', code, warning, _prefecture(code // 100000))


def _ash_fall(tags, report):
    tags.time('onset', report.activity_time)
    volcano = _int(report.volcano_name_raw)
    tags.add('volcano', volcano, _int(report.ash_fall_warning_type_raw))
    tags.area('volcano', volcano)
    hours = _codes(report.expected_ash_fall_times_raw)
    pairs = list(_pairs(report.local_governments_raw, report.ash_fall_warning_codes_raw))
    if len(hours) != len(pairs):
        raise ValueError('Codes and levels must have equal lengths')
    for (code, level), time in zip(pairs, hours, strict=True):
        tags.area('city', code, f'{_int(level)}/{time}', _prefecture(code // 100000))


def _weather(tags, report):
    state = _int(report.weather_warning_state_raw)
    for code, sub in _pairs(report.weather_forecast_regions_raw, report.weather_related_disaster_sub_categories_raw):
        tags.area('weather', code, f'{state}/{_int(sub)}', _prefecture(code // 10000))


def _flood(tags, report):
    for code, level in _pairs(report.flood_forecast_regions_raw, report.flood_warning_levels_raw):
        tags.area('flood', code, _int(level))


def _marine(tags, report):
    for code, level in _pairs(report.marine_forecast_regions_raw, report.marine_warning_codes_raw):
        if tags.marine is None or (_int(level), code) in tags.marine:
            tags.area('marine', code, _int(level))


def _typhoon(tags, report):
    if report.information_type_no == 2:
        return  # A cancellation names no position.
    lat, lon = _degrees(report.coordinates_of_typhoon_raw)
    target = _time(report.reference_time)
    if target is None:
        raise ValueError('A typhoon point needs its target time')
    values = (
        report.typhoon_number_raw,
        report.reference_time_type_raw,
        report.central_pressure_raw,
        report.maximum_wind_speed_raw,
    )
    number, kind, pressure, wind = (_int(value) for value in values)
    tags.point('typhoon', lat, lon, 4, number, kind, target, pressure, wind)


def _nankai(tags, report):
    tags.add('nankai', _int(report.information_serial_code_raw))


_DCR_FIELDS = {
    dcr.EarthquakeEarlyWarning: _eew,
    dcr.Hypocenter: _hypocenter,
    dcr.SeismicIntensity: _intensity,
    dcr.Tsunami: _tsunami,
    dcr.NorthwestPacificTsunami: _nwpt,
    dcr.Volcano: _volcano,
    dcr.AshFall: _ash_fall,
    dcr.Weather: _weather,
    dcr.Flood: _flood,
    dcr.Marine: _marine,
    dcr.Typhoon: _typhoon,
    dcr.NankaiTroughEarthquake: _nankai,
}


def _dcr(tags, report, key):
    category = _int(report.disaster_category_no)
    tags.label(TYPE, DCR_TYPES.get(category, 'other'))
    tags.label(FLAG, DCR_STATES.get(_int(report.information_type_no), 'unknown'))
    tags.add('qzqsm', 'dcr', category, _int(report.report_classification_no), report.information_type_no, key)
    tags.time('issued', report.report_time)
    fields = _DCR_FIELDS.get(type(report))
    if fields is not None:
        fields(tags, report)


def _jis_area(tags, code, *, prefectures):
    """A DCX administrative (JIS) code from the decoder's table, as a municipality or prefecture."""
    if code == 0 or code not in ex1_target_area_code_ja:
        return
    if code % 1000 == 0:
        if prefectures and _prefecture(code // 1000):
            tags.area('pref', code // 1000, prefecture=code // 1000)
        return
    tags.area('city', code * 100, prefecture=_prefecture(code // 1000))


def _dcx(tags, report, key):
    camf = report.camf
    state, hazard = _int(camf.a1), _int(camf.a4)
    tags.label(TYPE, DCX_TYPES[type(report)])
    tags.label(FLAG, DCX_STATES.get(state, 'unknown'))
    tags.add('qzqsm', 'dcx', DCX_TYPES[type(report)], state, hazard, key)
    tags.time('onset', getattr(report, 'a6a7_hazard_onset_datetime', None))
    if getattr(report, 'ignore_a12_to_a16', None) is False:
        values = [
            getattr(report, name, None)
            for name in (
                'a12_ellipse_centre_latitude',
                'a13_ellipse_centre_longitude',
                'a14_ellipse_semi_major_axis',
                'a15_ellipse_semi_minor_axis',
                'a16_ellipse_azimuth',
            )
        ]
        numbers = [float(value) for value in values if isinstance(value, (int, float))]
        if len(numbers) == len(values) and all(math.isfinite(value) for value in numbers):
            lat, lon, major, minor, azimuth = numbers
            tags.point(
                'ellipse',
                lat,
                lon,
                5,
                decimal_text(major, AXIS_PLACES),
                decimal_text(minor, AXIS_PLACES),
                decimal_text(azimuth, AZIMUTH_PLACES),
            )
    if type(report) in (dcx.LAlert, dcx.MTInfo) and getattr(report, 'ignore_ex1', None) is False:
        _jis_area(tags, _int(camf.ex1), prefectures=True)
    if type(report) is dcx.JAlert and getattr(report, 'ignore_ex8_to_ex9', None) is False:
        mode, bits = _int(camf.ex8), _int(camf.ex9)
        if mode == 0 and not bits & ((1 << _EX9_PREFECTURE_SHIFT) - 1):
            for bit in range(47):
                if (bits >> _EX9_PREFECTURE_SHIFT) & (1 << bit):
                    tags.area('pref', bit + 1, prefecture=bit + 1)
        elif mode == 1:
            # EX8=1 lists municipalities only; a prefecture code there is not widened.
            for shift in (48, 32, 16, 0):
                _jis_area(tags, (bits >> shift) & 0xFFFF, prefectures=False)


def report_tags(reports, *, marine=None):
    """Tags for a post of one report, or of the points of one typhoon summary.

    ``marine`` names the (warning, region) pairs a marine post lists: only those get area tags.
    """
    reports = tuple(reports)
    if not reports:
        raise ValueError('At least one report is required')
    tags = _Tags()
    if marine is not None:
        tags.marine = {(int(code), int(region)) for code, region in marine}
    for report in reports:
        if isinstance(report, dcr.Base):
            _dcr(tags, report, report_key(report))
        elif type(report) in DCX_TYPES:
            _dcx(tags, report, report_key(report))
        else:
            raise ValueError('Unsupported report for machine tags')
        if is_training_report(report):
            tags.label(FLAG, 'training')
    return bounded(tags)


def report_prefectures(report):
    """The JIS prefecture numbers the machine tags name for one report (labels ``ISO-3166-2``: ``JP-xx``)."""
    tags = _Tags()
    if isinstance(report, dcr.Base):
        _dcr(tags, report, report_key(report))
    elif type(report) in DCX_TYPES:
        _dcx(tags, report, report_key(report))
    else:
        raise ValueError('Unsupported report for machine tags')
    return sorted(int(value.removeprefix('JP-')) for value in tags.labels.get(PREFECTURE, ()))


# A weather issuance whose every area was issued this recently is a repeat (docs/design/post-volume.md 2.3).
WEATHER_REPEAT_SECONDS = 6 * 3600


def weather_volume(report, seen, now, *, channel):
    """Where a weather post goes and what it records: (on kind 1, VolumeRecord), or None if it takes no part.

    Only DCR 10 of classifications 1-3 takes part. ``seen(classification, region,
    sub_category)`` returns the area's outbox.WeatherSeen or None; ``channel`` tells
    whether a channel can take the post instead of kind 1. A repeat is an issue
    (information type 0, warning state 1) whose every area was posted with state 1
    within WEATHER_REPEAT_SECONDS. A cancellation forgets its areas.
    """
    if not isinstance(report, dcr.Weather):
        return None
    classification = _int(report.report_classification_no)
    if classification not in (1, 2, 3):
        return None
    areas = tuple(
        dict.fromkeys(
            (_int(code), _int(sub))
            for code, sub in _pairs(
                report.weather_forecast_regions_raw, report.weather_related_disaster_sub_categories_raw
            )
        )
    )
    information = _int(report.information_type_no)
    if not areas or information not in (0, 1, 2):
        return None
    if information == 2:
        return True, VolumeRecord(classification=classification, weather_areas=areas)
    state = _int(report.weather_warning_state_raw)
    if state not in (1, 2):
        return None

    def recent(area):
        record = seen(classification, *area)
        return record is not None and record.state == 1 and now - record.seen_at <= WEATHER_REPEAT_SECONDS

    repeat = channel and information == 0 and state == 1 and all(recent(area) for area in areas)
    return not repeat, VolumeRecord(classification=classification, weather_areas=areas, weather_state=state)


class ThreadKeys(NamedTuple):
    """Where a post stands among follow-ups (docs/design/post-volume.md 1章), from decoded values only.

    ``first`` keys keep the first post under them and ``latest`` keys the newest
    one. ``replies`` lists the groups of keys to look up, in order: the post
    replies to the newest root of the first group whose every key is recorded.
    """

    first: tuple[str, ...] = ()
    latest: tuple[str, ...] = ()
    replies: tuple[tuple[str, ...], ...] = ()


def _marine_keys(classification, pairs):
    """The area keys a marine post records (its warnings) and looks up (only when it clears them all)."""
    classification = _int(classification)

    def key(region):
        return f'marine-warning:{classification}:{_int(region)}'

    warned = tuple(dict.fromkeys(key(region) for code, region in pairs if _int(code) != _MARINE_CLEAR))
    cleared = () if warned else tuple(dict.fromkeys(key(region) for _, region in pairs))
    return warned, cleared


def marine_thread_keys(group_key, classification, pairs, update):
    """A marine issuance's summary listing ``pairs``; ``update`` marks an addendum (F1, then F2)."""
    group = f'marine-group:{group_key}'
    warned, cleared = _marine_keys(classification, pairs)
    replies = []
    if update and not any(code in _MARINE_SEVERE for code, _ in pairs):
        replies.append((group,))
    if cleared:
        replies.append(cleared)
    return ThreadKeys((group,), warned, tuple(replies))


def typhoon_thread_keys(group_key, update):
    """A typhoon issuance's summary (F3)."""
    group = f'typhoon-group:{group_key}'
    return ThreadKeys((group,), (), ((group,),) if update else ())


def nankai_thread_keys(group_key, mode, update):
    """A Nankai summary (F4): only a complete text is recorded or replies."""
    if mode != 'complete':
        return ThreadKeys()
    group = f'nankai-group:{group_key}'
    return ThreadKeys((group,), (), ((group,),) if update else ())


def _weather_thread_keys(report):
    state = _int(report.weather_warning_state_raw)
    classification = _int(report.report_classification_no)
    keys = tuple(
        dict.fromkeys(
            f'weather:{classification}:{_int(code)}:{_int(sub)}'
            for code, sub in _pairs(
                report.weather_forecast_regions_raw, report.weather_related_disaster_sub_categories_raw
            )
        )
    )
    if state == 1:
        return ThreadKeys(latest=keys)
    if state == 2 and keys:
        return ThreadKeys(replies=(keys,))
    return ThreadKeys()


def _jis_element(code):
    """One usable JIS area of a DCX key, or None for a code the decoder's table cannot place."""
    if code == 0 or code not in ex1_target_area_code_ja:
        return None
    if code % 1000 == 0:
        number = _prefecture(code // 1000)
        return None if number is None else f'pref-{number}'
    return f'city-{code}'


def _dcx_area_set(report):
    """The areas a DCX names, sorted, or () when it names none or one that cannot be used."""
    camf = report.camf
    areas: list[str | None] = []
    if type(report) in (dcx.LAlert, dcx.MTInfo):
        if getattr(report, 'ignore_ex1', None) is False:
            areas.append(_jis_element(_int(camf.ex1)))
    elif getattr(report, 'ignore_ex8_to_ex9', None) is False:
        mode, bits = _int(camf.ex8), _int(camf.ex9)
        if mode == 0 and not bits & ((1 << _EX9_PREFECTURE_SHIFT) - 1):
            areas = [f'pref-{bit + 1}' for bit in range(47) if (bits >> _EX9_PREFECTURE_SHIFT) & (1 << bit)]
        elif mode == 1:
            codes = [(bits >> shift) & 0xFFFF for shift in (48, 32, 16, 0)]
            # A prefecture code is dropped from the tags of this mode: it is not usable here either.
            areas = [None if code % 1000 == 0 else _jis_element(code) for code in codes if code]
    usable = [area for area in areas if area is not None]
    return tuple(sorted(set(usable))) if len(usable) == len(areas) else ()


def _dcx_thread_keys(report):
    camf = report.camf
    state = _int(camf.a1)
    # A1 means what it says only with a known CAMF version matching the DCX version.
    if type(camf.vn) is not int or camf.vn not in (0, 1) or report.dcx_version != camf.vn:
        return ThreadKeys()
    if state not in (1, 2, 3):
        return ThreadKeys()
    areas = _dcx_area_set(report)
    if not areas:
        return ThreadKeys()
    key = f'dcx:{DCX_TYPES[type(report)]}:{_int(camf.a3)}:{_int(camf.a4)}:{",".join(areas)}'
    if state == 3:
        return ThreadKeys(replies=((key,),))
    return ThreadKeys(latest=(key,))


def report_thread_keys(report, *, marine=None):
    """A report posted on its own (F2, F5, F6); ``marine`` names the pairs a marine message's post lists.

    A cancellation (information type 2) neither replies nor is replied to.
    """
    if type(report) in (dcx.JAlert, dcx.LAlert, dcx.MTInfo):
        return _dcx_thread_keys(report)
    if not isinstance(report, (dcr.Marine, dcr.Weather)) or report.information_type_no == 2:
        return ThreadKeys()
    if isinstance(report, dcr.Weather):
        return _weather_thread_keys(report)
    if marine is None:
        regions = _pairs(report.marine_forecast_regions_raw, report.marine_warning_codes_raw)
        marine = ((code, region) for region, code in regions)
    pairs = tuple(marine)
    warned, cleared = _marine_keys(report.report_classification_no, pairs)
    return ThreadKeys(latest=warned, replies=(cleared,) if cleared else ())


def report_hashtags(report):
    """The footer hashtags: QZSS, the report family, its prefectures, and 訓練; never an inferred hazard."""
    dcr_labels = {getattr(dcr, name): label for name, label in DCR_TAGS.items()}
    dcx_labels = {getattr(dcx, name): label for name, label in DCX_TAGS.items()}
    label = dcr_labels.get(type(report)) if isinstance(report, dcr.Base) else dcx_labels.get(type(report))
    if label is None:
        return ('QZSS', *(('訓練',) if is_training_report(report) else ()))
    try:
        areas = area_hashtags(report_prefectures(report))
    except ValueError:
        areas = ()  # Areas the machine tags cannot read are left out; a hashtag is never a reason not to post.
    return ('QZSS', label, *areas, *(('訓練',) if is_training_report(report) else ()))


def nankai_tags(issuance, report_keys):
    """Tags for a Nankai summary or saved page, from its stored issuance (pages are not decoded again)."""
    tags = _Tags()
    tags.label(TYPE, 'nankai')
    tags.label(FLAG, DCR_STATES.get(_int(issuance.information), 'unknown'))
    if issuance.classification == 7:
        tags.label(FLAG, 'training')
    for key in report_keys:
        tags.add('qzqsm', 'dcr', 4, _int(issuance.classification), issuance.information, key)
    tags.add('issued', str(int(issuance.issued_at)))
    tags.add('nankai', _int(issuance.serial))
    return bounded(tags)
