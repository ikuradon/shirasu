"""Ash forecasts over municipal outlines; no inferred plume or deposition field."""

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import zlib

from image_service import map_base_v3 as terrain
from image_service import preview_context as context
from image_service import region_map as layout
from image_service import volcano_map


ASSETS = Path(__file__).parent / 'assets' / 'preview'


@lru_cache(maxsize=1)
def verify_assets():
    terrain.verify_assets()
    volcano_map.verify_assets()
    context.verify_assets()
    manifest = json.loads((ASSETS / 'municipalities_manifest.json').read_text())
    for name in ('municipalities.geojson.zlib', 'MUNICIPALITIES_NOTICE.txt'):
        if hashlib.sha256((ASSETS / name).read_bytes()).hexdigest() != manifest[name]['sha256']:
            raise RuntimeError('Municipal assets do not match their reviewed source')
    return True


@lru_cache(maxsize=1)
def _municipalities():
    verify_assets()
    decoder = zlib.decompressobj()
    data = decoder.decompress((ASSETS / 'municipalities.geojson.zlib').read_bytes(), 64 * 1024 * 1024 + 1)
    if len(data) > 64 * 1024 * 1024 or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise RuntimeError('Invalid compressed municipal geometry')
    collection = json.loads(data)
    if collection.get('type') != 'FeatureCollection':
        raise RuntimeError('Invalid municipal feature collection')
    features = {}
    for feature in collection['features']:
        code = layout._code(feature['properties']['code'])
        if (
            code in features
            or feature.get('type') != 'Feature'
            or feature['geometry']['type'] not in ('Polygon', 'MultiPolygon')
        ):
            raise RuntimeError('Duplicate or invalid municipal feature')
        features[code] = feature
    return features
