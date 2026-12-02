"""Flood forecasts drawn on JMA's exact forecast-reach flow lines.

Every component of a received forecast reach remains visible. These lines are
neither river banks nor inundation polygons, and the label anchors are points
on the source flow lines rather than invented observation stations.
"""

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import zlib

import numpy as np

from image_service import map_base_v3 as terrain
from image_service import preview_context as context
from image_service import region_map as layout


ASSETS = Path(__file__).parent / 'assets' / 'preview'
MAX_GEOMETRY_BYTES = 8 * 1024 * 1024
CASING = '#e8edf1'


@lru_cache(maxsize=1)
def verify_assets():
    terrain.verify_assets()
    context.verify_assets()
    manifest = json.loads((ASSETS / 'flood_manifest.json').read_text())
    for name in ('flood.geojson.zlib', 'FLOOD_NOTICE.txt'):
        if hashlib.sha256((ASSETS / name).read_bytes()).hexdigest() != manifest[name]['sha256']:
            raise RuntimeError('Flood assets do not match their reviewed source')
    return True


@lru_cache(maxsize=1)
def _rivers():
    verify_assets()
    decoder = zlib.decompressobj()
    raw = decoder.decompress((ASSETS / 'flood.geojson.zlib').read_bytes(), MAX_GEOMETRY_BYTES + 1)
    if len(raw) > MAX_GEOMETRY_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise RuntimeError('Invalid compressed flood geometry')
    collection = json.loads(raw)
    if collection.get('type') != 'FeatureCollection' or not isinstance(collection.get('features'), list):
        raise RuntimeError('Invalid flood feature collection')
    features = {}
    for feature in collection['features']:
        code = feature.get('properties', {}).get('code')
        if (
            feature.get('type') != 'Feature'
            or not isinstance(code, str)
            or len(code) != 12
            or not code.isascii()
            or not code.isdecimal()
            or int(code) <= 0
            or int(code) in features
        ):
            raise RuntimeError('Invalid or duplicated flood forecast code')
        # Validate all parts, not just the line picked as a label anchor.
        _parts(feature)
        features[int(code)] = feature
    if not features:
        raise RuntimeError('Empty flood forecast catalogue')
    return features


def _parts(feature):
    # The shared line decoder retains disconnected parts and validates finite
    # geographic coordinates. Japanese reaches share a single longitude frame.
    parts = layout._geometry(feature, 'tsunami', 139.0)
    if any(not np.any(np.linalg.norm(np.diff(part, axis=0), axis=1) > 0) for part in parts):
        raise ValueError('Degenerate flood flow line')
    return parts


def _anchor(parts):
    """Halfway along the longest component, always on a source line segment."""
    lengths = [np.linalg.norm(np.diff(part, axis=0), axis=1) for part in parts]
    index = max(range(len(parts)), key=lambda i: float(lengths[i].sum()))
    points, lengths = parts[index], lengths[index]
    distance = float(lengths.sum()) / 2
    for start, end, length in zip(points[:-1], points[1:], lengths, strict=True):
        if length > 0 and distance <= length:
            return tuple(start + (end - start) * (distance / length))
        distance -= float(length)
    raise ValueError('Cannot place a flood label on the flow line')


def _check_shared_segments(feature, level, levels):
    """Reject conflicting colours on the pinned source's shared flow segments.

    All five positive-length overlaps in the reviewed catalogue share identical
    source edges. Compare their original vertices, independent of direction;
    touching endpoints and duplicate zero-length vertices are not overlaps.
    """
    geometry = feature['geometry']
    lines = [geometry['coordinates']] if geometry['type'] == 'LineString' else geometry['coordinates']
    for line in lines:
        for start, end in zip(line[:-1], line[1:], strict=True):
            segment = tuple(sorted((tuple(start), tuple(end))))
            if segment[0] == segment[1]:
                continue
            if levels.setdefault(segment, level) != level:
                raise ValueError('Overlapping flood reaches have different warning levels')
