// The period (two-thumb range), the time-lapse order and the view in the URL (js/period.js).
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  ALL, RATES, REACH, SPAN, STEP, advance, cover, defaultRate, ends, formatPeriod, moveThumb, parsePeriod, playPlan, preset, presetOf,
  readView, resolve, shownBy, sliderMin, thumbs, within, writeView,
} from '../js/period.js';
import { TYPES } from '../js/model.js';

const NOW = 1_796_400_000;   // a multiple of STEP
const H = 3600;
const rec = (id, ago) => ({ id, created_at: NOW - ago });

// ---- range ----------------------------------------------------------------------

test('the slider spans 72 hours, or back to the oldest post loaded (rounded out to a step)', () => {
  assert.equal(sliderMin(NOW, Infinity), -SPAN);
  assert.equal(sliderMin(NOW, NOW - 10 * H), -SPAN);
  assert.equal(sliderMin(NOW, NOW - 80 * H - 1), -(80 * H + STEP));
  assert.equal(sliderMin(NOW, NOW - 90 * 86400), -REACH);
});

test('the label and the read-out use the period\'s own ends, open ends for "all" and "now"', () => {
  assert.deepEqual(ends(ALL, NOW), { from: null, to: null });
  assert.deepEqual(ends(preset(6), NOW), { from: NOW - 6 * H, to: null });
  assert.deepEqual(ends({ kind: 'fixed', from: NOW - 5 * H, to: NOW - H }, NOW), { from: NOW - 5 * H, to: NOW - H });
});

test('a period resolves to a window: from exclusive, to inclusive; ending now follows the clock', () => {
  assert.deepEqual(resolve(ALL, NOW), { from: -Infinity, to: Infinity });
  assert.deepEqual(resolve(preset(6), NOW), { from: NOW - 6 * H, to: Infinity });
  const w = resolve({ kind: 'fixed', from: NOW - 5 * H, to: NOW - 2 * H }, NOW);
  assert.equal(within(rec('a', 5 * H), w), false);
  assert.equal(within(rec('b', 5 * H - 1), w), true);
  assert.equal(within(rec('c', 2 * H), w), true);
  assert.equal(within(rec('d', 2 * H - 1), w), false);
  // A post a little ahead of this device's clock still shows in a period that ends now.
  assert.equal(within({ created_at: NOW + 30 }, resolve(preset(1), NOW)), true);
});

test('the thumbs of each kind of period', () => {
  const min = -SPAN;
  assert.deepEqual(thumbs(ALL, NOW, min), { from: min, to: 0 });
  assert.deepEqual(thumbs(preset(24), NOW, min), { from: -24 * H, to: 0 });
  assert.deepEqual(thumbs({ kind: 'last', seconds: 100 * H }, NOW, min), { from: min, to: 0 });
  assert.deepEqual(thumbs({ kind: 'fixed', from: NOW - 10 * H, to: NOW - 4 * H }, NOW, min), { from: -10 * H, to: -4 * H });
  // A fixed window partly before the slider is cut at its left end; the thumbs never meet.
  assert.deepEqual(thumbs({ kind: 'fixed', from: NOW - 99 * H, to: NOW - 98 * H }, NOW, min), { from: min, to: min + STEP });
  // A fixed end at (or after) the last step is not shown at the right end, which means "now".
  assert.deepEqual(thumbs({ kind: 'fixed', from: NOW - 2 * H, to: NOW }, NOW + 125, min), { from: -2 * H, to: -STEP });
});

test('moving a thumb: it cannot pass the other, the ends mean everything and now', () => {
  const min = -SPAN;
  const cur = { from: -24 * H, to: 0 };
  assert.deepEqual(moveThumb(cur, 'from', -6 * H, min, NOW), { kind: 'last', seconds: 6 * H });
  assert.deepEqual(moveThumb(cur, 'from', 5 * H, min, NOW), { kind: 'last', seconds: STEP });
  assert.deepEqual(moveThumb(cur, 'from', -500 * H, min, NOW), ALL);
  assert.deepEqual(moveThumb(cur, 'to', -2 * H, min, NOW), { kind: 'fixed', from: NOW - 24 * H, to: NOW - 2 * H });
  // Fixed windows sit on whole steps of the clock even when now does not.
  assert.deepEqual(moveThumb(cur, 'to', -2 * H, min, NOW + 125), { kind: 'fixed', from: NOW - 24 * H, to: NOW - 2 * H });
  assert.deepEqual(thumbs({ kind: 'fixed', from: NOW - 24 * H, to: NOW - 2 * H }, NOW + 125, min), { from: -24 * H, to: -2 * H });
  assert.deepEqual(moveThumb(cur, 'to', -30 * H, min, NOW), { kind: 'fixed', from: NOW - 24 * H, to: NOW - 24 * H + STEP });
  // Values snap to the 10-minute step.
  assert.deepEqual(moveThumb(cur, 'from', -(3 * H + 250), min, NOW), { kind: 'last', seconds: 3 * H });
});

