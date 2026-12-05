// Statistics: today and this week by type, the calendar heat map and what was loaded (js/stats.js).
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { calendar, countSince, coveredSince, dayKey, dayStart, weekStart } from '../js/stats.js';
import { TYPES } from '../js/model.js';

const H = 3600;
const D = 86400;
// 2026-12-05 (Saturday) 10:00 JST = 01:00 UTC.
const NOW = Date.UTC(2026, 11, 5, 1, 0, 0) / 1000;
const jst = (y, m, d, h = 0, min = 0) => Date.UTC(y, m - 1, d, h - 9, min) / 1000;

test('days and weeks are Japan days, weeks from Monday', () => {
  assert.equal(dayStart(NOW), jst(2026, 12, 5));
  assert.equal(dayKey(NOW), '2026-12-05');
  // 08:59 JST on the 5th is still the 5th; 23:59 UTC on the 4th is already the 5th in Japan.
  assert.equal(dayKey(jst(2026, 12, 5, 0, 0)), '2026-12-05');
  assert.equal(dayKey(jst(2026, 12, 4, 23, 59)), '2026-12-04');
  assert.equal(dayKey(Date.UTC(2026, 11, 4, 15, 0) / 1000), '2026-12-05');
  assert.equal(weekStart(NOW), jst(2026, 11, 30));            // Monday 30 November
  assert.equal(weekStart(jst(2026, 11, 30, 0, 0)), jst(2026, 11, 30));
  assert.equal(weekStart(jst(2026, 11, 29, 23, 59)), jst(2026, 11, 23));   // a Sunday belongs to the week before
});

const posts = [
  { id: '1', type: '地震', created_at: jst(2026, 12, 5, 9), training: false },
  { id: '2', type: '地震', created_at: jst(2026, 12, 5, 0, 0), training: true },
  { id: '3', type: '津波', created_at: jst(2026, 12, 5, 8), training: false },
  { id: '4', type: '気象情報', created_at: jst(2026, 12, 4, 23, 59), training: false },
  { id: '5', type: '気象情報', created_at: jst(2026, 12, 1, 12), training: false },
  { id: '6', type: '台風', created_at: jst(2026, 11, 29, 12), training: false },   // last week
];

test('counts today and this week by type, most first, ties in the page order', () => {
  const today = countSince(posts, dayStart(NOW), { order: TYPES });
  assert.equal(today.total, 3);
  assert.equal(today.training, 1);
  assert.deepEqual(today.types, [{ type: '地震', count: 2 }, { type: '津波', count: 1 }]);
  const week = countSince(posts, weekStart(NOW), { order: TYPES });
  assert.equal(week.total, 5);
  assert.deepEqual(week.types.map((t) => [t.type, t.count]), [['地震', 2], ['気象情報', 2], ['津波', 1]]);
  // Unknown types (no `t` tag) sort after the known ones.
  const other = countSince([...posts, { type: '', created_at: NOW }, { type: '', created_at: NOW }], dayStart(NOW), { order: TYPES });
  assert.deepEqual(other.types.map((t) => t.type), ['地震', '', '津波']);
});

test('a count says when part of its span was not loaded', () => {
  assert.equal(countSince(posts, weekStart(NOW), { coveredSince: NOW - 72 * H }).covered, false);
  assert.equal(countSince(posts, dayStart(NOW), { coveredSince: NOW - 72 * H }).covered, true);
  assert.equal(countSince(posts, weekStart(NOW), { coveredSince: -Infinity }).covered, true);
});

test('the calendar marks days not loaded apart from days with no posts', () => {
  const covered = NOW - 72 * H;    // 2 December 10:00 JST
  const { weeks, max } = calendar(posts, { now: NOW, since: covered, coveredSince: covered });
  assert.equal(weeks.length, 1);   // Monday 30 November to Sunday 6 December
  const days = Object.fromEntries(weeks[0].map((d) => [d.key, d]));
  assert.deepEqual(Object.keys(days), ['2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05', '2026-12-06']);
  assert.equal(days['2026-11-30'].state, 'missing');
  assert.equal(days['2026-12-01'].state, 'missing');
  assert.equal(days['2026-12-01'].count, 0);   // a post there is not shown as a full day's count
  assert.equal(days['2026-12-02'].state, 'partial');
  assert.equal(days['2026-12-03'].state, 'full');
  assert.equal(days['2026-12-04'].count, 1);
  assert.equal(days['2026-12-05'].state, 'partial');   // today is not over
  assert.equal(days['2026-12-05'].count, 3);
  assert.equal(days['2026-12-06'].state, 'future');
  assert.equal(max, 3);
  assert.equal(days['2026-12-05'].level, 4);
  assert.equal(days['2026-12-04'].level, 2);
  assert.equal(days['2026-12-03'].level, 0);
});

test('the calendar runs from the week of the oldest post loaded; everything loaded has no missing days', () => {
  const { weeks } = calendar(posts, { now: NOW, since: jst(2026, 11, 29, 12), coveredSince: -Infinity });
  assert.equal(weeks.length, 2);
  assert.equal(weeks[0][6].key, '2026-11-29');
  assert.equal(weeks[0][6].count, 1);
  assert.ok(weeks.flat().every((d) => d.state !== 'missing'));
});

test('what has been loaded: 72 hours, cut by the relay limit, paged back, or everything', () => {
  const windowStart = NOW - 72 * H;
  assert.equal(coveredSince({ oldest: Infinity, windowStart, truncated: false, exhausted: false }), windowStart);
  assert.equal(coveredSince({ oldest: NOW - H, windowStart, truncated: false, exhausted: false }), windowStart);
  assert.equal(coveredSince({ oldest: NOW - H, windowStart, truncated: true, exhausted: false }), NOW - H);
  assert.equal(coveredSince({ oldest: NOW - 5 * D, windowStart, truncated: false, exhausted: false }), NOW - 5 * D);
  assert.equal(coveredSince({ oldest: NOW - 5 * D, windowStart, truncated: false, exhausted: true }), -Infinity);
});
