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

/**
 * Posts since `from` (inclusive) by type, most first (ties in `order`), with the total and
 * how many were drills. `covered`: false when part of the span was not loaded.
 */
export function countSince(records, from, { order = [], coveredSince = -Infinity } = {}) {
  const byType = new Map();
  let total = 0;
  let training = 0;
  for (const r of records) {
    if (r.created_at < from) continue;
    total += 1;
    if (r.training) training += 1;
    byType.set(r.type, (byType.get(r.type) || 0) + 1);
  }
  const rank = (t) => (order.includes(t) ? order.indexOf(t) : order.length);
  const types = [...byType].map(([type, count]) => ({ type, count }))
    .sort((a, b) => b.count - a.count || rank(a.type) - rank(b.type) || (a.type < b.type ? -1 : 1));
  return { from, total, training, types, covered: coveredSince <= from };
}

/**
 * A calendar of the weeks from the one holding `since` to the one holding `now`: rows of 7 days
 * (Monday first). Each day: {key, start, count, state} where state is
 *   'future'   after today
 *   'missing'  wholly before `coveredSince` (not loaded: not the same as no posts)
 *   'partial'  partly loaded (the day `coveredSince` falls in), or today (not over yet)
 *   'full'     the whole day is loaded
 * and `level` 0–4 for the heat map (0: none), scaled to the busiest day shown.
 */
export function calendar(records, { now, since, coveredSince = -Infinity }) {
  const first = weekStart(Math.min(since, now));
  const last = weekStart(now) + 7 * DAY;
  const counts = new Map();
  for (const r of records) {
    if (r.created_at < first || r.created_at >= last) continue;
    const d = dayStart(r.created_at);
    counts.set(d, (counts.get(d) || 0) + 1);
  }
  const today = dayStart(now);
  const weeks = [];
  for (let w = first; w < last; w += 7 * DAY) {
    const days = [];
    for (let d = w; d < w + 7 * DAY; d += DAY) {
      const state = d > today ? 'future'
        : d + DAY <= coveredSince ? 'missing'
          : d < coveredSince || d === today ? 'partial' : 'full';
      days.push({ key: dayKey(d), start: d, count: state === 'future' || state === 'missing' ? 0 : counts.get(d) || 0, state });
    }
    weeks.push(days);
  }
  const max = Math.max(0, ...weeks.flat().map((d) => d.count));
  for (const d of weeks.flat()) d.level = d.count && max ? Math.min(4, Math.ceil((d.count / max) * 4)) : 0;
  return { weeks, max };
}

/**
 * Since when the loaded posts are complete: everything after this is loaded.
 * The first answer covers `windowStart` (72 hours back) unless it was cut by the relay's
 * limit (then from the oldest post); paging back covers to the oldest post; when the
 * relay has nothing older, everything is.
 */
export function coveredSince({ oldest, windowStart, truncated, exhausted }) {
  if (exhausted) return -Infinity;
  if (!Number.isFinite(oldest)) return windowStart;
  return truncated ? oldest : Math.min(oldest, windowStart);
}
