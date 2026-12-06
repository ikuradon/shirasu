"""Controlled hashtags shared by posts and offline checks.

Only the footer created here becomes Nostr hashtag metadata. Hashtags quoted
inside a bulletin, attachment URL or raw NMEA record are not indexed.
"""

# Posts before 2026-12 ended with this notice; it is only read back now.
LEGACY_ATTRIBUTION = '出典・利用条件：https://github.com/ikuradon/shirasu/blob/main/licenses/README.md'
_DCR_TAGS = {
    'Typhoon': '台風',
    'Hypocenter': '地震',
    'SeismicIntensity': '地震',
    'EarthquakeEarlyWarning': '地震',
    'Tsunami': '津波',
    'NorthwestPacificTsunami': '津波',
    'Weather': '気象情報',
    'Volcano': '火山',
    'AshFall': '降灰',
    'Flood': '洪水',
    'Marine': '海上警報',
    'NankaiTroughEarthquake': '南海トラフ',
}
_DCX_TAGS = {'LAlert': 'Lアラート', 'JAlert': 'Jアラート', 'MTInfo': '自治体情報', 'OutsideJapan': '海外災害情報'}
# Prefectures in JIS X 0401 order (1 = 北海道 ... 47 = 沖縄県), as the machine tag ISO-3166-2 JP-xx counts them.
PREFECTURES = (
    '北海道', '青森県', '岩手県', '宮城県', '秋田県', '山形県', '福島県', '茨城県', '栃木県', '群馬県',
    '埼玉県', '千葉県', '東京都', '神奈川県', '新潟県', '富山県', '石川県', '福井県', '山梨県', '長野県',
    '岐阜県', '静岡県', '愛知県', '三重県', '滋賀県', '京都府', '大阪府', '兵庫県', '奈良県', '和歌山県',
    '鳥取県', '島根県', '岡山県', '広島県', '山口県', '徳島県', '香川県', '愛媛県', '高知県', '福岡県',
    '佐賀県', '長崎県', '熊本県', '大分県', '宮崎県', '鹿児島県', '沖縄県',
)  # fmt: skip
NATIONWIDE = '全国'
# A report naming more prefectures than this gets #全国 instead of the names. The one place to change it.
MAX_PREFECTURE_HASHTAGS = 10
_AREA_TAGS = (*PREFECTURES, NATIONWIDE)
_DISPLAY_TAGS = {
    value.lower(): value for value in ('QZSS', *_DCR_TAGS.values(), *_DCX_TAGS.values(), '訓練', *_AREA_TAGS)
}


def area_hashtags(prefectures):
    """Prefecture names in JIS order for JIS prefecture numbers, or #全国 above MAX_PREFECTURE_HASHTAGS."""
    numbers = sorted({number for number in prefectures if type(number) is int and 1 <= number <= len(PREFECTURES)})
    if len(numbers) > MAX_PREFECTURE_HASHTAGS:
        return (NATIONWIDE,)
    return tuple(PREFECTURES[number - 1] for number in numbers)


def _report_areas(report):
    """The prefectures the machine tags (``ISO-3166-2``) name; none if the tags cannot be made."""
    from shirasu.reports.tags import report_prefectures

    try:
        return area_hashtags(report_prefectures(report))
    except (ValueError, AttributeError, KeyError, TypeError):
        return ()  # A hashtag is never a reason not to post.


def report_hashtags(report):
    """Choose a report-family tag without inferring a hazard from free text."""
    # Footer inspection does not need the decoder in image/release packages.
    from azarashi.reports import dcr, dcx

    kind = type(report)
    dcr_tags = {getattr(dcr, name): label for name, label in _DCR_TAGS.items()}
    dcx_tags = {getattr(dcx, name): label for name, label in _DCX_TAGS.items()}
    if isinstance(report, dcr.Base):
        training = type(report.report_classification_no) is int and report.report_classification_no == 7
        label = dcr_tags.get(kind)
        areas = _report_areas(report) if label else ()
        return ('QZSS',) + ((label,) if label else ()) + areas + (('訓練',) if training else ())
    if kind in dcx_tags:
        camf = report.camf
        known_version = type(camf.vn) is int and camf.vn in (0, 1) and report.dcx_version == camf.vn
        training = known_version and type(camf.a1) is int and camf.a1 == 0
        return ('QZSS', dcx_tags[kind]) + _report_areas(report) + (('訓練',) if training else ())
    return ('QZSS',)


def _hashtags(values):
    result = []
    for value in values:
        if not isinstance(value, str) or value.lower() not in _DISPLAY_TAGS:
            raise ValueError('Unknown posting hashtag')
        canonical = _DISPLAY_TAGS[value.lower()]
        if canonical not in result:
            result.append(canonical)
    if result:
        kinds = [value for value in result if value not in ('QZSS', '訓練') and value not in _AREA_TAGS]
        areas = [value for value in result if value in _AREA_TAGS]
        training = [value for value in result if value == '訓練']
        numbers = [PREFECTURES.index(value) for value in areas if value != NATIONWIDE]
        # QZSS, at most one report type, its areas (#全国 alone, or prefectures in JIS order), then #訓練.
        # The count is not limited here: a post written under another MAX_PREFECTURE_HASHTAGS stays readable.
        if (
            result != ['QZSS', *kinds, *areas, *training]
            or len(kinds) > 1
            or (NATIONWIDE in areas and len(areas) > 1)
            or numbers != sorted(set(numbers))
        ):
            raise ValueError('Use QZSS, at most one report type, its areas in JIS order, and an optional training tag')
    return tuple(result)


def post_message(text, sentences, *, hashtags=()):
    """Append metadata while retaining the bulletin and original record order."""
    tags = _hashtags(hashtags)
    if tags:
        text += '\n\n' + ' '.join('#' + tag for tag in tags)
    return '\n'.join((text, '---', *(f'NMEA: {sentence}' for sentence in sentences)))


def message_hashtags(message):
    """Read only our final footer, returning lowercase NIP-24 tag values."""
    body, separator, records = message.rpartition('\n---\n')
    if not separator or not records or not all(line.startswith('NMEA: ') for line in records.split('\n')):
        return ()
    body = body.removesuffix('\n\n' + LEGACY_ATTRIBUTION)
    _, separator, line = body.rpartition('\n\n')
    if not separator:
        return ()
    tokens = line.split(' ')
    if not tokens or any(not token.startswith('#') for token in tokens):
        return ()
    try:
        tags = _hashtags(token[1:] for token in tokens)
    except ValueError:
        return ()
    return tuple(tag.lower() for tag in tags)
