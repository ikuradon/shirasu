#!/usr/bin/env python3
"""Build the site's map data (site/map/) from the vendored JMA and Natural Earth areas.

The areas are simplified with mapshaper (a development tool only; node and npx
fetch the pinned version once). Every area code is first written as the
receiver's v1 tags write it (docs/specification.md「書式 v1」): municipalities and
DCX wards with seven digits, weather areas with six, flood rivers with twelve,
every other code as plain decimal. A code that two areas would share after this
is an error. The output is committed; tests check it without mapshaper.

usage (from anywhere): python3 tools/assets/prepare_site_map.py
"""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zlib


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'site' / 'map'
MAPSHAPER = 'mapshaper@0.6.121'
# The same widths as shirasu/reports/tags.py (CODE_WIDTHS); other systems are plain decimal.
CODE_WIDTHS = {'city': 7, 'weather': 6, 'flood': 12}
QUANTIZATION = '1e5'
AREA_SIMPLIFY = '0.5%'
CITY_SIMPLIFY = '1%'
# Layer: (source file, area system).
SOURCES = {
    'prefectures': ('vendor/jma/v2/prefectures.geojson', 'pref'),
    'eew': ('vendor/jma/v3/eew.geojson.zlib', 'eew'),
    'weather': ('vendor/jma/v3/weather.geojson.zlib', 'weather'),
    'marine': ('vendor/jma/v2/marine.geojson', 'marine'),
    'tsunami': ('vendor/jma/v2/tsunami.geojson', 'tsunami'),
    'flood': ('vendor/jma/preview/flood.geojson.zlib', 'flood'),
    'municipalities': ('vendor/jma/preview/municipalities.geojson.zlib', 'city'),
    'wards': ('vendor/jma/preview/dcx_wards.geojson.zlib', 'city'),
}
LAND = 'vendor/natural-earth/v3/land.geojson.zlib'
VOLCANOES = 'vendor/jma/v3/volcano.json'
GROUPS = {
    'eew': ('vendor/jma/v3/eew_groups.json', None),
    'weather': ('vendor/jma/v3/weather_groups.json', None),
    'marine': ('vendor/jma/v2/groups.json', 'marine'),
    'tsunami': ('vendor/jma/v2/groups.json', 'tsunami'),
}
GROUP_LAYERS = {'eew': 'eew', 'weather': 'weather', 'marine': 'marine', 'tsunami': 'tsunami'}


def code_text(system, raw):
    """An area code as the receiver's v1 tags write it."""
    text = str(raw).strip()
    if not text.isdigit() or not text.isascii():
        raise ValueError(f'Not a decimal area code: {system} {raw!r}')
    value = int(text)
    width = CODE_WIDTHS.get(system)
    if width is None:
        return str(value)
    if len(str(value)) > width:
        raise ValueError(f'Area code too long: {system} {raw!r}')
    return str(value).zfill(width)


def normalize(features, system, *, seen=None):
    """Features with v1 codes and only code and name; padded is how many codes changed."""
    seen = {} if seen is None else seen
    result, padded = [], 0
    for feature in features:
        raw = feature['properties']['code']
        code = code_text(system, raw)
        if code in seen:
            raise ValueError(f'Two areas share the code {system}:{code} ({seen[code]!r} and {raw!r})')
        seen[code] = raw
        padded += code != str(raw)
        properties = {'code': code, 'name': feature['properties']['name']}
        result.append({'type': 'Feature', 'properties': properties, 'geometry': feature['geometry']})
    return result, padded


def normalize_groups(groups, system, codes):
    """Wide areas and their members in v1 codes; every member must be an area of the layer."""
    result = {}
    for group, members in groups.items():
        key = code_text(system, group)
        values = [code_text(system, member) for member in members]
        missing = [value for value in values if value not in codes]
        if key in result or missing or not values:
            raise ValueError(f'Bad wide area {system}:{key} (missing {missing})')
        result[key] = values
    return dict(sorted(result.items(), key=lambda item: int(item[0])))


def _load(path):
    data = (ROOT / path).read_bytes()
    return json.loads(zlib.decompress(data) if path.endswith('.zlib') else data)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _mapshaper(*arguments):
    subprocess.run(['npx', '--yes', MAPSHAPER, *map(str, arguments)], check=True)


