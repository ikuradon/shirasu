// Statistics: today and this week by type, the calendar heat map and what was loaded (js/stats.js).
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { CatchUp, calendar, countSince, coverage, dayKey, dayStart, missedWhileAway, weekStart } from '../js/stats.js';
import { drawKey } from '../js/map-model.js';
import { TYPES, isCleared } from '../js/model.js';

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

const ALL_LOADED = { since: -Infinity, gaps: [] };
const loadedSince = (since, gaps = []) => ({ since, gaps: gaps.map((t) => (typeof t === 'number' ? { from: t, to: t } : t)) });
const posts = [
  { id: '1', type: '地震', created_at: jst(2026, 12, 5, 9), training: false },
  { id: '2', type: '地震', created_at: jst(2026, 12, 5, 0, 0), training: true },
  { id: '3', type: '津波', created_at: jst(2026, 12, 5, 8), training: false },
  { id: '4', type: '気象情報', created_at: jst(2026, 12, 4, 23, 59), training: false },
  { id: '5', type: '気象情報', created_at: jst(2026, 12, 1, 12), training: false },
  { id: '6', type: '台風', created_at: jst(2026, 11, 29, 12), training: false },   // last week
];

test('counts today and this week by type, most first, ties in the page order', () => {
  const today = countSince(posts, dayStart(NOW), { order: TYPES, now: NOW });
  assert.equal(today.total, 3);
  assert.equal(today.training, 1);
  assert.deepEqual(today.types, [{ type: '地震', count: 2 }, { type: '津波', count: 1 }]);
  const week = countSince(posts, weekStart(NOW), { order: TYPES, now: NOW });
  assert.equal(week.total, 5);
  assert.deepEqual(week.types.map((t) => [t.type, t.count]), [['地震', 2], ['気象情報', 2], ['津波', 1]]);
  // Unknown types (no `t` tag) sort after the known ones.
  const other = countSince([...posts, { type: '', created_at: NOW }, { type: '', created_at: NOW }], dayStart(NOW), { order: TYPES, now: NOW });
  assert.deepEqual(other.types.map((t) => t.type), ['地震', '', '津波']);
  // Posts dated after this device's clock count neither today nor in the calendar.
  const ahead = [...posts, { id: 'x', type: '火山', created_at: NOW + 60 }];
  assert.equal(countSince(ahead, dayStart(NOW), { order: TYPES, now: NOW }).total, 3);
  const days = calendar(ahead, { now: NOW, since: NOW - 72 * H, coverage: ALL_LOADED }).weeks.flat();
  assert.equal(days.find((d) => d.key === '2026-12-05').count, 3);
});

test('a count says when part of its span was not loaded', () => {
  assert.equal(countSince(posts, weekStart(NOW), { now: NOW, coverage: loadedSince(NOW - 72 * H) }).covered, false);
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: loadedSince(NOW - 72 * H) }).covered, true);
  assert.equal(countSince(posts, weekStart(NOW), { now: NOW, coverage: ALL_LOADED }).covered, true);
  // Not settled (no EOSE yet), or a second only partly read today: not complete either.
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: { since: null, gaps: [] } }).covered, false);
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: loadedSince(-Infinity, [NOW - H]) }).covered, false);
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: loadedSince(-Infinity, [NOW - 30 * H]) }).covered, true);
});

test('the calendar marks days not loaded apart from days with no posts', () => {
  const covered = NOW - 72 * H;    // 2 December 10:00 JST
  const { weeks, max } = calendar(posts, { now: NOW, since: covered, coverage: loadedSince(covered) });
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
  const { weeks } = calendar(posts, { now: NOW, since: jst(2026, 11, 29, 12), coverage: ALL_LOADED });
  assert.equal(weeks.length, 2);
  assert.equal(weeks[0][6].key, '2026-11-29');
  assert.equal(weeks[0][6].count, 1);
  assert.ok(weeks.flat().every((d) => d.state !== 'missing'));
  assert.equal(weeks[1][3].state, 'full');
  // A day holding a second that was only partly read is partial, even with everything else loaded.
  const gap = calendar(posts, { now: NOW, since: jst(2026, 11, 29, 12), coverage: loadedSince(-Infinity, [jst(2026, 12, 3, 12)]) });
  assert.equal(gap.weeks[1][3].state, 'partial');
  // Before the history has ended (timeout, CLOSED, no EOSE yet) nothing is "missing" or "full": only what arrived.
  const unsettled = calendar(posts, { now: NOW, since: NOW - 72 * H, coverage: { since: null, gaps: [] } }).weeks.flat();
  assert.ok(unsettled.filter((d) => d.state !== 'future').every((d) => d.state === 'partial'));
  assert.equal(unsettled.find((d) => d.key === '2026-12-01').count, 1);
});

