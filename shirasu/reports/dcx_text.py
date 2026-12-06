"""Japanese post text for DCX (J-Alert, L-Alert, local government, outside Japan).

Written like the other shirasu reports (a 【】 header, JST times, ■ sections)
instead of azarashi's English ``str()``. Everything printed comes from the
decoded fields and the Japanese tables in ``dcx_ja``; nothing is inferred.
A DCX message carries no issue time, so the one time shown is the expected
hazard onset (A6/A7), labelled as such, never as 発表時刻. A value the tables do
not define is written as 未定義, never as the decoder's English or a raw code.
"""

import math

from azarashi.definitions.camf.d_fields import d1_magnitude_on_richter_scale, d2_seismic_coefficient
from azarashi.definitions.qzss.dcx.ex1_target_area_code import ex1_target_area_code_ja
from azarashi.reports import dcx

from shirasu.common import JST
from shirasu.reports import dcx_ja as ja


_TITLES = {
    dcx.LAlert: 'Lアラート',
    dcx.JAlert: 'Jアラート',
    dcx.MTInfo: '自治体情報',
    dcx.OutsideJapan: '海外災害情報',
}
_DEFAULT_TITLE = 'DCX通報'
_CLEAR = 3
_UNDEFINED = '未定義'
_EX9_CITY_SHIFTS = (48, 32, 16, 0)
# One shared CAMF identifier; a country with its own providers keeps their names.
_JAPAN = 111


def _int(value):
    return value if type(value) is int else None


def dcx_header(report):
    """Same shape as ``report_header``: a marker, then the title and the state."""
    title = _TITLES.get(type(report), _DEFAULT_TITLE)
    state = _int(getattr(report.camf, 'a1', None))
    if state == 0:
        return f'【訓練・試験】{title}'
    return f'【{title}】{ja.MESSAGE_STATE.get(state, "")}'


def _degrees(lat, lon):
    latitude = f'{"北緯" if lat >= 0 else "南緯"}{abs(lat):.6f}°'
    longitude = f'{"東経" if lon >= 0 else "西経"}{abs(lon):.6f}°'
    return f'{latitude}・{longitude}'


def _number(value, places=3):
    return f'{value:.{places}f}'.rstrip('0').rstrip('.')


def _ellipse(lat, lon, major, minor, azimuth=None):
    text = f'中心 {_degrees(lat, lon)}、半長軸{_number(major)}km・半短軸{_number(minor)}km'
    return text if azimuth is None else text + f'、方位{_number(azimuth, 5)}°'


def _time(value):
    if value is None or value.utcoffset() is None:
        return None
    at = value.astimezone(JST)
    return f'{at.month}月{at.day}日 {at:%H:%M} JST'


def _instruction(code, text, library):
    """The Japanese for one international instruction; 未定義 for a code no table defines."""
    if not text:
        return None
    number = code.rsplit('-', 1)[-1] if isinstance(code, str) else ''
    return ja.INSTRUCTION[library].get(int(number) if number.isdigit() else -1, _UNDEFINED + 'の指示')


def _provider(report):
    camf = report.camf
    a3 = _int(camf.a3)
    if not a3:
        return None
    provider = ja.JAPAN_PROVIDER.get(a3) if _int(camf.a2) == _JAPAN else None
    # A provider outside Japan is a proper name; keep it, not an "Undefined ..." label.
    if provider is None and not report.a3_provider_identifier.startswith('Undefined'):
        provider = report.a3_provider_identifier
    return provider


def _city(code):
    return ex1_target_area_code_ja[code] if code in ex1_target_area_code_ja else _UNDEFINED + 'の市区町村'


def _areas(report):
    camf = report.camf
    if report.ignore_ex8_to_ex9 is False:
        if _int(camf.ex8) == 0:
            # Prefecture bits: the decoder's names are all defined.
            return tuple(report.ex9_target_area_list_ja or ())
        keys = (_int(camf.ex9) or 0,)
        return tuple(_city((keys[0] >> shift) & 0xFFFF) for shift in _EX9_CITY_SHIFTS if (keys[0] >> shift) & 0xFFFF)
    if report.ignore_ex1 is False and _int(camf.ex1):
        return (_city(camf.ex1),)
    return ()


def _facts(report):
    camf = report.camf
    a2, a4 = _int(camf.a2), _int(camf.a4)
    kind = ja.HAZARD.get(a4)
    category = ja.CATEGORY.get(report.a4_hazard_category)
    entries = (
        ('災害種別', '／'.join(part for part in (category, kind) if part) if kind else _UNDEFINED if a4 else None),
        ('重大度', ja.SEVERITY.get(_int(camf.a5))),
        ('発生見込み時刻', _time(report.a6a7_hazard_onset_datetime)),
        ('通報の有効期間', ja.DURATION.get(_int(camf.a8))),
        ('提供元', _provider(report)),
        ('対象国・地域', ja.COUNTRY.get(a2, _UNDEFINED) if a2 not in (None, _JAPAN) else None),
        ('対象地域', '、'.join(_areas(report)) or None),
    )
    return [f'{label}：{value}' for label, value in entries if value]


def _instructions(report):
    lines = []
    if report.a11_japanese_library:
        text = report.a11_japanese_library_ja
        lines.append(_UNDEFINED + 'の指示' if not text or text.startswith('Undefined') else text)
    for library, code, text in (
        ('A', report.a11_international_library_a_code, report.a11_international_library_a),
        ('B', report.a11_international_library_b_code, report.a11_international_library_b),
    ):
        line = _instruction(code, text, library)
        if line:
            lines.append(line)
    return lines


