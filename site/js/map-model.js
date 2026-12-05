// Reading the receiver's machine-readable tags (format v1, docs/specification.md「機械が読めるタグ」)
// for the map. No DOM, no network: the page and its tests share this.

export const TAG_FORMAT = '1';
export const TYPE_NS = 'shirasu.type';
export const FLAG_NS = 'shirasu.flag';
export const AREA_NS = 'shirasu.area';
export const PREF_NS = 'ISO-3166-2';

/** shirasu.type to the page's report family (the `t` tag vocabulary of js/model.js). */
export const FAMILY = {
  eew: '地震', hypocenter: '地震', intensity: '地震', tsunami: '津波', nwpt: '津波', nankai: '南海トラフ',
  weather: '気象情報', flood: '洪水', typhoon: '台風', volcano: '火山', ashfall: '降灰', marine: '海上警報',
  'j-alert': 'jアラート', 'l-alert': 'lアラート', 'mt-info': '自治体情報', 'outside-japan': '海外災害情報',
};

/** Area systems drawn from the map data, by the file (layer) that holds them. nwpt has no shape. */
export const LAYER = {
  pref: 'prefectures', eew: 'eew', weather: 'weather', marine: 'marine', tsunami: 'tsunami', flood: 'flood', city: 'city',
};

// v1 code shapes: seven-digit municipalities, six-digit weather areas, twelve-digit rivers, plain decimal otherwise.
const CODE = { city: /^\d{7}$/, weather: /^\d{6}$/, flood: /^\d{12}$/ };
const DECIMAL = /^[1-9]\d{0,5}$/;
const SYSTEMS = new Set([...Object.keys(LAYER), 'nwpt', 'volcano']);
// Numbers as format v1 writes them (docs/specification.md「書式 v1」).
const COORD = /^-?\d{1,3}\.\d{4}$/;
const AXIS = /^\d{1,4}\.\d{3}$/;
const AZIMUTH = /^-?\d{1,2}\.\d{4}$/;
const INTEGER = /^\d{1,11}$/;
const LEVEL = /^\d{1,4}(\/\d{1,4})?$/;
/** Ellipses larger than this (semi-major axis, km) are listed but not drawn: they would cover the map. */
export const MAX_ELLIPSE_KM = 1000;
const PREFECTURE = /^JP-(0[1-9]|[1-3]\d|4[0-7])$/;

/** Whether a code is written as format v1 writes codes of its system. */
export function validCode(system, code) {
  return SYSTEMS.has(system) && typeof code === 'string' && (CODE[system] || DECIMAL).test(code);
}

/** The prefecture code of the map ('1'–'47') of an ISO 3166-2 label, or null. */
export function prefectureOf(label) {
  const m = PREFECTURE.exec(label);
  return m ? String(Number(m[1])) : null;
}

/** The prefecture ('01'–'47') whose municipality file holds a seven-digit city code. */
export const cityFile = (code) => code.slice(0, 2);

/** The value of a v1 number written as `pattern` and within [min, max], or null. */
const number = (s, pattern, min, max) => {
  if (typeof s !== 'string' || !pattern.test(s)) return null;
  const v = Number(s);
  return v >= min && v <= max ? v : null;
};

/** A point tag's own values checked by kind, or null (not drawn). */
function pointValues(kind, values) {
  if (kind === 'hypocenter') {
    return values.length >= 2 && values.slice(0, 2).every((v) => INTEGER.test(v)) ? values : null;
  }
  if (kind === 'typhoon') {
    // number, reference kind, target time, hPa, m/s
    const [n, k, at, hpa, wind] = values;
    return [n, k, hpa, wind].every((v) => typeof v === 'string' && /^\d{1,4}$/.test(v)) && number(at, INTEGER, 0, 1e11) !== null
      ? values : null;
  }
  if (kind === 'ellipse') {
    const major = number(values[0], AXIS, 0, MAX_ELLIPSE_KM);
    const minor = number(values[1], AXIS, 0, MAX_ELLIPSE_KM);
    const azimuth = number(values[2], AZIMUTH, -90, 90);
    return major !== null && minor !== null && azimuth !== null ? values : null;
  }
  return null;
}

/**
 * What the map needs from a post's tags, or null for a post without v1 machine tags
 * (posts made before them are listed but not drawn).
 */
