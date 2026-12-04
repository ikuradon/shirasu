// Tests for the report map: the bundled area data (site/map/) and reading the receiver's tags.
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync } from 'node:fs';
import { test } from 'node:test';

import {
  FAMILY, LAYER, MAX_ELLIPSE_KM, areaIndex, cityFile, cityFiles, drawnAreas, inWindow, levelText, machineTags, prefectureOf,
  typhoonTracks, validCode,
} from '../js/map-model.js';
import { HEIGHT, WIDTH, decodeArcs, features, project } from '../js/topo.js';
import { TYPES, parse } from '../js/model.js';

const here = new URL('.', import.meta.url);
const mapDir = new URL('../map/', here);
const json = (url) => JSON.parse(readFileSync(url, 'utf8'));
const data = (name) => json(new URL(name, mapDir));
const sample = json(new URL('fixtures/map-sample.json', here));
const manifest = data('manifest.json');
const groups = data('groups.json');

// Every area of the map data by layer: code -> name.
const layers = {};
const addLayer = (name, topology) => {
  layers[name] ||= new Map();
  for (const f of features(topology)) layers[name].set(f.code, f.name);
};
for (const f of features(data('base.json'))) (layers[f.object] ||= new Map()).set(f.code, f.name);
addLayer('marine', data('marine.json'));
addLayer('tsunami', data('tsunami.json'));
addLayer('flood', data('flood.json'));
const cityDir = new URL('city/', mapDir);
const cityNames = readdirSync(cityDir).sort();
for (const name of cityNames) addLayer('city', json(new URL(name, cityDir)));
const SYSTEM_OF = Object.fromEntries(Object.entries(LAYER).map(([system, layer]) => [layer, system]));

// ---- the bundled data -------------------------------------------------------------------

test('the manifest records every file of the map data and its hash', () => {
  const files = [...readdirSync(mapDir).filter((n) => n.endsWith('.json') && n !== 'manifest.json'),
    ...cityNames.map((n) => `city/${n}`)].sort();
  assert.deepEqual(Object.keys(manifest.files).filter((n) => n !== 'manifest.json').sort(), files);
  for (const [name, { sha256, bytes }] of Object.entries(manifest.files)) {
    if (name === 'manifest.json') continue;
    const body = readFileSync(new URL(name, mapDir));
    assert.equal(body.length, bytes, name);
    assert.equal(createHash('sha256').update(body).digest('hex'), sha256, name);
  }
  assert.equal(cityNames.length, 47);
  assert.deepEqual(cityNames, Array.from({ length: 47 }, (_, i) => `${String(i + 1).padStart(2, '0')}.json`));
});

test('area codes are normalized to the v1 tag format before matching', () => {
  // How many source codes had to be padded (the source data drops leading zeros).
  assert.deepEqual(manifest.padded_codes, {
    prefectures: 0, eew: 0, weather: 22, marine: 0, tsunami: 0, flood: 0, municipalities: 478, wards: 15,
  });
  assert.deepEqual(manifest.settings.code_widths, { city: 7, weather: 6, flood: 12 });
  for (const [layer, codes] of Object.entries(layers)) {
    const system = SYSTEM_OF[layer];
    for (const code of codes.keys()) assert.ok(validCode(system, code), `${layer} ${code}`);
  }
  assert.equal(layers.prefectures.size, 47);
  assert.equal(layers.tsunami.size, 66);
  assert.equal(layers.flood.size, 338);
  assert.equal(layers.city.size, 1745 + 171);
});

test('representative codes name the right areas', () => {
  const cases = [
    ['weather', '011000', '宗谷地方'],
    ['weather', '130010', '東京地方'],
    ['city', '0120200', '北海道函館市'],
    ['city', '1310100', '東京都千代田区'],
    ['city', '0110100', '札幌市中央区'],       // a DCX ward of a designated city
    ['prefectures', '1', '北海道'],
    ['prefectures', '47', '沖縄県'],
    ['eew', '1', '北海道道央'],
    ['marine', '1010', 'サハリン東方海上'],
    ['tsunami', '100', '北海道太平洋沿岸東部'],
    ['flood', '010175000100', '新川(北海道道央)'],
  ];
  for (const [layer, code, name] of cases) assert.equal(layers[layer].get(code), name, `${layer} ${code}`);
  // The unpadded forms of the source never match.
  assert.equal(layers.weather.get('11000'), undefined);
  assert.equal(layers.city.get('120200'), undefined);
});