test('presets and the button they press', () => {
  for (const h of [1, 6, 24, 72]) assert.equal(presetOf(preset(h)), h);
  assert.equal(presetOf(preset('all')), 'all');
  assert.equal(presetOf({ kind: 'last', seconds: 2 * H }), null);
  assert.equal(presetOf({ kind: 'fixed', from: NOW - H, to: NOW }), null);
});

// ---- time-lapse -------------------------------------------------------------------

test('a time-lapse plays the period oldest first (ties by id) and stops at its end', () => {
  const records = [rec('b', 2 * H), rec('a', 2 * H), rec('c', 30 * 60), rec('old', 30 * H)];
  const plan = playPlan(records, preset(6), NOW);
  assert.deepEqual(plan.posts.map((r) => r.id), ['a', 'b', 'c']);
  assert.equal(plan.start, NOW - 6 * H);
  assert.equal(plan.end, NOW);
  // Nothing at the start, posts appear as the head passes them, all at the end.
  assert.equal(shownBy(plan, plan.start), 0);
  assert.equal(shownBy(plan, NOW - 2 * H - 1), 0);
  assert.equal(shownBy(plan, NOW - 2 * H), 2);
  assert.equal(shownBy(plan, NOW), 3);
  // A second of play is `rate` seconds of the period; the head never passes the end.
  assert.equal(advance(plan, plan.start, 3000, 3600), NOW - 3 * H);
  assert.equal(advance(plan, plan.start, 1000, 600), plan.start + 600);
  assert.equal(advance(plan, plan.start, 60000, 21600), NOW);
  // Played in small ticks, every post appears once and in order.
  const seen = [];
  let at = plan.start;
  let count = 0;
  while (at < plan.end) {
    at = advance(plan, at, 100, 3600);
    const n = shownBy(plan, at);
    seen.push(...plan.posts.slice(count, n).map((r) => r.id));
    count = n;
  }
  assert.deepEqual(seen, ['a', 'b', 'c']);
});

test('the default rate is the slowest that plays the whole period within 30 seconds', () => {
  assert.deepEqual(RATES, [600, 3600, 21600]);
  const rate = (period, records = [rec('x', H)]) => defaultRate(playPlan(records, period, NOW));
  assert.equal(rate(preset(1)), 600);
  assert.equal(rate(preset(6)), 3600);       // 36 s at 10 minutes a second
  assert.equal(rate(preset(24)), 3600);
  assert.equal(rate(preset(72)), 21600);     // 72 s at an hour a second
  assert.equal(rate({ kind: 'last', seconds: 31 * 24 * H }), 21600);   // about two minutes: the fastest there is
  assert.equal(rate(ALL, [rec('x', 2 * H)]), 600);
  assert.equal(rate(ALL, [rec('x', 100 * H)]), 21600);
  assert.equal(rate({ kind: 'last', seconds: 5 * H }), 600);   // exactly 30 s
});

test('a time-lapse of everything starts just before the first post; a fixed window keeps its ends', () => {
  const records = [rec('x', 50 * H), rec('y', H)];
  const all = playPlan(records, ALL, NOW);
  assert.equal(all.start, NOW - 50 * H - 1);
  assert.equal(all.end, NOW);
  assert.equal(shownBy(all, all.start), 0);
  const fixed = playPlan(records, { kind: 'fixed', from: NOW - 60 * H, to: NOW - 40 * H }, NOW);
  assert.deepEqual(fixed.posts.map((r) => r.id), ['x']);
  assert.deepEqual([fixed.start, fixed.end], [NOW - 60 * H, NOW - 40 * H]);
  const empty = playPlan([], ALL, NOW);
  assert.ok(empty.start < empty.end);
  assert.equal(empty.posts.length, 0);
});

