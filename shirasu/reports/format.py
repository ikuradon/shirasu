"""Posting text shared by live delivery and offline previews."""

from azarashi.reports import dcr, dcx

from shirasu.common import JST
from shirasu.reports import dcx_ja as ja
from shirasu.reports.dcx import MtInfoEvacuationError, is_evacuation_destination, mtinfo_evacuation
from shirasu.reports.dcx_text import dcx_body, dcx_header, dcx_text
from shirasu.reports.publication import post_message
from shirasu.reports.tags import report_hashtags


def report_header(report, title):
    training = report.report_classification_no == 7
    cancelled = report.information_type_no == 2
    markers = ('【訓練・試験】' if training else '') + ('【取消】' if cancelled else '')
    if not markers:
        return f'【{title}】{report.information_type}（{report.report_classification}）'
    details = []
    if not cancelled:
        details.append(report.information_type)
    if not training:
        details.append(report.report_classification)
    suffix = f'（{"・".join(details)}）' if details else ''
    return f'{markers}{title}{suffix}'


# Warning code (Dw) 0: 海上警報解除, the clear of a region.
MARINE_CLEAR = 0


def marine_pairs(report):
    """The (warning code, region code) pairs of one marine report, in slot order.

    A message fills its eight slots by repeating pairs, and one issuance spreads
    its pairs over several messages; both are deduplicated by the callers.
    """
    # Never let a malformed pair of arrays silently discard a warning or region.
    lengths = {
        len(values)
        for values in (
            report.marine_warning_codes,
            report.marine_warning_codes_raw,
            report.marine_forecast_regions,
            report.marine_forecast_regions_raw,
        )
    }
    if len(lengths) != 1:
        raise ValueError('Marine warning codes and regions must have equal lengths')
    return tuple(zip(report.marine_warning_codes_raw, report.marine_forecast_regions_raw, strict=True))


def marine_text(reports, *, include=None, addendum=False):
    """One post's text for marine reports of one issuance.

    Each (warning, region) pair appears once, in the order first received; the
    regions are grouped under their warning, and clears (warning code 0,
    海上警報解除) come last in their own section. Only pairs in ``include`` are
    listed when it is given; an ``addendum`` says it holds only pairs not posted
    before.
    """
    reports = tuple(reports)
    if not reports:
        raise ValueError('At least one marine report is required')
    first = reports[0]
    if first.report_time is None or first.report_time.utcoffset() is None:
        raise ValueError('Marine report time must be timezone-aware')
    at = first.report_time.astimezone(JST)
    header = report_header(first, '海上警報')
    lines = [('【追加】' + header) if addendum else header, f'発表時刻：{at.month}月{at.day}日 {at:%H:%M} JST']
    if addendum:
        lines.append('同じ発表のうち、先の投稿になかった警報・解除と海域です。')
    wanted = None if include is None else set(include)
    seen = set()
    groups: dict[tuple, list] = {}
    for report in reports:
        pairs = marine_pairs(report)
        for (code, region_code), label, region in zip(
            pairs, report.marine_warning_codes, report.marine_forecast_regions, strict=True
        ):
            if (code, region_code) in seen or (wanted is not None and (code, region_code) not in wanted):
                continue
            seen.add((code, region_code))
            # Retain both code and label: unknown or distinct codes must not merge
            # merely because their display labels happen to be identical.
            groups.setdefault((code, label), []).append(region)
    # A clear is never listed under a warning: its section follows the warnings.
    for (_, label), regions in sorted(groups.items(), key=lambda item: item[0][0] == MARINE_CLEAR):
        lines.extend(('', f'■ {label}'))
        lines.extend(f'・{region}' for region in regions)
    return '\n'.join(lines)


def _marine_text(report):
    return marine_text((report,))


def _nankai_text(report):
    if report.report_time is None or report.report_time.utcoffset() is None:
        raise ValueError('Nankai report time must be timezone-aware')
    at = report.report_time.astimezone(JST)
    # Read the decoder's assembled text once, while handling this page. It also
    # supplies the received-page count when the announcement is incomplete.
    body = report.extract_text_information()
    return '\n'.join(
        (
            report_header(report, '南海トラフ地震関連情報'),
            f'情報種別：{report.information_serial_code}',
            f'発表時刻：{at.month}月{at.day}日 {at:%H:%M} JST',
            '',
            body,
        )
    )


def _dcx_evacuation_text(report):
    """Explain the implicit main-area instruction without rewriting raw A11."""
    state = report.camf.a1
    lines = [dcx_header(report), '避難先（第2楕円）の指定を含む通報です。']
    if state == 0:
        lines.append('以下は訓練電文に含まれる指示の説明です。')
    if state == 3:
        lines.append(
            'この解除通報には、主範囲から第2楕円の避難先へ移動する'
            '既定の指示の設定が含まれています。'
            '解除の通知であり、新たな避難行動を促すものとして扱いません。'
        )
    else:
        lines.append(
            '主範囲内の人への既定の指示：危険区域を直ちに離れ、'
            '受信した第2楕円で指定された避難先へ移動し、'
            'ラジオなどで案内・情報を確認する、という内容です。'
        )
    lines.extend(
        (
            '第2楕円は通報が指定する避難先です。その範囲内への別の指示がないことと、'
            '主範囲内の人への既定の指示がないことは異なります。',
            '主範囲と第2楕円が重なる区域では、主範囲の指示が優先します。',
            '',
            '受信内容（既定の指示の補足は上記）：',
            dcx_body(report),
        )
    )
    return '\n'.join(lines)


def _mtinfo_evacuation_text(report, evacuation):
    """Retain both MTInfo instructions without importing B3 default guidance."""
    state = report.camf.a1
    action = ja.DIRECTION[evacuation.direction]
    lines = [dcx_header(report), '自治体の追加避難指示を含む通報です。']
    if state == 0:
        lines.append('以下は訓練電文に含まれる指示の説明です。')
    if state == 3:
        lines.append(
            f'この解除通報には「{action}」という追加指示の設定が含まれています。'
            '解除の通知であり、新たな避難行動を促すものとして扱いません。'
        )
    else:
        lines.append(f'通報対象者への追加指示：{action}、という内容です。')
    lines.extend(
        (
            '通報にほかの指示が含まれる場合は、追加指示と併せて参照します。',
            '',
            '受信内容（追加指示の補足は上記）：',
            dcx_body(report, evacuation=evacuation),
        )
    )
    return '\n'.join(lines)


def _dcx_text(report):
    if is_evacuation_destination(report):
        return _dcx_evacuation_text(report)
    try:
        evacuation = mtinfo_evacuation(report)
    except MtInfoEvacuationError:
        evacuation = None  # Keep the rest of the received text even when the instruction cannot be read.
    return _mtinfo_evacuation_text(report, evacuation) if evacuation is not None else dcx_text(report)


def report_message(report):
    if isinstance(report, dcr.Marine):
        text = _marine_text(report)
    elif isinstance(report, dcr.NankaiTroughEarthquake):
        text = _nankai_text(report)
    elif isinstance(report, dcx.AlertBase):
        text = _dcx_text(report)
    else:
        text = str(report)
    return post_message(text, (report.nmea,), hashtags=report_hashtags(report))
