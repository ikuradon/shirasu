"""Draw a v7 marine warning map on the v5 wide layout.

Only the marine map is new. The base map, header, right panel, locator, place
names and layout checks are v5's functions, called as they are; nothing shared
is changed. Each member area is filled in the colour of its strongest warning
and the right panel names every warning of every area. With a previous
issuance, an area with a warning that issuance lacked gets a thick white edge
and 【新】 in the list; an area it warned that this issuance does not list gets
a dashed outline (no fill) and the row 今回は警報なし.
"""

import math

from matplotlib.colors import to_rgba
from matplotlib.patches import PathPatch
import numpy as np

from image_service import preview_geometry_cache as cached_geometry
from image_service import preview_wide_layout as wide
from image_service import preview_wide_regions as maps
from image_service import region_map as geography
from image_service import render as base
from image_service.marine_regions_v7 import COLORS, LABELS, RANK, marine_plan
from image_service.regional_reports import RegionNotice


FILL_ALPHA = 0.32
EDGE_WIDTH = 1.4
NEW_EDGE, NEW_SHADOW, NEW_WIDTH = '#ffffff', '#161a1f', 5.0
DROPPED_EDGE = '#c8d0d6'
DASHES = (0, (4, 3))
LEGEND_TEXT = '#161a1f'
NEW_MARK = '【新】'
# The legend line, in figure fractions: above the source line, below the map
# body (preview_wide_layout.BODY) and left of the locator.
LEGEND_LEFT, LEGEND_RIGHT = 0.026, 0.545
LEGEND_ROWS = {1: (0.072,), 2: (0.089, 0.057)}
KEY_Y = 0.768
HEADING = '海域と警報'
COMPACT_SIZES = (13, 12, 11)


def _areas(plan):
    """Geometry of every painted member and one anchor per received code."""
    features = geography._layer('marine')
    reference = None
    painted, dropped, anchors = {}, {}, []

    def add(target, member, color):
        nonlocal reference
        points = []
        for feature in features[member]:
            lon, lat = geography._position(feature['properties'].get('anchor'))
            if reference is None:
                reference = lon
            points.append((lon + round((reference - lon) / 360) * 360, float(base._my(lat))))
            leaf = target.setdefault(member, {'color': color, 'parts': []})
            if not any(old is feature for old, _ in leaf['parts']):
                leaf['parts'].append((feature, cached_geometry.geometry(feature, 'marine', reference)))
        return points

    for code in plan.codes:
        members = []
        for member in geography._expand('marine', code):
            members.extend(add(painted, member, COLORS[plan.fills[member]]))
        # A wide code's marker stays on one actual member's representative point.
        centre = np.mean(members, axis=0)
        anchors.append(min(members, key=lambda point: (math.dist(point, centre), point)))
    for member in sorted(plan.dropped_areas):
        add(dropped, member, DROPPED_EDGE)
    full = [
        ring
        for leaf in (*painted.values(), *dropped.values())
        for _, parts in leaf['parts']
        for polygon in parts
        for ring in polygon
    ]
    full.append(np.asarray(anchors))
    return painted, dropped, anchors, full


def _paint(ax, plan, painted, dropped):
    cached_geometry.paint_regions(ax, painted, 'marine')
    areas = {}
    for artist in ax.patches:
        identity = artist.get_gid() or ''
        if identity.startswith('region-area-'):
            code = int(identity.removeprefix('region-area-'))
            artist.set_facecolor(to_rgba(painted[code]['color'], FILL_ALPHA))
            artist.set_linewidth(EDGE_WIDTH)
            areas[code] = artist
    for code in sorted(plan.new_areas):
        area = areas[code]
        # Inside the area only, so a neighbour's edge is never covered. A dark
        # band inside the white one keeps the edge visible on light fills
        # (wind is pale yellow), not only wider.
        shadow = PathPatch(
            area.get_path(),
            transform=area.get_transform(),
            facecolor='none',
            edgecolor=NEW_SHADOW,
            linewidth=NEW_WIDTH + 4,
            joinstyle='round',
            zorder=3.3,
            gid=f'marine-new-shadow-{code}',
        )
        shadow.set_clip_path(area)
        ax.add_patch(shadow)
        edge = PathPatch(
            area.get_path(),
            transform=area.get_transform(),
            facecolor='none',
            edgecolor=NEW_EDGE,
            linewidth=NEW_WIDTH,
            joinstyle='round',
            zorder=3.4,
            gid=f'marine-new-{code}',
        )
        edge.set_clip_path(area)
        ax.add_patch(edge)
        ax.add_patch(
            PathPatch(
                area.get_path(),
                transform=area.get_transform(),
                facecolor='none',
                edgecolor=painted[code]['color'],
                linewidth=EDGE_WIDTH,
                zorder=3.5,
                gid=f'marine-new-edge-{code}',
            )
        )
    for code, leaf in sorted(dropped.items()):
        path = cached_geometry.compound_path([polygon for _, parts in leaf['parts'] for polygon in parts])
        ax.add_patch(
            PathPatch(
                path,
                facecolor='none',
                edgecolor=DROPPED_EDGE,
                linewidth=1.6,
                linestyle=DASHES,
                zorder=3.2,
                gid=f'marine-dropped-{code}',
            )
        )