// ---- URL --------------------------------------------------------------------------

test('periods round-trip through the URL', () => {
  for (const p of [preset(1), preset(6), preset(24), preset(72), ALL, { kind: 'last', seconds: 150 * 60 },
    { kind: 'fixed', from: NOW - 5 * H, to: NOW - H }]) {
    assert.deepEqual(parsePeriod(formatPeriod(p), { now: NOW }), p, formatPeriod(p));
  }
  assert.equal(formatPeriod(preset(24)), '24h');
  assert.equal(formatPeriod({ kind: 'last', seconds: 150 * 60 }), '150m');
});

test('periods that do not parse, or that the page cannot show, are ignored', () => {
  for (const bad of [null, '', '2h', '0m', '15m', '-6h', '24H', ' 24h', '6h ', 'all ', '1e3m', '10m10m',
    `${NOW}-${NOW - H}`, `${NOW - H}-${NOW - H}`, `${NOW}-${NOW + 2 * H}`, `${NOW - H}-${NOW + 60}`,
    `${NOW - REACH - H}-${NOW - REACH}`, `${REACH / 60 + 10}m`, '999990m',
    '12-34', `${NOW - H}-`, 'javascript:alert(1)']) {
    assert.equal(parsePeriod(bad, { now: NOW }), null, String(bad));
  }
  // Anything the slider can make is kept: up to REACH back, older than the first 72 hours too
  // (the page then reads older posts), and ending exactly now.
  assert.deepEqual(parsePeriod(`${NOW - 100 * H}-${NOW - 80 * H}`, { now: NOW }), { kind: 'fixed', from: NOW - 100 * H, to: NOW - 80 * H });
  assert.deepEqual(parsePeriod(`${NOW - REACH}-${NOW}`, { now: NOW }), { kind: 'fixed', from: NOW - REACH, to: NOW });
  assert.deepEqual(parsePeriod(`${REACH / 60}m`, { now: NOW }), { kind: 'last', seconds: REACH });
  // Whatever the slider makes, at its furthest, comes back from the URL.
  const min = sliderMin(NOW, NOW - 90 * 86400);
  for (const p of [moveThumb({ from: -H, to: 0 }, 'from', min + STEP, min, NOW),
    moveThumb({ from: min, to: -H }, 'to', min + STEP, min, NOW)]) {
    assert.deepEqual(parsePeriod(formatPeriod(p), { now: NOW }), p, formatPeriod(p));
  }
});

test('the view is read from the query, dropping what is not known', () => {
  const v = readView('?type=地震,津波,bogus,地震&training=real&q=東京&period=6h&area=pref:13&theme=dark', { types: TYPES, now: NOW });
  assert.deepEqual(v, { types: ['地震', '津波'], training: 'real', q: '東京', period: preset(6), area: 'pref:13' });
  const bad = readView('?type=%3Cscript%3E&training=maybe&period=forever&area=pref:13%22%3E', { types: TYPES, now: NOW });
  assert.deepEqual(bad, { types: [], training: 'all', q: '', period: null, area: null });
  assert.equal(readView(`?area=post:${'a'.repeat(64)}`, { types: TYPES, now: NOW }).area, `post:${'a'.repeat(64)}`);
  assert.equal(readView(`?area=post:${'A'.repeat(64)}`, { types: TYPES, now: NOW }).area, null);
  assert.equal(readView('?area=city:1310100', { types: TYPES, now: NOW }).area, 'city:1310100');
  assert.equal(readView(`?q=${'x'.repeat(500)}`, { types: TYPES, now: NOW }).q.length, 200);
  // A very long type= is not split at all.
  assert.deepEqual(readView(`?type=${'地震,'.repeat(400)}`, { types: TYPES, now: NOW }).types, []);
});