test('what has been loaded: settled only after the history ended; 72 hours, cut, paged back, or everything', () => {
  const windowStart = NOW - 72 * H;
  const base = { history: 'done', oldest: Infinity, windowStart, truncated: false, exhausted: false };
  for (const history of ['loading', 'timeout', 'closed']) {
    assert.deepEqual(coverage({ ...base, history, oldest: NOW - H, exhausted: true }), { since: null, gaps: [] }, history);
  }
  assert.equal(coverage(base).since, windowStart);
  assert.equal(coverage({ ...base, oldest: NOW - H }).since, windowStart);
  assert.equal(coverage({ ...base, oldest: NOW - H, truncated: true }).since, NOW - H);
  assert.equal(coverage({ ...base, oldest: NOW - 5 * D }).since, NOW - 5 * D);
  assert.equal(coverage({ ...base, oldest: NOW - 5 * D, exhausted: true }).since, -Infinity);
  assert.deepEqual(coverage({ ...base, exhausted: true, skipped: new Set([NOW - 2, NOW - 9]) }).gaps,
    [{ from: NOW - 9, to: NOW - 9 }, { from: NOW - 2, to: NOW - 2 }]);
  // Spans the live subscription missed are gaps too, in order with the seconds.
  assert.deepEqual(coverage({ ...base, exhausted: true, skipped: [NOW - 2], missed: [{ from: NOW - 50, to: Infinity }] }).gaps,
    [{ from: NOW - 50, to: Infinity }, { from: NOW - 2, to: NOW - 2 }]);
});

test('what the live subscription missed while away, and what that does to the counts', () => {
  const limit = 500;
  // Back soon: asked again from before the loss, a short answer: nothing missed.
  assert.equal(missedWhileAway({ lost: NOW - H, since: NOW - H - 120, count: 3, oldest: NOW - H - 60, limit }), null);
  // Away longer than 72 hours: asked only from 72 hours back, so the time before that is missed.
  assert.deepEqual(missedWhileAway({ lost: NOW - 100 * H, since: NOW - 72 * H, count: 3, oldest: NOW - 70 * H, limit }),
    { from: NOW - 100 * H, to: NOW - 72 * H });
  // A full answer (newest first): the posts before its oldest one may be missing.
  assert.deepEqual(missedWhileAway({ lost: NOW - 10 * H, since: NOW - 10 * H - 120, count: 500, oldest: NOW - 2 * H, limit }),
    { from: NOW - 10 * H, to: NOW - 2 * H });
  // Everything loaded but a span missed while away: not "everything", and the days in it are partial.
  const cov = coverage({ history: 'done', oldest: NOW - 5 * D, windowStart: NOW - 72 * H, truncated: false, exhausted: true,
    missed: [{ from: jst(2026, 12, 3, 12), to: jst(2026, 12, 3, 18) }] });
  assert.equal(cov.since, -Infinity);
  assert.equal(countSince(posts, weekStart(NOW), { now: NOW, coverage: cov }).covered, false);
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: cov }).covered, true);
  const days = Object.fromEntries(calendar(posts, { now: NOW, since: NOW - 72 * H, coverage: cov }).weeks.flat().map((d) => [d.key, d.state]));
  assert.equal(days['2026-12-03'], 'partial');
  assert.equal(days['2026-12-04'], 'full');
  // Still away: everything from the loss on is partial, today too.
  const away = { since: -Infinity, gaps: [{ from: jst(2026, 12, 4, 20), to: Infinity }] };
  assert.equal(countSince(posts, dayStart(NOW), { now: NOW, coverage: away }).covered, false);
});

