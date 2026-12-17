// The period shown on the map and in the list, its two-thumb slider, the time-lapse
// and how the view is written into the URL. Pure: no DOM, no network (tested in tests/period.test.mjs).
//
// A period is one of
//   {kind: 'all'}                      everything loaded
//   {kind: 'last', seconds}            the last `seconds`, ending now (follows the clock)
//   {kind: 'fixed', from, to}          a fixed window in Unix seconds (from exclusive, to inclusive)

/** The slider moves in 10 minutes; the presets are whole hours. */
export const STEP = 600;
/** The slider always spans at least the 72 hours the page loads first. */
export const SPAN = 72 * 3600;
/**
 * The furthest back a period may reach (the slider, the URL and "last N minutes" alike). A period
 * opened from a link that reaches before what is loaded makes the page read older posts (app.js).
 */
export const REACH = 31 * 86400;
export const PRESETS = [1, 6, 24, 72];
export const ALL = { kind: 'all' };

const floorStep = (s) => Math.floor(s / STEP) * STEP;
/** Fixed windows sit on whole steps of the clock (12:30, not 12:31:07), counted from the last one. */
const anchor = (now) => floorStep(now);

/**
 * The slider's left end in seconds before now (negative): 72 hours, or further back to the oldest
 * post loaded, never past REACH.
 */
export function sliderMin(now, oldest) {
  const back = Number.isFinite(oldest) ? Math.ceil((now - oldest) / STEP) * STEP : 0;
  return -Math.min(REACH, Math.max(SPAN, back));
}

/**
 * Where a period starts and ends, for the label and for reading out (Unix seconds).
 * `from: null` means from the oldest post loaded, `to: null` means up to now.
 * These are the period's own times; the thumbs only stand for them as well as the slider can.
 */
export function ends(period, now) {
  if (period.kind === 'last') return { from: now - period.seconds, to: null };
  if (period.kind === 'fixed') return { from: period.from, to: period.to };
  return { from: null, to: null };
}

/** The window of a period as absolute seconds: posts with from < created_at <= to. */
export function resolve(period, now) {
  if (period.kind === 'last') return { from: now - period.seconds, to: Infinity };
  if (period.kind === 'fixed') return { from: period.from, to: period.to };
  return { from: -Infinity, to: Infinity };
}

export const within = (r, { from, to }) => r.created_at > from && r.created_at <= to;

/**
 * The two thumbs (seconds before now, multiples of STEP) for a period. The right end stands for
 * "now" only: a fixed window's end stays at least a step left of it, even when it is that recent.
 */
export function thumbs(period, now, min) {
  if (period.kind === 'all') return { from: min, to: 0 };
  if (period.kind === 'last') return { from: Math.max(min, -Math.round(period.seconds / STEP) * STEP), to: 0 };
  const a = anchor(now);
  const to = Math.min(-STEP, Math.max(min + STEP, -floorStep(a - period.to)));
  const from = Math.min(to - STEP, Math.max(min, -Math.ceil((a - period.from) / STEP) * STEP));
  return { from, to };
}

/**
 * The period after a thumb moved to `value` (seconds before now). A thumb cannot pass the other one
 * (they stay a step apart); the left end means everything loaded, the right end means now.
 */
export function moveThumb(current, which, value, min, now) {
  let { from, to } = current;
  value = Math.min(0, Math.max(min, Math.round(value / STEP) * STEP));
  if (which === 'from') from = Math.min(value, to - STEP);
  else to = Math.max(value, from + STEP);
  return fromThumbs({ from, to }, min, now);
}

export function fromThumbs({ from, to }, min, now) {
  if (to === 0) return from <= min ? ALL : { kind: 'last', seconds: -from };
  return { kind: 'fixed', from: anchor(now) + from, to: anchor(now) + to };
}

/** The period a preset button sets: hours, or 'all'. */
export const preset = (p) => (p === 'all' ? ALL : { kind: 'last', seconds: p * 3600 });

/** Which preset button is pressed for a period ('all', hours, or null). */
export function presetOf(period) {
  if (period.kind === 'all') return 'all';
  if (period.kind === 'last' && PRESETS.includes(period.seconds / 3600)) return period.seconds / 3600;
  return null;
}

// ---- time-lapse ------------------------------------------------------------------

/** How fast a time-lapse plays: seconds of the period per second of play, slowest first. */
export const RATES = [600, 3600, 21600];
/** The default rate is the slowest one that plays the whole period within this many seconds. */
const PLAY_WITHIN_S = 30;

export function defaultRate(plan) {
  return RATES.find((r) => (plan.end - plan.start) / r <= PLAY_WITHIN_S) ?? RATES.at(-1);
}

/**
 * The posts of a time-lapse in the order they appear: oldest first, ties by id (the list's
 * order reversed), and the times the play runs between. An open start begins at the first post,
 * an open end finishes at now.
 */
