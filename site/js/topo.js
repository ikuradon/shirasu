// TopoJSON (as written by tools/assets/prepare_site_map.py) to SVG paths, without a library.
// The projection is equirectangular with longitude scaled by cos(36°): close enough for Japan.

export const VIEW = { west: 122, east: 154, south: 17, north: 46.5 };
const K = Math.cos((36 * Math.PI) / 180);
const SCALE = 40;   // SVG units per degree of latitude
export const WIDTH = Math.round((VIEW.east - VIEW.west) * K * SCALE);
export const HEIGHT = Math.round((VIEW.north - VIEW.south) * SCALE);

/** SVG coordinates of a longitude and latitude. */
export function project(lon, lat) {
  return [(lon - VIEW.west) * K * SCALE, (VIEW.north - lat) * SCALE];
}

/** Kilometres to SVG units (at the projection's standard latitude). */
export const kmToUnits = (km) => (km / 111.2) * SCALE;

/** Every arc of a topology as absolute [lon, lat] points (quantized arcs are delta-encoded). */
export function decodeArcs(topology) {
  const t = topology.transform;
  return topology.arcs.map((arc) => {
    if (!t) return arc.map(([x, y]) => [x, y]);
    let x = 0;
    let y = 0;
    return arc.map(([dx, dy]) => {
      x += dx; y += dy;
      return [x * t.scale[0] + t.translate[0], y * t.scale[1] + t.translate[1]];
    });
  });
}

function line(arcs, indexes) {
  const points = [];
  for (const i of indexes) {
    const arc = i < 0 ? [...arcs[~i]].reverse() : arcs[i];
    // Consecutive arcs share their joining point.
    points.push(...(points.length ? arc.slice(1) : arc));
  }
  return points;
}

const d = (points, close) =>
  points.map(([lon, lat], i) => {
    const [x, y] = project(lon, lat);
    return `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`;
  }).join('') + (close ? 'Z' : '');

/** The SVG path data of one geometry (Polygon, MultiPolygon, LineString, MultiLineString), or ''. */
export function geometryPath(arcs, geometry) {
  switch (geometry?.type) {
    case 'Polygon': return geometry.arcs.map((ring) => d(line(arcs, ring), true)).join('');
    case 'MultiPolygon': return geometry.arcs.map((p) => p.map((ring) => d(line(arcs, ring), true)).join('')).join('');
    case 'LineString': return d(line(arcs, geometry.arcs), false);
    case 'MultiLineString': return geometry.arcs.map((part) => d(line(arcs, part), false)).join('');
    default: return '';
  }
}

/**
 * Features of every object of a topology: {object, code, name, path, closed}.
 * Geometries without a code (the land) keep code ''.
 */
export function features(topology) {
  const arcs = decodeArcs(topology);
  const out = [];
  for (const [object, collection] of Object.entries(topology.objects || {})) {
    for (const g of collection.geometries || []) {
      const path = geometryPath(arcs, g);
      if (!path) continue;
      out.push({
        object,
        code: String(g.properties?.code ?? ''),
        name: String(g.properties?.name ?? ''),
        path,
        closed: g.type === 'Polygon' || g.type === 'MultiPolygon',
      });
    }
  }
  return out;
}