def build(output=OUTPUT):
    output = Path(output)
    with tempfile.TemporaryDirectory(prefix='shirasu-site-map-') as directory:
        source = Path(directory)
        layers, padded, city_codes = {}, {}, {}
        for layer, (path, system) in SOURCES.items():
            features, count = normalize(_load(path)['features'], system, seen=city_codes if system == 'city' else None)
            layers[layer] = {feature['properties']['code'] for feature in features}
            padded[layer] = count
            for feature in features:
                if system == 'city':
                    feature['properties']['pref'] = feature['properties']['code'][:2]
            collection = {'type': 'FeatureCollection', 'features': features}
            (source / f'{layer}.geojson').write_text(json.dumps(collection, ensure_ascii=False), encoding='utf-8')
        land = {'type': 'FeatureCollection', 'features': _load(LAND)['features']}
        (source / 'land.geojson').write_text(json.dumps(land), encoding='utf-8')

        if output.exists():
            shutil.rmtree(output)
        (output / 'city').mkdir(parents=True)
        simplify = ['-simplify', AREA_SIMPLIFY, 'weighted', 'keep-shapes', 'planar']
        islands = ['-filter-islands', 'min-area=4km2', 'remove-empty']
        topo = ['format=topojson', f'quantization={QUANTIZATION}']
        # Prefectures, EEW and weather areas in one topology share their borders.
        _mapshaper(
            '-i',
            *(source / f'{name}.geojson' for name in ('prefectures', 'eew', 'weather')),
            'combine-files',
            *simplify,
            *islands,
            '-filter-fields',
            'code,name',
            '-o',
            output / 'base.json',
            *topo,
        )
        _mapshaper(
            '-i',
            source / 'marine.geojson',
            *simplify,
            *islands,
            '-filter-fields',
            'code,name',
            '-o',
            output / 'marine.json',
            *topo,
        )
        # Tsunami coasts are small (120 KB) and include short island coasts that simplification would drop.
        _mapshaper(
            '-i',
            source / 'tsunami.geojson',
            '-filter-fields',
            'code,name',
            '-o',
            output / 'tsunami.json',
            *topo,
        )
        _mapshaper(
            '-i',
            source / 'flood.geojson',
            '-simplify',
            '10%',
            'weighted',
            'planar',
            '-filter-fields',
            'code,name',
            '-o',
            output / 'flood.json',
            *topo,
        )
        _mapshaper(
            '-i',
            source / 'land.geojson',
            'name=land',
            '-clip',
            'bbox=118,18,156,50',
            '-simplify',
            '0.5%',
            'weighted',
            'planar',
            '-filter-islands',
            'min-area=20km2',
            'remove-empty',
            '-o',
            output / 'land.json',
            'format=topojson',
            'quantization=1e4',
        )
        # Municipalities and DCX wards of one prefecture per file, read only when a post names them.
        _mapshaper(
            '-i',
            source / 'municipalities.geojson',
            source / 'wards.geojson',
            'combine-files',
            '-merge-layers',
            'force',
            'name=city',
            '-simplify',
            CITY_SIMPLIFY,
            'weighted',
            'keep-shapes',
            'planar',
            '-filter-islands',
            'min-area=1km2',
            'remove-empty',
            '-filter-fields',
            'code,name,pref',
            '-split',
            'pref',
            '-o',
            output / 'city/',
            *topo,
            'singles',
        )
        for path in sorted((output / 'city').glob('*.json')):
            topology = json.loads(path.read_text(encoding='utf-8'))
            ((name, layer),) = topology['objects'].items()
            for geometry in layer['geometries']:
                geometry['properties'].pop('pref')
            topology['objects'] = {'city': layer}
            path.unlink()
            _write(output / 'city' / f'{int(name):02d}.json', topology)

    _check(output, layers)
    groups = {}
    for system, (path, key) in GROUPS.items():
        data = _load(path)
        groups[system] = normalize_groups(data[key] if key else data, system, layers[GROUP_LAYERS[system]])
    _write(output / 'groups.json', groups)
    volcanoes = {
        code_text('volcano', code): [
            round(value['coordinates'][0], 4),
            round(value['coordinates'][1], 4),
            value['name'],
        ]
        for code, value in _load(VOLCANOES).items()
    }
    _write(output / 'volcano.json', dict(sorted(volcanoes.items(), key=lambda item: int(item[0]))))

    sources = sorted({path for path, _ in SOURCES.values()} | {LAND, VOLCANOES} | {path for path, _ in GROUPS.values()})
    files = {
        path.relative_to(output).as_posix(): {'sha256': _sha256(path), 'bytes': path.stat().st_size}
        for path in sorted(output.rglob('*.json'))
    }
    manifest = {
        'generator': 'tools/assets/prepare_site_map.py',
        'mapshaper': MAPSHAPER,
        'settings': {
            'area_simplify': AREA_SIMPLIFY,
            'city_simplify': CITY_SIMPLIFY,
            'quantization': QUANTIZATION,
            'code_widths': CODE_WIDTHS,
        },
        'sources': {path: _sha256(ROOT / path) for path in sources},
        'padded_codes': padded,
        'area_counts': {layer: len(codes) for layer, codes in layers.items()},
        'files': files,
    }
    _write(output / 'manifest.json', manifest, indent=2)
    return manifest


def _check(output, layers):
    """Every source area is in the output with a shape: simplification must not drop one."""
    found = {}
    files = [
        (output / 'base.json', None),
        (output / 'marine.json', 'marine'),
        (output / 'tsunami.json', 'tsunami'),
        (output / 'flood.json', 'flood'),
        *((path, 'city') for path in sorted((output / 'city').glob('*.json'))),
    ]
    for path, layer in files:
        topology = json.loads(path.read_text(encoding='utf-8'))
        for name, collection in topology['objects'].items():
            for geometry in collection['geometries']:
                if not geometry.get('type'):
                    raise ValueError(f'{path.name}: {geometry["properties"]["code"]} lost its shape')
                found.setdefault(layer or name, set()).add(geometry['properties']['code'])
    expected = dict(layers)
    expected['city'] = expected.pop('municipalities') | expected.pop('wards')
    for layer, codes in expected.items():
        if found.get(layer) != codes:
            raise ValueError(f'{layer}: areas differ after simplification')


def _write(path, value, indent=None):
    separators = None if indent else (',', ':')
    text = json.dumps(value, ensure_ascii=False, indent=indent, separators=separators)
    path.write_text(text + '\n', encoding='utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    manifest = build(args.output)
    total = sum(item['bytes'] for item in manifest['files'].values())
    print(
        f'wrote {len(manifest["files"])} files, {total} bytes, padded codes {manifest["padded_codes"]}', file=sys.stderr
    )


if __name__ == '__main__':
    main()