export function playPlan(records, period, now) {
  const w = resolve(period, now);
  const posts = records.filter((r) => within(r, w))
    .sort((a, b) => a.created_at - b.created_at || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const end = Number.isFinite(w.to) ? w.to : Math.max(now, posts.at(-1)?.created_at ?? now);
  let start = Number.isFinite(w.from) ? w.from : (posts[0]?.created_at ?? end - STEP) - 1;
  if (start >= end) start = end - STEP;
  return { posts, start, end };
}

/** The play head `ms` later at `rate` (Unix seconds, never past the end). */
export function advance(plan, at, ms, rate = RATES[0]) {
  return Math.min(plan.end, at + (ms / 1000) * rate);
}

/** How many of the plan's posts have appeared by the play head `t` (posts at t are shown). */
export function shownBy(plan, t) {
  let lo = 0;
  let hi = plan.posts.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (plan.posts[mid].created_at <= t) lo = mid + 1; else hi = mid;
  }
  return lo;
}

// ---- reading older posts for a period -------------------------------------------------

/**
 * Read older pages until the period's start is loaded (`need()`, Unix seconds, read again each time so
 * a period changed meanwhile counts), the relay has no more, a read failed, or `pages` were read.
 * A read already under way (`busy()`: its promise, or null; such as the user's "さらに読み込む") is
 * waited for and not counted, so it cannot use up the pages without reading anything.
 * Resolves to the number of pages this call read.
 */
export async function cover({ need, loaded, busy, load, pages = 10 }) {
  let read = 0;
  for (;;) {
    const running = busy();
    if (running) { await running; continue; }
    const from = need();
    const { oldest, exhausted, error } = loaded();
    if (!Number.isFinite(from) || exhausted || error || oldest <= from || read >= pages) return read;
    await load();
    read += 1;
  }
}

// ---- the view in the URL -----------------------------------------------------------
// ?type=地震,津波&training=real&q=…&period=24h&area=pref:13
//   period: 1h | 6h | 24h | 72h | all | <minutes>m (the last N minutes) | <from>-<to> (Unix seconds)
// Anything that does not parse, or names something the page does not have, is ignored.

const TYPE_MAX = 32;
/** The search box takes this many characters (index.html maxlength), and so does the URL. */
export const Q_MAX = 200;
const TYPES_MAX = 1024;    // a longer type= is not split at all
const AREA = /^(?:post:[0-9a-f]{64}|[a-z]{2,12}:[0-9A-Za-z._-]{1,40})$/;

/** A period from its URL form, or null. It may reach back REACH at most, and a fixed window must end by now. */
export function parsePeriod(value, { now }) {
  if (typeof value !== 'string') return null;
  if (value === 'all') return ALL;
  let m = /^(1|6|24|72)h$/.exec(value);
  if (m) return preset(Number(m[1]));
  m = /^([1-9]\d{0,5})m$/.exec(value);
  if (m) {
    const seconds = Number(m[1]) * 60;
    return seconds % STEP === 0 && seconds <= REACH ? { kind: 'last', seconds } : null;
  }
  m = /^(\d{9,11})-(\d{9,11})$/.exec(value);
  if (m) {
    const from = Number(m[1]);
    const to = Number(m[2]);
    if (!(from < to) || to > now || to <= now - REACH) return null;
    // The slider's left end is REACH before the last whole step, so up to a step before now - REACH;
    // a link opened within another step keeps it as it is. A start further back (a link opened later)
    // is moved in to the furthest the page reaches.
    // If moving it in leaves nothing (the start would reach the end), the link is ignored.
    const furthest = now - REACH - 2 * STEP;
    const start = from >= furthest ? from : Math.ceil((now - REACH) / STEP) * STEP;
    return start < to ? { kind: 'fixed', from: start, to } : null;
  }
  return null;
}

export function formatPeriod(period) {
  if (period.kind === 'all') return 'all';
  if (period.kind === 'last') {
    const h = period.seconds / 3600;
    return PRESETS.includes(h) ? `${h}h` : `${Math.round(period.seconds / 60)}m`;
  }
  return `${Math.floor(period.from)}-${Math.floor(period.to)}`;
}

/**
 * The view from a query string. `types` is the known vocabulary; unknown values are dropped.
 * Returns {types: string[], training, q, period: object|null, area: string|null}.
 */
export function readView(search, { types, now }) {
  const p = new URLSearchParams(search);
  const known = new Set(types);
  const raw = p.get('type') || '';
  const typeList = raw.length > TYPES_MAX ? [] : raw.split(',').filter((t) => t.length <= TYPE_MAX && known.has(t));
  const training = ['all', 'real', 'only'].includes(p.get('training')) ? p.get('training') : 'all';
  const q = (p.get('q') || '').slice(0, Q_MAX);
  const area = AREA.test(p.get('area') || '') ? p.get('area') : null;
  return { types: [...new Set(typeList)], training, q, period: parsePeriod(p.get('period'), { now }), area };
}

/** The query string for a view (keeps other parameters of `search`, such as ?theme= or ?map=sample). */
export function writeView(search, { types, training, q, period, area }) {
  const p = new URLSearchParams(search);
  const set = (k, v) => (v ? p.set(k, v) : p.delete(k));
  set('type', [...types].join(','));
  set('training', training !== 'all' ? training : '');
  set('q', q.slice(0, Q_MAX));
  set('period', period && period.kind !== 'all' ? formatPeriod(period) : '');
  set('area', area || '');
  return p.toString();
}
