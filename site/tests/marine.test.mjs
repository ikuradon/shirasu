// Folding the regular marine warnings and what changed since the issuance before (js/marine.js),
// on posts read by js/model.js parse(). Run: node --test site/tests/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { diffText, foldRows, marineDiffs, marinePairs } from '../js/marine.js';
import { parse } from '../js/model.js';

let n = 0;
/** A marine post: `areas` is [[code, ...regions], …] as the receiver's `area` tags name them. */
function post(issued, areas, { title = '【海上警報】発表（通常）', training = false, truncated = false, at = issued, type = '海上警報' } = {}) {
  n += 1;
  return parse({
    id: String(n).padStart(64, '0'), kind: 1, created_at: at, content: title,
    tags: [['t', type], ...(training ? [['t', '訓練']] : []), ['shirasu', '1'], ['l', 'marine', 'shirasu.type'],
      ...areas.map(([code, ...regions]) => ['area', 'marine', code, ...regions]),
      ...(issued === null ? [] : [['issued', String(issued)]]), ...(truncated ? [['truncated', '1']] : [])],
  });
}
const diffOf = (records, r) => marineDiffs(records).get(r.id) ?? null;

test('every warning of a sea area is read, not only the first', () => {
  const r = post(100, [['11', '1010', '1030'], ['20', '1010']]);
  assert.deepEqual(r.marine, { pairs: [['11', '1010'], ['11', '1030'], ['20', '1010']], issued: 100, truncated: false });
  assert.deepEqual(r.map.areas.map((a) => a.code), ['1010', '1030']);   // what the map keeps
  assert.equal(marinePairs([['area', 'weather', '1', '012000'], ['area', 'marine', '20', 'x']]), null);
});

test('posts that are not marine carry nothing', () => {
  assert.equal(parse({ id: 'a', kind: 1, created_at: 1, content: 'x', tags: [['t', '地震']] }).marine, null);
});

test('the diff counts sea areas added, gone, and warned in another way', () => {
  const a = post(100, [['20', '1010', '1030', '1050']]);
  const b = post(200, [['20', '1010', '1110', '1120'], ['11', '1030']]);
  assert.deepEqual(diffOf([b, a], b), { added: 2, removed: 1, changed: 1 });
  assert.equal(diffText(diffOf([a, b], b)), '前回から +2 海域 / −1 海域 ・ 種類が変わった 1 海域');
  assert.equal(diffText({ added: 0, removed: 3, changed: 0 }), '前回から +0 海域 / −3 海域');
});

test('a lifted warning (code 0) does not count as a warned sea area', () => {
  const a = post(100, [['20', '1010']]);
  const b = post(200, [['0', '1010', '1030']]);
  assert.deepEqual(diffOf([a, b], b), { added: 0, removed: 1, changed: 0 });
});

test('an issuance is the union of its posts: 【追加】 pairs are not counted as added next time', () => {
  const first = post(100, [['20', '1010']]);
  const more = post(100, [['20', '1030']], { title: '【追加】【海上警報】発表（通常）', at: 110 });
  const next = post(200, [['20', '1010', '1030']]);
  assert.deepEqual(diffOf([next, more, first], next), { added: 0, removed: 0, changed: 0 });
  assert.equal(diffOf([next, more, first], more), null);   // a 【追加】 post shows no diff of its own
});

test('no diff: the oldest issuance, a post without pairs or cut short, and what would be compared with one', () => {
  const oldest = post(100, [['20', '1010']]);
  const bare = post(200, []);
  const after = post(300, [['20', '1010']]);
  const cut = post(400, [['20', '1010']], { truncated: true });
  const next = post(500, [['20', '1030']]);
  const last = post(600, [['20', '1050']]);
  const noIssued = post(null, [['20', '1010']], { at: 700 });
  const all = [noIssued, last, next, cut, after, bare, oldest];
  for (const r of [oldest, bare, after, cut, next, noIssued]) assert.equal(diffOf(all, r), null, r.title + r.created_at);
  assert.deepEqual(diffOf(all, last), { added: 1, removed: 1, changed: 0 });
});

test('training and real warnings are compared and folded apart', () => {
  const r1 = post(100, [['20', '1010']]);
  const t1 = post(150, [['20', '2010']], { training: true });
  const r2 = post(200, [['20', '1010', '1030']]);
  const t2 = post(250, [['20', '2010']], { training: true });
  const all = [t2, r2, t1, r1];
  assert.deepEqual(diffOf(all, r2), { added: 1, removed: 0, changed: 0 });
  assert.deepEqual(diffOf(all, t2), { added: 0, removed: 0, changed: 0 });
  const rows = foldRows(all);
  assert.deepEqual(rows.map((row) => [row.stream, row.records?.map((r) => r.id)]),
    [['training', [t2.id, t1.id]], ['real', [r2.id, r1.id]]]);
});

test('one row per stream at the newest one; 【追加】 and other types stay and do not break the run', () => {
  const a = post(100, [['20', '1010']]);
  const quake = post(150, [], { type: '地震' });
  const quakeRecord = { ...quake, marine: null };
  const b = post(200, [['20', '1010']]);
  const add = post(200, [['20', '1030']], { title: '【追加】【海上警報】発表（通常）', at: 210 });
  const c = post(300, [['20', '1010']]);
  const rows = foldRows([c, add, b, quakeRecord, a]);
  assert.deepEqual(rows.map((row) => row.record?.id ?? row.records.map((r) => r.id)),
    [[c.id, b.id, a.id], add.id, quakeRecord.id]);
});

test('a single regular warning stays a card, so what a filter leaves is folded, not all that was loaded', () => {
  const a = post(100, [['20', '1010']]);
  const b = post(200, [['20', '1030']]);
  assert.deepEqual(foldRows([b]), [{ record: b }]);
  // The diff is over all the posts loaded, whatever the list shows.
  assert.deepEqual(diffOf([b, a], b), { added: 1, removed: 1, changed: 0 });
});

test('no diff against an issuance whose regular post is not loaded, only a 【追加】 one', () => {
  const addendum = post(100, [['2', '1040']], { title: '【追加】【海上警報】発表（通常）' });
  const next = post(200, [['20', '1010', '1030', '1050', '1110', '1120']]);
  const last = post(300, [['20', '1010', '1030', '1050', '1110']]);
  assert.equal(diffOf([last, next, addendum], next), null);
  assert.deepEqual(diffOf([last, next, addendum], last), { added: 0, removed: 1, changed: 0 });
});

test('no diff across a loading gap between the two issuances', () => {
  const a = post(100, [['20', '1010']]);
  const b = post(200, [['20', '1030']]);
  const c = post(300, [['20', '1050']]);
  const diffs = (gap) => marineDiffs([c, b, a], [gap]);
  for (const gap of [{ from: 150, to: 150 }, { from: 100, to: 100 }, { from: 200, to: 200 }, { from: 90, to: 110 }]) {
    assert.equal(diffs(gap).has(b.id), false, `${gap.from}-${gap.to}`);
  }
  assert.equal(diffs({ from: 150, to: 150 }).has(c.id), true);
  // Outside the two, and the open gap of a lost subscription after them.
  assert.equal(diffs({ from: 50, to: 99 }).has(b.id), true);
  assert.equal(diffs({ from: 301, to: Infinity }).has(c.id), true);
  assert.equal(diffs({ from: 250, to: Infinity }).has(c.id), false);
});