def _unverified_additional(report):
    """The decoder's additional ellipse (EX2-EX7) when it cannot be confirmed as an instruction."""
    values = (
        report.ex3_additional_ellipse_centre_latitude,
        report.ex4_additional_ellipse_centre_longitude,
        report.ex5_additional_ellipse_semi_major_axis,
        report.ex6_additional_ellipse_semi_minor_axis,
        report.ex7_additional_ellipse_azimuth,
    )
    direction = ja.DIRECTION.get(_int(report.camf.ex2))
    if direction is None or any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in values
    ):
        return '追加楕円：受信値を確認できないため、本文には示していません'
    return f'追加楕円（復号値・指示としては未確認）：{direction}、{_ellipse(*values)}'


def _range(report, evacuation, cleared=False):
    lines = []
    if report.ignore_a12_to_a16 is False:
        lines.append(
            '主範囲（楕円）：'
            + _ellipse(
                report.a12_ellipse_centre_latitude,
                report.a13_ellipse_centre_longitude,
                report.a14_ellipse_semi_major_axis,
                report.a15_ellipse_semi_minor_axis,
                report.a16_ellipse_azimuth,
            )
        )
    if report.ignore_a17_to_a18 is False:
        if report.c1_refined_latitude_of_centre_of_main_ellipse is not None:
            lines.append(
                '精密化した主範囲：'
                + _ellipse(
                    report.c1_refined_latitude_of_centre_of_main_ellipse,
                    report.c2_refined_longitude_of_centre_of_main_ellipse,
                    report.c3_refined_length_of_semi_major_axis,
                    report.c4_refined_length_of_semi_minor_axis,
                )
            )
        if report.c5_latitude_of_centre_of_hazard is not None:
            lines.append(
                'ハザードの中心：'
                + _degrees(report.c5_latitude_of_centre_of_hazard, report.c6_longitude_of_centre_of_hazard)
            )
        if report.c7_shift_of_second_ellipse_centre is not None:
            lines.append(
                f'第2楕円：主範囲の中心から半長軸方向に半長軸の{_number(report.c7_shift_of_second_ellipse_centre)}倍ずらし、'
                f'半軸は主範囲の{_number(report.c8_homothetic_factor_of_second_ellipse)}倍、'
                f'主楕円からの回転角{_number(report.c9_bearing_angle_of_second_ellipse, 5)}°'
            )
            second = _instruction(
                report.c10_instruction_library_for_second_ellipse_code,
                report.c10_instruction_library_for_second_ellipse,
                'C',
            )
            if second and second != ja.INSTRUCTION['C'][1]:
                lines.append(f'第2楕円内の指示{"（参考）" if cleared else ""}：{second}')
    if evacuation is not None:
        shape = _ellipse(
            evacuation.lat, evacuation.lon, evacuation.semi_major_km, evacuation.semi_minor_km, evacuation.azimuth
        )
        lines.append(f'追加楕円（受信値）：{shape}（東0°・北向き正）')
    elif report.ignore_ex2_to_ex7 is False:
        lines.append(_unverified_additional(report))
    return lines


def _quantities(report):
    """D1-D4 (B4 earthquake: magnitude, intensity, direction and distance to the epicentre) in Japanese."""
    camf = report.camf
    lines = []
    if report.d1_magnitude_on_richter_scale is not None:
        defined = _int(camf.d1) in d1_magnitude_on_richter_scale
        magnitude = report.d1_magnitude_on_richter_scale.split(' - ')[0].replace(' and greater', '以上')
        lines.append('マグニチュード：' + (magnitude.replace('-', '〜') if defined else _UNDEFINED))
    if report.d2_seismic_coefficient is not None:
        defined = _int(camf.d2) in d2_seismic_coefficient
        intensity = report.d2_seismic_coefficient.replace(' weak', '弱').replace(' strong', '強')
        lines.append('震度：' + (intensity if defined else _UNDEFINED))
    if report.d3_azimuth_from_centre_of_main_ellipse_to_epicentre is not None:
        lines.append(f'震央の方位（受信値）：{_number(report.d3_azimuth_from_centre_of_main_ellipse_to_epicentre)}°')
    distance = report.d4_vector_length_between_centre_of_main_ellipse_and_epicentre
    if distance is not None:
        lines.append(f'震央までの距離：主範囲の半長軸の{_number(distance)}倍')
    return lines


def _has_other_quantities(report):
    return any(
        getattr(report, name, None) is not None
        for name in vars(report)
        if name[:1] == 'd' and name[1:2].isdigit() and not name.startswith(('d1_', 'd2_', 'd3_', 'd4_'))
    )


def dcx_body(report, *, evacuation=None):
    """Everything after the header: facts, then ■ sections for instructions and ranges.

    A clear (A1=3) may still carry the instruction that applied before it. That is shown as a
    reference, so a reader does not take it for a new instruction.
    """
    cleared = _int(report.camf.a1) == _CLEAR
    received = _instructions(report)
    # "No instruction" needs no caveat; any other instruction under a clear is history.
    reference = cleared and any(item != ja.NO_INSTRUCTION for item in received)
    instructions = (
        '■ 通報に含まれる指示（解除のため参考情報で、行動を促すものではありません）' if reference else '■ 指示'
    )
    lines = _facts(report)
    for title, items in (
        (instructions, received),
        ('■ 範囲（受信値）', _range(report, evacuation, cleared)),
        ('■ ハザードの詳細（受信値）', _quantities(report)),
    ):
        if items:
            lines.extend(('', title))
            lines.extend(f'・{item}' for item in items)
    if _has_other_quantities(report):
        lines.extend(('', 'ハザードの定量情報（D欄）を含みますが、本文には示していません。'))
    return '\n'.join(lines)


def dcx_text(report, *, evacuation=None):
    return dcx_header(report) + '\n' + dcx_body(report, evacuation=evacuation)