test('the flood rivers are distributed with their notice (licence unconfirmed, the owner\'s decision)', () => {
  assert.equal(manifest.settings.flood, true);
  assert.ok(manifest.files['flood.json']);
  assert.ok(manifest.sources['vendor/jma/preview/flood.geojson.zlib']);
  assert.equal(LAYER.flood, 'flood');
  const notice = readFileSync(new URL('../../vendor/jma/preview/FLOOD_NOTICE.txt', here), 'utf8');
  for (const words of ['shirasu.yabu.me', 'site/map/flood.json', '加工者: Shirasu', '再配布許諾は未確認', '運用者の判断']) {
    assert.ok(notice.includes(words), words);
  }
  const licenses = readFileSync(new URL('../../licenses/README.md', here), 'utf8');
  assert.ok(licenses.includes('site/map/flood.json'));
});

test('codes do not collide, and municipality files hold their own prefecture', () => {
  for (const name of cityNames) {
    const topology = json(new URL(name, cityDir));
    const codes = topology.objects.city.geometries.map((g) => g.properties.code);
    assert.equal(new Set(codes).size, codes.length, name);
    for (const code of codes) assert.equal(cityFile(code), name.slice(0, 2), `${code} in ${name}`);
  }
  // Across files: one code, one area (municipalities and wards share the city system).
  let total = 0;
  for (const name of cityNames) total += json(new URL(name, cityDir)).objects.city.geometries.length;
  assert.equal(total, layers.city.size);
});

test('prefecture labels JP-01..JP-47 are the map codes 1..47', () => {
  for (let n = 1; n <= 47; n++) {
    const label = `JP-${String(n).padStart(2, '0')}`;
    assert.equal(prefectureOf(label), String(n));
    assert.ok(layers.prefectures.has(String(n)), label);
  }
  for (const bad of ['JP-00', 'JP-48', 'JP-1', 'JP-013', 'US-01', '']) assert.equal(prefectureOf(bad), null, bad);
});

test('wide areas expand to members drawn with the same borders', () => {
  assert.deepEqual(Object.keys(groups).sort(), ['eew', 'marine', 'tsunami', 'weather']);
  for (const [system, wide] of Object.entries(groups)) {
    for (const [code, members] of Object.entries(wide)) {
      assert.ok(validCode(system, code), `${system} ${code}`);
      assert.ok(members.length);
      for (const m of members) assert.ok(layers[LAYER[system]].has(m), `${system} ${code} -> ${m}`);
    }
  }
  assert.deepEqual(groups.weather['012000'], ['012010', '012020']);
  assert.deepEqual(groups.eew['66'], ['36', '37', '38', '39', '40']);
});

test('an area the post names itself keeps its own level over one widened from a wide area', () => {
  const wide = { system: 'weather', code: '012000', level: '1/22' };
  const own = { system: 'weather', code: '012010', level: '2/1' };
  for (const areas of [[wide, own], [own, wide]]) {
    const drawn = drawnAreas(areas, groups);
    const byCode = Object.fromEntries(drawn.map((a) => [a.code, [a.level, a.via]]));
    assert.deepEqual(byCode, { '012010': ['2/1', null], '012020': ['1/22', '012000'] }, JSON.stringify(areas));
    assert.equal(drawn.length, 2);
  }
});

test('topology decoding gives finite paths inside the view', () => {
  const base = data('base.json');
  const arcs = decodeArcs(base);
  for (const arc of arcs) for (const [lon, lat] of arc) assert.ok(lon > 120 && lon < 160 && lat > 15 && lat < 50);
  for (const f of features(base)) {
    assert.match(f.path, /^M[\d.-]+ [\d.-]+/);
    assert.ok(!f.path.includes('NaN'), f.code);
  }
  const [x, y] = project(139.69, 35.69);   // Tokyo
  assert.ok(x > 0 && x < WIDTH && y > 0 && y < HEIGHT);
});

// ---- reading the receiver's tags -------------------------------------------------------------

