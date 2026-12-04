#!/bin/bash
# Prototype only: simplify the vendored JMA / Natural Earth areas to TopoJSON and print the sizes.
# usage (from the repository root): docs/design/event-tags-map/build_geo.sh [area% default 0.5%] [municipality% default 1%] [OUT dir]
# Needs node (npx fetches mapshaper 0.6 once) and python3.
set -euo pipefail
P=${1:-0.5%}; M=${2:-1%}; OUT=${3:-${TMPDIR:-/tmp}/shirasu-geo}; Q=1e5
MS="npx --yes mapshaper@0.6"
mkdir -p "$OUT/src" "$OUT/out" "$OUT/municipalities"
python3 - "$OUT/src" <<'PY'
import shutil, sys, zlib
out = sys.argv[1] + '/'
for f, n in [('vendor/jma/v3/eew.geojson.zlib', 'eew'), ('vendor/jma/v3/weather.geojson.zlib', 'weather'),
             ('vendor/jma/preview/flood.geojson.zlib', 'flood'), ('vendor/jma/preview/municipalities.geojson.zlib', 'municipalities'),
             ('vendor/natural-earth/v3/land.geojson.zlib', 'land')]:
    open(out + n + '.geojson', 'wb').write(zlib.decompress(open(f, 'rb').read()))
for f, n in [('vendor/jma/v2/marine.geojson', 'marine'), ('vendor/jma/v2/tsunami.geojson', 'tsunami'), ('vendor/jma/v2/prefectures.geojson', 'prefectures')]:
    shutil.copy(f, out + n + '.geojson')
PY
S="$OUT/src"; O="$OUT/out"
for L in prefectures eew weather marine; do
  $MS -i "$S/$L.geojson" name=$L -simplify $P weighted keep-shapes planar -filter-islands min-area=4km2 remove-empty \
    -filter-fields code,name -o "$O/$L.topo.json" format=topojson quantization=$Q precision=0.0001
done
# Prefectures, EEW and weather areas in one topology share their common borders.
$MS -i "$S/prefectures.geojson" "$S/eew.geojson" "$S/weather.geojson" combine-files -simplify $P weighted keep-shapes planar \
  -filter-islands min-area=4km2 remove-empty -filter-fields code,name -o "$O/base.topo.json" format=topojson quantization=$Q precision=0.0001
$MS -i "$S/tsunami.geojson" name=tsunami -simplify 5% weighted planar -filter-fields code,name -o "$O/tsunami.topo.json" format=topojson quantization=$Q
$MS -i "$S/flood.geojson" name=flood -simplify 10% weighted planar -filter-fields code,name -o "$O/flood.topo.json" format=topojson quantization=$Q
$MS -i "$S/land.geojson" name=land -clip bbox=118,20,155,50 -simplify 0.5% weighted planar -filter-islands min-area=20km2 remove-empty \
  -o "$O/land.topo.json" format=topojson quantization=1e4
$MS -i "$S/municipalities.geojson" -simplify $M weighted keep-shapes planar -filter-islands min-area=1km2 remove-empty \
  -each 'pref=Math.floor(+code/100000)' -filter-fields code,name,pref -split pref -o "$OUT/municipalities/" format=topojson singles quantization=$Q
for f in "$O"/*.json; do printf "%-24s %8d B  gzip %7d B\n" "$(basename "$f")" "$(stat -c%s "$f")" "$(gzip -9c "$f" | wc -c)"; done
for f in "$OUT"/municipalities/*.json; do echo "$(stat -c%s "$f") $(gzip -9c "$f" | wc -c)"; done |
  awk '{s += $1; g += $2} END {printf "municipalities (%d files)  %8d B  gzip %7d B\n", NR, s, g}'