export function machineTags(tags) {
  if (!Array.isArray(tags) || !tags.some((t) => t[0] === 'shirasu' && t[1] === TAG_FORMAT)) return null;
  const labels = new Map();   // namespace -> values (a Map: no inherited keys)
  const label = (ns) => labels.get(ns) || [];
  const areas = [];
  const seen = new Set();
  const points = [];
  const volcanoes = [];
  let truncated = false;
  let issued = null;
  let onset = null;
  const addArea = (system, code, level) => {
    if (!validCode(system, code) || system === 'volcano') return;
    const key = `${system}:${code}`;
    if (seen.has(key)) return;
    seen.add(key);
    areas.push({ system, code, level });
  };
  for (const t of tags) {
    switch (t[0]) {
      case 'l':
        if (typeof t[1] === 'string' && typeof t[2] === 'string') {
          if (!labels.has(t[2])) labels.set(t[2], []);
          labels.get(t[2]).push(t[1]);
        }
        break;
      case 'area':
        if (typeof t[2] === 'string' && LEVEL.test(t[2])) for (const code of t.slice(3)) addArea(t[1], code, t[2]);
        break;
      case 'point': {
        const lat = number(t[2], COORD, -90, 90);
        const lon = number(t[3], COORD, -180, 180);
        const values = pointValues(t[1], t.slice(4));
        if (lat !== null && lon !== null && values) points.push({ kind: t[1], lat, lon, values });
        break;
      }
      case 'volcano':
        if (validCode('volcano', t[1])) volcanoes.push({ code: t[1], level: typeof t[2] === 'string' && LEVEL.test(t[2]) ? t[2] : null });
        break;
      case 'truncated': truncated = t[1] === '1'; break;
      case 'issued': issued = number(t[1], INTEGER, 0, 1e11); break;
      case 'onset': onset = number(t[1], INTEGER, 0, 1e11); break;
      default: break;
    }
  }
  // Area labels add what the drawn values do not name (an area without a level).
  for (const value of label(AREA_NS)) {
    const i = value.indexOf(':');
    if (i > 0) addArea(value.slice(0, i), value.slice(i + 1), null);
  }
  for (const value of label(AREA_NS)) {
    if (value.startsWith('volcano:') && validCode('volcano', value.slice(8)) && !volcanoes.some((v) => v.code === value.slice(8))) {
      volcanoes.push({ code: value.slice(8), level: null });
    }
  }
  const prefectures = [...new Set(label(PREF_NS).map(prefectureOf).filter(Boolean))];
  // A post that names only prefectures (J-Alert, an L-Alert for a whole prefecture, or one whose
  // other areas were left out) is drawn by them. Otherwise they only contain its areas.
  const byPrefecture = !areas.length && !volcanoes.length && !points.length;
  if (byPrefecture) for (const code of prefectures) addArea('pref', code, null);
  const flags = label(FLAG_NS);
  const type = label(TYPE_NS)[0] || '';
  return {
    type,
    family: Object.hasOwn(FAMILY, type) ? FAMILY[type] : '',
    flags,
    cleared: flags.includes('cancel') || flags.includes('all-clear'),
    training: flags.includes('training'),
    areas,
    prefectures,
    byPrefecture,
    points,
    volcanoes,
    truncated,
    issued,
    onset,
  };
}

const membersOf = (groups, system, code) =>
  (Object.hasOwn(groups, system) && Object.hasOwn(groups[system], code) ? groups[system][code] : null);

/**
 * The areas to draw: wide areas (groups.json) become their members, keeping the
 * wide code they came from, so a wide area and its members share the same borders.
 * An area the post names itself keeps its own level over one widened from a wide area,
 * whichever comes first.
 */
export function drawnAreas(areas, groups = {}) {
  const named = new Set(areas.filter((a) => !membersOf(groups, a.system, a.code)).map((a) => `${a.system}:${a.code}`));
  const out = [];
  const seen = new Set();
  for (const a of areas) {
    const members = membersOf(groups, a.system, a.code);
    for (const code of members || [a.code]) {
      const key = `${a.system}:${code}`;
      if (seen.has(key) || (members && named.has(key))) continue;
      seen.add(key);
      out.push({ ...a, code, key, via: members ? a.code : null });
    }
  }
  return out;
}

const INTENSITY = { 1: '震度4未満', 2: '震度4', 3: '震度5弱', 4: '震度5強', 5: '震度6弱', 6: '震度6強', 7: '震度7' };

/** A short text for an area's level (the report's code), or ''. */
export function levelText(type, system, level) {
  if (level === null || level === undefined || level === '') return '';
  if (type === 'intensity' && system === 'pref' && INTENSITY[level]) return INTENSITY[level];
  return `コード ${level}`;
}

/**
 * Typhoon tracks of a post: points of one typhoon number in time order
 * (values: number, reference kind, target time, hPa, m/s).
 */
export function typhoonTracks(points) {
  const tracks = new Map();
  for (const p of points) {
    if (p.kind !== 'typhoon') continue;
    const number = p.values[0] ?? '';
    if (!tracks.has(number)) tracks.set(number, []);
    tracks.get(number).push(p);
  }
  for (const list of tracks.values()) list.sort((a, b) => Number(a.values[2]) - Number(b.values[2]));
  return [...tracks.values()];
}

/**
 * For each drawn area key, the posts that name it, newest first. `records` have `created_at`
 * and `map` (machineTags), already filtered by the page's conditions.
 */
export function areaIndex(records, groups = {}) {
  const index = new Map();
  for (const r of [...records].sort((a, b) => b.created_at - a.created_at)) {
    if (!r.map) continue;
    for (const a of drawnAreas(r.map.areas, groups)) {
      if (!index.has(a.key)) index.set(a.key, []);
      index.get(a.key).push({ record: r, area: a });
    }
  }
  return index;
}

/** Municipality files ('01'–'47') the drawn areas need. */
export function cityFiles(index) {
  return [...new Set([...index.keys()].filter((k) => k.startsWith('city:')).map((k) => cityFile(k.slice(5))))].sort();
}

/**
 * Posts in the map's time window: created in (end − hours, end], with tags or without.
 * `end` null means now (the slider's right end).
 */
export function inWindow(records, { end, hours, now }) {
  const to = end ?? now;
  const from = to - hours * 3600;
  return records.filter((r) => r.created_at > from && r.created_at <= to);
}

/**
 * What the map draws, as one string: the ids of the posts in order. Two different sets of posts never
 * share it (a count, the first and last id or a sum of times can be equal for different sets).
 */
export function drawKey(records) {
  return records.map((r) => r.id).join(',');
}
