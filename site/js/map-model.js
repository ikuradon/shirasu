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

const finite = (s, min, max) => {
  const v = Number(s);
  return typeof s === 'string' && s !== '' && Number.isFinite(v) && v >= min && v <= max ? v : null;
};

/**
 * What the map needs from a post's tags, or null for a post without v1 machine tags
 * (posts made before them are listed but not drawn).
 */
export function machineTags(tags) {
  if (!Array.isArray(tags) || !tags.some((t) => t[0] === 'shirasu' && t[1] === TAG_FORMAT)) return null;
  const labels = {};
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
        if (typeof t[1] === 'string' && typeof t[2] === 'string') (labels[t[2]] ||= []).push(t[1]);
        break;
      case 'area':
        for (const code of t.slice(3)) addArea(t[1], code, typeof t[2] === 'string' ? t[2] : null);
        break;
      case 'point': {
        const lat = finite(t[2], -90, 90);
        const lon = finite(t[3], -180, 180);
        if (['hypocenter', 'typhoon', 'ellipse'].includes(t[1]) && lat !== null && lon !== null) {
          points.push({ kind: t[1], lat, lon, values: t.slice(4) });
        }
        break;
      }
      case 'volcano':
        if (validCode('volcano', t[1])) volcanoes.push({ code: t[1], level: t[2] ?? null });
        break;
      case 'truncated': truncated = t[1] === '1'; break;
      case 'issued': issued = finite(t[1], 0, 1e11); break;
      case 'onset': onset = finite(t[1], 0, 1e11); break;
      default: break;
    }
  }
  // Area labels add what the drawn values do not name (an area without a level).
  for (const value of labels[AREA_NS] || []) {
    const i = value.indexOf(':');
    if (i > 0) addArea(value.slice(0, i), value.slice(i + 1), null);
  }
  for (const value of labels[AREA_NS] || []) {
    if (value.startsWith('volcano:') && validCode('volcano', value.slice(8)) && !volcanoes.some((v) => v.code === value.slice(8))) {
      volcanoes.push({ code: value.slice(8), level: null });
    }
  }
  const prefectures = [...new Set((labels[PREF_NS] || []).map(prefectureOf).filter(Boolean))];
  // A post that names only prefectures (J-Alert, an L-Alert for a whole prefecture, or one whose
  // other areas were left out) is drawn by them. Otherwise they only contain its areas.
  const byPrefecture = !areas.length && !volcanoes.length && !points.length;
  if (byPrefecture) for (const code of prefectures) addArea('pref', code, null);
  const flags = labels[FLAG_NS] || [];
  const type = (labels[TYPE_NS] || [])[0] || '';
  return {
    type,
    family: FAMILY[type] || '',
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

/**
 * The areas to draw: wide areas (groups.json) become their members, keeping the
 * wide code they came from, so a wide area and its members share the same borders.
 */
export function drawnAreas(areas, groups = {}) {
  const out = [];
  const seen = new Set();
  for (const a of areas) {
    const members = groups[a.system]?.[a.code];
    for (const code of members || [a.code]) {
      const key = `${a.system}:${code}`;
      if (seen.has(key)) continue;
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