test('cancellations and all-clears are told apart, with or without the map tags', () => {
  assert.equal(isCleared({ title: '防災気象情報(気象)(発表)', map: { cleared: true } }), true);
  assert.equal(isCleared({ title: '防災気象情報(津波)(取消)', map: null }), true);
  assert.equal(isCleared({ title: '大雨警報 解除', map: null }), true);
  assert.equal(isCleared({ title: '緊急地震速報の取り消し' }), true);
  assert.equal(isCleared({ title: '防災気象情報(震度)(発表)', map: { cleared: false } }), false);
  assert.equal(isCleared({ title: '' }), false);
});

test('a catch-up decides it was full by what was received, and where it is certain by verified posts only', async () => {
  const limit = 500;
  const lost = NOW - 10 * H;
  const c = new CatchUp({ lost, since: lost - 120 });
  // 499 real posts from 2 hours back to now, and one forged event dated before the loss that fails its check.
  for (let i = 0; i < 499; i++) c.received(Promise.resolve(NOW - 2 * H + i * 10));
  c.received(Promise.resolve(null));                     // created_at would have been lost - 60
  await c.settled();
  assert.equal(c.count, 500);
  // The forged event does not move the boundary: the 8 hours before the real oldest post stay a gap.
  assert.deepEqual(c.gap({ limit, at: NOW }), { from: lost, to: NOW - 2 * H });
  // A full answer with nothing verified: nothing before the EOSE is certain.
  const none = new CatchUp({ lost, since: lost - 120 });
  for (let i = 0; i < 500; i++) none.received(Promise.resolve(null));
  await none.settled();
  assert.deepEqual(none.gap({ limit, at: NOW }), { from: lost, to: NOW });
  // A short answer covers everything from where it asked.
  const short = new CatchUp({ lost, since: lost - 120 });
  short.received(Promise.resolve(lost - 60));
  await short.settled();
  assert.equal(short.gap({ limit, at: NOW }), null);
});

test('the map\'s key tells apart sets of posts that share their count, ends and times', () => {
  const a = [{ id: 'a', created_at: 10 }, { id: 'b', created_at: 20 }, { id: 'z', created_at: 30 }];
  const b = [{ id: 'a', created_at: 10 }, { id: 'c', created_at: 20 }, { id: 'z', created_at: 30 }];
  assert.notEqual(drawKey(a), drawKey(b));
  assert.equal(drawKey(a), drawKey(a.map((r) => ({ ...r }))));
});

test('a catch-up ends at its EOSE: live posts arriving while it is still being checked are not part of it', async () => {
  const limit = 500;
  const lost = NOW - 10 * H;
  const c = new CatchUp({ lost, since: lost - 120 });
  // 499 events before the EOSE, their checks still running.
  let release;
  const slow = new Promise((r) => { release = r; });
  for (let i = 0; i < 499; i++) c.received(slow.then(() => NOW - 2 * H + i * 10));
  c.close();                                            // EOSE
  // Live posts after it: one more would make the answer look full, and an old one checked first
  // would place the boundary before the real gap.
  c.received(Promise.resolve(lost - 60));
  c.received(Promise.resolve(NOW));
  const settled = c.settled();
  release();
  await settled;
  assert.equal(c.count, 499);
  assert.equal(c.oldest, NOW - 2 * H);
  // Not full: the answer covered everything from where it asked.
  assert.equal(c.gap({ limit, at: NOW }), null);
  // Had it been full, the boundary would still come from the answer's own posts.
  const full = new CatchUp({ lost, since: lost - 120 });
  for (let i = 0; i < 500; i++) full.received(Promise.resolve(NOW - 2 * H + i));
  full.close();
  full.received(Promise.resolve(lost - 60));
  await full.settled();
  assert.deepEqual(full.gap({ limit, at: NOW }), { from: lost, to: NOW - 2 * H });
});