def _letters(fig, view, plan, anchors):
    """Letters on the map, as v5 draws them, or none when they do not fit.

    More areas than letters, or markers that would overlap, leave the map
    without letters: the colours and the named list still show every area.
    """
    notices = [RegionNotice(code, '', (), COLORS[plan.warnings[code][0]]) for code in plan.codes]
    try:
        names = maps._references(fig, view, anchors, notices)
    except ValueError:
        for artist in (*view.ax.collections, *view.ax.texts):
            if (artist.get_gid() or '').startswith(('region-anchor-', 'region-reference-')):
                artist.remove()
        return {}
    return {notice.code: name.split()[0] for notice, name in zip(notices, names, strict=True)}


def _rows(plan, letters, *, joined):
    def token(entry):
        letter = letters.get(entry.code)
        return (letter + ' ' if letter else '') + (NEW_MARK if entry.new else '') + entry.name

    rows, groups = [], {}
    for entry in plan.entries:
        groups.setdefault(entry.warning, []).append(token(entry))
    for warning in sorted(groups, key=RANK.__getitem__):
        names = groups[warning]
        rows.append(
            wide.Row(
                LABELS[warning],
                ('・'.join(names),) if joined else tuple(names),
                color=COLORS[warning],
                gid=f'marine-warning-{warning}',
            )
        )
    if plan.dropped:
        names = [item.name for item in plan.dropped]
        rows.append(
            wide.Row(
                '今回は警報なし',
                ('・'.join(names),) if joined else tuple(names),
                color=DROPPED_EDGE,
                gid='marine-dropped',
            )
        )
    return rows


def _legend(fig, plan):
    """The fill colours actually drawn, below the map in one line or two.

    The map is fitted above BODY's bottom edge, so the legend covers no area;
    it ends left of the locator and stays above the source line.
    """
    items = [('塗りの色', None), *((LABELS[warning], COLORS[warning]) for warning in plan.drawn_warnings())]
    lines, x = [[]], LEGEND_LEFT
    for value, colour in items:
        width = (wide._width(fig, value, 13) + (22 if colour else 14)) / wide.WIDTH
        if x + width > LEGEND_RIGHT and lines[-1]:
            lines.append([])
            x = LEGEND_LEFT + (wide._width(fig, '塗りの色', 13) + 14) / wide.WIDTH
        lines[-1].append((x, value, colour))
        x += width
    if len(lines) > len(LEGEND_ROWS):
        raise ValueError('Labels do not fit the image')
    for y, line in zip(LEGEND_ROWS[len(lines)], lines, strict=True):
        for x, value, colour in line:
            label = wide.text(
                fig, x, y, value, 13, LEGEND_TEXT if colour else wide.MUTED, va='center', gid='marine-legend'
            )
            if colour:
                label.set_bbox(dict(facecolor=colour, edgecolor=colour, linewidth=1.1, boxstyle='square,pad=.25'))


def _key(plan):
    """The difference's key, under the header's scope line; empty without a previous issuance."""
    if not plan.compared:
        return ''
    stamp = plan.previous_time.astimezone(base.JST).strftime('%m/%d %H:%M')
    return f'前回 {stamp} 発表との差：白枠と{NEW_MARK}は新たな警報、破線は今回は警報なし'


def _draw_key(fig, plan):
    key = _key(plan)
    if not key:
        return
    if wide._width(fig, key, 13) > wide.WIDTH * 0.69:
        raise ValueError('Wide scope does not fit')
    # Between the scope line (0.800) and the map body (BODY's top, 0.76).
    wide.text(fig, 0.026, KEY_Y, key, 13, wide.MUTED, va='bottom', gid='wide-header')


