// Folding the regular marine warnings, and what changed since the issuance before
// (docs/design/site-improvements-2026-12.md 4章). Pure: no DOM, no network.
import { validCode } from './map-model.js';

/** The warning code of a lifted warning (海上警報解除): its area is not warned. */
const CLEAR = '0';

/**
 * The (warning code, sea area) pairs of a post's raw `area` tags, or null without any. Read here and
 * not from map-model.js machineTags, which keeps one warning per sea area.
 */
export function marinePairs(tags) {
  const out = [];
  for (const t of tags) {
    if (t[0] !== 'area' || t[1] !== 'marine' || !/^\d{1,4}$/.test(t[2] ?? '')) continue;
    for (const region of t.slice(3)) if (validCode('marine', region)) out.push([t[2], region]);
  }
  return out.length ? out : null;
}

/** Whether a post is one of the regular warnings: a marine post that is not a 【追加】 one. */
export const isRegular = (r) => Boolean(r.marine) && !r.title.startsWith('【追加】');

/** Training and real warnings are two sequences. */
export const streamOf = (r) => (r.training ? 'training' : 'real');

/**
 * Sea area -> the codes warned there, for one issuance: the union over its posts (regular, 【追加】
 * and any other). `complete` is false when a post of it does not say all of its pairs, or when its
 * regular post is not among them (only a 【追加】 one: the loaded range was cut between the two).
 */
function union(posts) {
  const areas = new Map();
  let complete = posts.some(isRegular);
  for (const r of posts) {
    const { pairs, truncated } = r.marine;
    if (!pairs || truncated) complete = false;
    for (const [code, region] of pairs || []) {
      if (code === CLEAR) continue;
      if (!areas.has(region)) areas.set(region, new Set());
      areas.get(region).add(code);
    }
  }
  return { areas, complete };
}

/** Sea areas newly warned, no longer warned, and warned in both with another kind of warning. */
function compare(before, after) {
  let added = 0;
  let removed = 0;
  let changed = 0;
  for (const [region, codes] of after) {
    const old = before.get(region);
    if (!old) added += 1;
    else if (old.size !== codes.size || [...codes].some((c) => !old.has(c))) changed += 1;
  }
  for (const region of before.keys()) if (!after.has(region)) removed += 1;
  return { added, removed, changed };
}

/**
 * For each regular warning that can be compared, its id -> {added, removed, changed} against the
 * issuance before it in its stream. `records` are all the posts loaded, whatever the page shows.
 * No entry for the oldest issuance loaded, when either issuance is incomplete (see union), or when a
 * loading gap ({from, to}, inclusive: stats.coverage) lies between the two's posts: an issuance in it
 * may be the one before, or a post of either.
 */
export function marineDiffs(records, gaps = []) {
  const streams = new Map();   // stream -> issued -> posts
  for (const r of records) {
    if (!r.marine || r.marine.issued === null) continue;
    const stream = streamOf(r);
    if (!streams.has(stream)) streams.set(stream, new Map());
    const issuances = streams.get(stream);
    if (!issuances.has(r.marine.issued)) issuances.set(r.marine.issued, []);
    issuances.get(r.marine.issued).push(r);
  }
  const out = new Map();
  for (const issuances of streams.values()) {
    let before = null;
    let since = 0;          // the first post of the issuance before
    for (const issued of [...issuances.keys()].sort((a, b) => a - b)) {
      const posts = issuances.get(issued);
      const now = union(posts);
      const times = posts.map((r) => r.created_at);
      const until = Math.max(...times);
      if (before?.complete && now.complete && !gaps.some((g) => g.from <= until && g.to >= since)) {
        const diff = compare(before.areas, now.areas);
        for (const r of posts) if (isRegular(r)) out.set(r.id, diff);
      }
      before = now;
      since = Math.min(...times);
    }
  }
  return out;
}

export function diffText(diff) {
  if (!diff) return '';
  const changed = diff.changed ? ` ・ 種類が変わった ${diff.changed} 海域` : '';
  return `前回から +${diff.added} 海域 / −${diff.removed} 海域${changed}`;
}

/**
 * The rows of the list from the posts it shows, newest first: the regular warnings of one stream
 * (two or more) become one row where its newest one is, whatever stands between them. A row is
 * {record} or {stream, records} (newest first).
 */
export function foldRows(records) {
  const folds = new Map();
  for (const r of records) {
    if (!isRegular(r)) continue;
    const stream = streamOf(r);
    if (!folds.has(stream)) folds.set(stream, []);
    folds.get(stream).push(r);
  }
  const rows = [];
  const placed = new Set();
  for (const r of records) {
    const stream = streamOf(r);
    const list = isRegular(r) ? folds.get(stream) : null;
    if (!list || list.length < 2) rows.push({ record: r });
    else if (!placed.has(stream)) { placed.add(stream); rows.push({ stream, records: list }); }
  }
  return rows;
}