test('posts without v1 machine tags are listed but not drawn', () => {
  assert.equal(machineTags([['t', 'qzss'], ['t', '地震']]), null);
  assert.equal(machineTags([['shirasu', '2'], ['l', 'eew', 'shirasu.type']]), null);
  const old = sample.find((s) => s.note === 'before machine tags');
  assert.equal(parse(old.event).map, null);
});

test('every sample post signed by the receiver reads back to areas of the map data', () => {
  const families = new Set();
  for (const { note, event } of sample) {
    if (note === 'before machine tags') continue;
    const m = machineTags(event.tags);
    assert.ok(m, note);
    assert.ok(FAMILY[m.type], m.type);
    assert.ok(TYPES.includes(FAMILY[m.type]), `family ${FAMILY[m.type]} is a page type`);
    families.add(m.type);
    for (const a of drawnAreas(m.areas, groups)) {
      if (!LAYER[a.system]) continue;   // nwpt: no shape
      assert.ok(layers[LAYER[a.system]].has(a.code), `${m.type} ${a.key} is in the map data`);
    }
  }
  for (const type of ['eew', 'hypocenter', 'intensity', 'tsunami', 'weather', 'flood', 'typhoon', 'volcano', 'ashfall',
    'marine', 'j-alert', 'l-alert', 'mt-info', 'outside-japan']) {
    assert.ok(families.has(type), type);
  }
});

const firstOf = (type) => machineTags(sample.find((s) => machineTags(s.event.tags)?.type === type).event.tags);

test('areas, levels, points and volcanoes of each kind', () => {
  const intensity = firstOf('intensity');
  assert.deepEqual(intensity.areas.slice(0, 2), [{ system: 'pref', code: '44', level: '4' }, { system: 'pref', code: '45', level: '4' }]);
  assert.equal(levelText('intensity', 'pref', '4'), '震度5強');
  assert.equal(levelText('marine', 'marine', '20'), 'コード 20');
  assert.equal(levelText('eew', 'eew', null), '');
  const weather = firstOf('weather');
  assert.ok(weather.areas.every((a) => a.system === 'weather' && /^\d{6}$/.test(a.code)));
  assert.equal(weather.byPrefecture, false, 'the containing prefecture is not painted');
  const eew = firstOf('eew');
  assert.ok(eew.areas.some((a) => a.code === '66'), 'the wide area as sent');
  assert.ok(drawnAreas(eew.areas, groups).some((a) => a.code === '36' && a.via === '66'));
  const hypocenter = firstOf('hypocenter');
  assert.deepEqual(hypocenter.points.map((p) => [p.kind, p.lat, p.lon]), [['hypocenter', 32.7, 132.1]]);
  const volcano = firstOf('volcano');
  assert.deepEqual(volcano.volcanoes, [{ code: '503', level: '52' }]);
  assert.ok(data('volcano.json')['503']);
  const jalert = firstOf('j-alert');
  assert.equal(jalert.byPrefecture, true);
  assert.equal(jalert.areas.length, 47);
  const mtinfo = firstOf('mt-info');
  assert.equal(mtinfo.points[0].kind, 'ellipse');
  assert.ok(mtinfo.areas.every((a) => a.system === 'city'));
  const typhoon = firstOf('typhoon');
  const [track] = typhoonTracks(typhoon.points);
  assert.equal(track.length, 7);
  assert.ok(track.every((p, i) => !i || Number(p.values[2]) >= Number(track[i - 1].values[2])), 'in time order');
});

test('a post whose area labels were left out keeps what it still names', () => {
  const { event } = sample.find((s) => s.note === 'truncated area labels');
  const m = machineTags(event.tags);
  assert.equal(m.truncated, true);
  // The drawn values ("area") survive the first stages, so the municipalities are still drawn.
  assert.ok(m.areas.length && m.areas.every((a) => a.system === 'city'));
  // When only prefectures are left (the last stage), they are drawn and marked as approximate.
  const last = machineTags([['shirasu', '1'], ['L', 'shirasu.type'], ['l', 'volcano', 'shirasu.type'],
    ['L', 'ISO-3166-2'], ['l', 'JP-43', 'ISO-3166-2'], ['truncated', '1']]);
  assert.deepEqual(last.areas, [{ system: 'pref', code: '43', level: null }]);
  assert.equal(last.byPrefecture && last.truncated, true);
});