def _groups(plan, letters):
    """(title, colour, names, gid) per listed warning, strongest first, then the dropped areas."""

    def token(entry):
        letter = letters.get(entry.code)
        return (letter + ' ' if letter else '') + (NEW_MARK if entry.new else '') + entry.name

    names = {}
    for entry in plan.entries:
        names.setdefault(entry.warning, []).append(token(entry))
    groups = [
        (LABELS[warning], COLORS[warning], names[warning], f'marine-warning-{warning}')
        for warning in sorted(names, key=RANK.__getitem__)
    ]
    if plan.dropped:
        groups.append(('今回は警報なし', DROPPED_EDGE, [item.name for item in plan.dropped], 'marine-dropped'))
    return groups


def _rows(plan, letters, *, joined):
    return [
        wide.Row(title, ('・'.join(names),) if joined else tuple(names), color=colour, gid=gid)
        for title, colour, names, gid in _groups(plan, letters)
    ]


def _wrap_names(fig, names, size, width):
    """Names joined by ・, breaking lines between names; a name wider than a line wraps on its own."""
    lines, current = [], ''
    for name in names:
        candidate = current + '・' + name if current else name
        if current and wide._width(fig, candidate + '・', size) > width:
            lines.append(current + '・')
            candidate = name
        if wide._width(fig, candidate, size) > width:
            *full, candidate = wide._wrap(fig, candidate, size, width)
            lines.extend(full)
        current = candidate
    if current:
        lines.append(current)
    return lines


def _compact_sidebar(fig, heading, groups):
    """A denser right panel for issuances v5's sidebar cannot hold (it stops at 14 pt).

    Every name is kept: smaller text and tighter lines, never fewer names. The
    text ends above the reserved logo corner; layout.validate checks it.
    """
    width = (wide.PANEL_RIGHT - wide.PANEL_LEFT) * wide.WIDTH - 10
    corner = wide.RESERVED_CORNER.get()
    bottom = (corner[3] * wide.HEIGHT if corner else 0) + 6
    bottom = max(bottom, 0.055 * wide.HEIGHT)
    top = 0.929 * wide.HEIGHT
    for size in COMPACT_SIZES:
        step = size * wide.DPI / 72 * 1.18
        blocks = [('heading', heading, 21, wide.WHITE, 40, 'wide-sidebar-heading')]
        for title, colour, names, gid in groups:
            for line in wide._wrap(fig, title, size + 1, width, True):
                blocks.append(('title', line, size + 1, colour, step + 2, gid))
            for line in _wrap_names(fig, names, size, width - 6):
                blocks.append(('line', line, size, wide.WHITE, step, gid))
            blocks.append(('gap', '', size, wide.WHITE, 6, None))
        if top - sum(block[4] for block in blocks) >= bottom:
            break
    else:
        raise ValueError('Complete sidebar does not fit')
    y = top
    for kind, value, size, colour, height, gid in blocks:
        if kind != 'gap':
            x = wide.PANEL_LEFT + (0 if kind == 'heading' else 0.005)
            bold = kind in ('heading', 'title')
            label = wide.text(fig, x, y / wide.HEIGHT, value, size, colour, bold=bold, va='top', gid=gid)
            label._wide_sidebar = True
        y -= height


def _sidebar(fig, plan, letters):
    """v5's sidebar, one name per line, then shared lines, then v7's denser panel."""
    for joined in (False, True):
        try:
            wide.sidebar(fig, HEADING, _rows(plan, letters, joined=joined))
            return
        except ValueError:
            continue
    _compact_sidebar(fig, HEADING, _groups(plan, letters))


def draw_marine(fig, reports, previous=()):
    """Draw the current issuance (``reports``); ``previous`` only for the difference."""
    reports = tuple(reports)
    plan = marine_plan(reports, previous)
    painted, dropped, anchors, full = _areas(plan)
    view = wide.map_axes(fig, full, full=full)
    _paint(view.ax, plan, painted, dropped)
    letters = _letters(fig, view, plan, anchors)
    scope = '地方海上予報区 / 塗りは海域で最も強い警報' + (' / 記号は右欄と対応' if letters else '')
    wide.header(fig, reports[0], '海上警報', scope)
    _draw_key(fig, plan)
    _legend(fig, plan)
    _sidebar(fig, plan, letters)
    return plan
