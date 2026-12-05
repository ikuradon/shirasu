// Counts for the statistics panel: today and this week by report type, and a calendar heat map.
// Days are Japan days (JST, UTC+9, no daylight saving); weeks start on Monday.
// Pure: no DOM, no network (tested in tests/stats.test.mjs).

const JST = 9 * 3600;
const DAY = 86400;

/** The start of the JST day holding `t` (Unix seconds). */
export const dayStart = (t) => Math.floor((t + JST) / DAY) * DAY - JST;

/** The start of the JST week (Monday 00:00) holding `t`. */
export function weekStart(t) {
  const d = dayStart(t);
  const weekday = (new Date((d + JST) * 1000).getUTCDay() + 6) % 7;   // Monday 0 … Sunday 6
  return d - weekday * DAY;
}

/** 'YYYY-MM-DD' of the JST day holding `t`. */
export function dayKey(t) {
  return new Date((t + JST) * 1000).toISOString().slice(0, 10);
}

/** Whether the loaded posts are complete from `from` to `to`: the range is settled and no gap overlaps it. */
export function complete(coverage, from, to) {
  return coverage.since !== null && coverage.since <= from && !coverage.gaps.some((g) => g.from <= to && g.to >= from);
}

/**
 * What a live subscription missed while it was away. The connection was lost at `lost` (or the relay
 * CLOSED it); on coming back it asked again from `since` (never more than 72 hours back) and got `count`
 * posts, the oldest at `oldest`, before EOSE. The relay answers newest first and at most `limit` posts,
 * so a full answer may have left out the posts from `since` up to its oldest one.
 * Returns the gap {from, to} (Unix seconds, inclusive) or null when nothing can be missing.
 */
export function missedWhileAway({ lost, since, count, oldest, limit, at = Infinity }) {
  // Everything up to `lost` was received; after coming back, everything from `certain` on.
  // `oldest` is from verified posts only; with none, nothing before the EOSE (`at`) is certain.
  const certain = count >= limit ? Math.max(since, Math.min(oldest, at)) : since;
  return certain > lost ? { from: lost, to: certain } : null;
}

/**
 * The answer to a live subscription asked again after a break. How many events the relay sent decides
 * whether the answer was full (`received`, before checking them); where it is certain to start is
 * decided by the posts that passed the checks (`verified`), so one forged old event cannot hide a gap.
 */
export class CatchUp {
  constructor({ lost, since }) {
    this.lost = lost;
    this.since = since;
    this.count = 0;
    this.oldest = Infinity;
    this.checks = [];
    this.closed = false;
  }

  /**
   * The answer ended (EOSE): what it holds is fixed. Events after this are live posts, not part of
   * the answer: they neither count towards a full answer nor move where it is certain to start,
   * even while the answer's own events are still being checked.
   */
  close() { this.closed = true; }

  /**
   * One event of the answer, and the check of it (a promise of its created_at when it passed, or
   * null): counted now, placed when checked.
   */
  received(check) {
    if (this.closed) return;
    this.count += 1;
    if (check) this.checks.push(Promise.resolve(check).then((t) => this.verified(t), () => {}));
  }

  /** Every event received so far has been checked. */
  settled() { return Promise.all(this.checks); }

  verified(createdAt) { if (Number.isSafeInteger(createdAt)) this.oldest = Math.min(this.oldest, createdAt); }

  /** The gap left once the answer ended with EOSE at `at` (Unix seconds), or null. */
  gap({ limit, at }) {
    return missedWhileAway({ lost: this.lost, since: this.since, count: this.count, oldest: this.oldest, limit, at });
  }
}

/**
 * Posts from `from` up to `now` (both inclusive; posts dated after this device's clock are left out,
 * as in the calendar) by type, most first (ties in `order`), with the total and how many were drills.
 * `covered`: false when part of the span was not loaded (see coverage()).
 */
export function countSince(records, from, { order = [], now, coverage = { since: -Infinity, gaps: [] } }) {
  const byType = new Map();
  let total = 0;
  let training = 0;
  for (const r of records) {
    if (r.created_at < from || r.created_at > now) continue;
    total += 1;
    if (r.training) training += 1;
    byType.set(r.type, (byType.get(r.type) || 0) + 1);
  }
  const rank = (t) => (order.includes(t) ? order.indexOf(t) : order.length);
  const types = [...byType].map(([type, count]) => ({ type, count }))
    .sort((a, b) => b.count - a.count || rank(a.type) - rank(b.type) || (a.type < b.type ? -1 : 1));
  return { from, total, training, types, covered: complete(coverage, from, now) };
}

/**
 * A calendar of the weeks from the one holding `since` to the one holding `now`: rows of 7 days
 * (Monday first). Each day: {key, start, count, state} where state is
 *   'future'   after today
 *   'missing'  wholly before the loaded range (not loaded: not the same as no posts)
 *   'partial'  partly loaded (the day the range starts in, or one with a gap), today (not over yet),
 *              or any day while the range is not settled (the posts received so far)
 *   'full'     the whole day is loaded
 * and `level` 0–4 for the heat map (0: none), scaled to the busiest day shown.
 */
export function calendar(records, { now, since, coverage = { since: -Infinity, gaps: [] } }) {
  const first = weekStart(Math.min(since, now));
  const last = weekStart(now) + 7 * DAY;
  const counts = new Map();
  for (const r of records) {
    if (r.created_at < first || r.created_at >= last || r.created_at > now) continue;
    const d = dayStart(r.created_at);
    counts.set(d, (counts.get(d) || 0) + 1);
  }
  const today = dayStart(now);
  const weeks = [];
  for (let w = first; w < last; w += 7 * DAY) {
    const days = [];
    for (let d = w; d < w + 7 * DAY; d += DAY) {
      const state = d > today ? 'future'
        : coverage.since !== null && d + DAY <= coverage.since ? 'missing'
          : d === today || !complete(coverage, d, d + DAY - 1) ? 'partial' : 'full';
      days.push({ key: dayKey(d), start: d, count: state === 'future' || state === 'missing' ? 0 : counts.get(d) || 0, state });
    }
    weeks.push(days);
  }
  const max = Math.max(0, ...weeks.flat().map((d) => d.count));
  for (const d of weeks.flat()) d.level = d.count && max ? Math.min(4, Math.ceil((d.count / max) * 4)) : 0;
  return { weeks, max };
}

/**
 * What the loaded posts cover: {since, gaps}. `since` is from when everything is loaded, or null
 * while that is not settled (the history has not ended with EOSE: still loading, timed out or
 * CLOSED; only the posts received so far are known). The first answer covers `windowStart`
 * (72 hours back) unless it was cut by the relay's limit (then from the oldest post); paging back
 * covers to the oldest post; when the relay has nothing older, everything is. `gaps` ({from, to},
 * inclusive) are the seconds with more posts than one page holds (js/feed.js nextPage) and the spans
 * the live subscription `missed` while it was away (missedWhileAway, or {from, to: Infinity} while it
 * still is): part of them may be missing.
 */
export function coverage({ history, oldest, windowStart, truncated, exhausted, skipped = [], missed = [] }) {
  const gaps = [...[...skipped].map((t) => ({ from: t, to: t })), ...missed].sort((a, b) => a.from - b.from);
  if (history !== 'done') return { since: null, gaps };
  if (exhausted) return { since: -Infinity, gaps };
  if (!Number.isFinite(oldest)) return { since: windowStart, gaps };
  return { since: truncated ? oldest : Math.min(oldest, windowStart), gaps };
}