test('numbers must be written as v1 writes them and within range, or they are not drawn', () => {
  const base = [['shirasu', '1'], ['L', 'shirasu.type'], ['l', 'mt-info', 'shirasu.type']];
  const points = (...tags) => machineTags([...base, ...tags]).points.map((p) => p.kind);
  assert.deepEqual(points(['point', 'hypocenter', '32.7000', '132.1000', '40', '64']), ['hypocenter']);
  for (const bad of [[' 32.7000', '132.1000'], ['32.7', '132.1000'], ['91.0000', '132.1000'], ['32.7000', '1e2'], ['', '0.0000']]) {
    assert.deepEqual(points(['point', 'hypocenter', ...bad, '40', '64']), [], JSON.stringify(bad));
  }
  assert.deepEqual(points(['point', 'hypocenter', '32.7000', '132.1000', ' 40', '64']), []);
  assert.deepEqual(points(['point', 'ellipse', '41.7638', '140.7153', '4.421', '3.269', '39.3750']), ['ellipse']);
  // A huge ellipse would cover the map and catch every tap: listed, not drawn.
  const huge = `${MAX_ELLIPSE_KM + 1}.000`;
  assert.deepEqual(points(['point', 'ellipse', '41.7638', '140.7153', huge, '3.269', '39.3750']), []);
  assert.deepEqual(points(['point', 'ellipse', '41.7638', '140.7153', '4.421', '3.269', '91.0000']), []);
  assert.deepEqual(points(['point', 'ellipse', '41.7638', '140.7153', '4.42', '3.269', '39.3750']), []);
  assert.deepEqual(points(['point', 'typhoon', '18.5000', '134.0833', '26', '1', '1790208000', '1002', '20']), ['typhoon']);
  assert.deepEqual(points(['point', 'typhoon', '18.5000', '134.0833', '26', '1', '17902.08', '1002', '20']), []);
  assert.deepEqual(points(['point', 'other', '18.5000', '134.0833']), []);
  const m = machineTags([...base, ['issued', ' 1790208000'], ['onset', '1790208000'], ['area', 'eew', ' 3', '1']]);
  assert.equal(m.issued, null);
  assert.equal(m.onset, 1790208000);
  assert.deepEqual(m.areas, []);
});

test('label namespaces and types named like object properties are plain values', () => {
  const m = machineTags([['shirasu', '1'], ['l', 'x', '__proto__'], ['l', 'constructor', 'shirasu.type'],
    ['l', 'toString', 'shirasu.flag']]);
  assert.equal(m.type, 'constructor');
  assert.equal(m.family, '');
  assert.deepEqual(m.flags, ['toString']);
  assert.deepEqual(drawnAreas([{ system: 'eew', code: 'constructor', level: null }], groups).length, 1);
});

test('codes that are not v1 are ignored, not guessed', () => {
  const m = machineTags([['shirasu', '1'], ['L', 'shirasu.area'], ['l', 'city:120200', 'shirasu.area'],
    ['l', 'weather:11000', 'shirasu.area'], ['l', 'eew:057', 'shirasu.area'], ['l', 'eew:57', 'shirasu.area'],
    ['area', 'flood', '2', '10175000100'], ['area', 'unknown', '1', '5'], ['point', 'hypocenter', '95', '0']]);
  assert.deepEqual(m.areas, [{ system: 'eew', code: '57', level: null }]);
  assert.deepEqual(m.points, []);
});

test('the area index lists posts newest first, and names the municipality files to read', () => {
  const records = sample.map(({ age, event }) => ({ ...parse(event), created_at: 1_000_000 - age }));
  const index = areaIndex(records, groups);
  for (const items of index.values()) {
    for (let i = 1; i < items.length; i++) assert.ok(items[i - 1].record.created_at >= items[i].record.created_at);
  }
  const files = cityFiles(index);
  assert.ok(files.length > 0 && files.every((f) => /^\d\d$/.test(f)));
  assert.ok(index.get('pref:1'), 'J-Alert names Hokkaido');
  // The time window: (end - hours, end].
  const shown = inWindow(records, { end: null, hours: 6, now: 1_000_000 });
  assert.ok(shown.every((r) => r.created_at > 1_000_000 - 6 * 3600));
  assert.ok(shown.length < records.length);
});
