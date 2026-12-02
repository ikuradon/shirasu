"""Version 4: per-information weather colours; older categories stay identical."""

from azarashi.reports import dcr
from matplotlib import patheffects
from matplotlib.text import Text

from image_service import render as v1
from image_service import render_v2 as v2
from image_service import render_v3 as v3
from image_service import map_v4
from image_service.weather_map_v4 import weather_plan


def verify_assets():
    return v3.verify_assets()


def render(records):
    records = tuple(records)

    def draw(fig, reports):
        first = reports[0]
        if type(first) is not dcr.Weather or first.information_type_no == 2:
            return v3.render(records)
        try:
            plan = weather_plan(reports)
            map_v4.draw_map(fig, plan)
            v3._header(fig, first, plan)
            v3._footer(fig, plan)
        except ValueError:
            # Preserve the complete report as text if any value or label
            # cannot be represented; never revert to v3's category colours.
            return v2.render(records)
        for label in fig.findobj(Text):
            if not (label.get_gid() or '').startswith('weather-hazard-'):
                label.set_path_effects([patheffects.withStroke(linewidth=1.2, foreground=v1.SEA)])
        return None

    return v1.render_frame(records, 'shirasu-image-v4', verify_assets, draw)