test('the view is written into the query, keeping other parameters and leaving defaults out', () => {
  const view = { types: new Set(['地震']), training: 'only', q: 'a b', period: preset(24), area: 'weather:130010' };
  const s = writeView('?theme=dark&period=1h&area=old', view);
  const p = new URLSearchParams(s);
  assert.equal(p.get('theme'), 'dark');
  assert.equal(p.get('type'), '地震');
  assert.equal(p.get('training'), 'only');
  assert.equal(p.get('q'), 'a b');
  assert.equal(p.get('period'), '24h');
  assert.equal(p.get('area'), 'weather:130010');
  assert.deepEqual(readView('?' + s, { types: TYPES, now: NOW }), { ...view, types: ['地震'] });
  const defaults = writeView('?type=地震&period=6h&area=pref:13', { types: new Set(), training: 'all', q: '', period: ALL, area: null });
  assert.equal(defaults, '');
});

test('the slider\'s furthest window comes back from the URL until the next step, then moves in', () => {
  const min = sliderMin(NOW, NOW - 90 * 86400);
  for (const made of [NOW, NOW + 1, NOW + STEP - 1]) {
    const p = moveThumb({ from: -2 * H, to: -H }, 'from', min, min, made);
    assert.equal(p.from, Math.floor(made / STEP) * STEP - REACH);
    // Opened at once, or up to a step later, the link is the same window.
    for (const opened of [made, made + 1, made + STEP - 1]) {
      assert.deepEqual(parsePeriod(formatPeriod(p), { now: opened }), p, `made ${made - NOW} opened ${opened - NOW}`);
    }
    // Opened much later, its start is moved in to the furthest the page reaches, the end kept.
    const later = parsePeriod(formatPeriod(p), { now: made + 5 * H });
    assert.equal(later.to, p.to);
    assert.equal(later.from, Math.ceil((made + 5 * H - REACH) / STEP) * STEP);
  }
  // Wholly before the reach: ignored.
  assert.equal(parsePeriod(`${NOW - REACH - 2 * H}-${NOW - REACH}`, { now: NOW }), null);
  // Moving the start in would leave nothing: the cut-off rounds up to the step the window ends on.
  const opened = NOW + 60;                                   // now - REACH is a minute past a step
  const end = Math.ceil((opened - REACH) / STEP) * STEP;     // ...and the window ends on the next step
  assert.equal(parsePeriod(`${end - 2 * H}-${end}`, { now: opened }), null);
  // A window still ending a step after that keeps one step.
  assert.deepEqual(parsePeriod(`${end - 2 * H}-${end + STEP}`, { now: opened }), { kind: 'fixed', from: end, to: end + STEP });
  // Whatever parses is never empty.
  for (let t = NOW; t < NOW + 2 * STEP; t += 37) {
    for (const back of [REACH - 3 * STEP, REACH - STEP, REACH, REACH + STEP]) {
      const p = parsePeriod(`${t - back - 2 * H}-${t - back + STEP}`, { now: t });
      if (p) assert.ok(p.from < p.to, `${t} ${back}`);
    }
  }
});

test('reading older posts for a period waits for a read already under way and looks at the period again', async () => {
  const loaded = { oldest: NOW - 72 * H, exhausted: false, error: '' };
  let running = null;
  let reads = 0;
  const load = () => new Promise((resolve) => setTimeout(() => { reads += 1; loaded.oldest -= 24 * H; resolve(); }, 5));
  // The user's own read is under way: it is waited for and does not use up the pages.
  running = load().then(() => { running = null; });
  let need = NOW - 150 * H;
  const done = cover({ need: () => need, loaded: () => loaded, busy: () => running, load, pages: 2 });
  // The period changes while reading: the new start is what is read to.
  setTimeout(() => { need = NOW - 170 * H; }, 1);
  assert.equal(await done, 2);
  assert.equal(reads, 3);
  assert.equal(loaded.oldest, NOW - 144 * H);   // the page bound stopped it before 170 hours
  // Nothing to do once covered, when the relay has no more, or after a failed read.
  assert.equal(await cover({ need: () => NOW - H, loaded: () => loaded, busy: () => null, load }), 0);
  assert.equal(await cover({ need: () => NOW - 900 * H, loaded: () => ({ ...loaded, exhausted: true }), busy: () => null, load }), 0);
  assert.equal(await cover({ need: () => NOW - 900 * H, loaded: () => ({ ...loaded, error: 'x' }), busy: () => null, load }), 0);
  assert.equal(await cover({ need: () => -Infinity, loaded: () => loaded, busy: () => null, load }), 0);
});
