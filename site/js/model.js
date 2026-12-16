// Pure logic shared by the page and its tests (no DOM, no network).
import { machineTags } from './map-model.js';
import { marinePairs } from './marine.js';

export const BOT = '00810deaa0cbe5c3aacdf9adae77f44d3c3c3526596c82e7467acf69090bf8b5';
export const STATUS_KIND = 30078;
/**
 * The bot's NIP-28 channel: the id of its kind 40 event, or null before it exists
 * (docs/design/nip28-channel.md). The receiver posts normal reports to kind 1 and the
 * channel (kind 42), test and training reports and repeated marine and weather issuances to the
 * channel only.
 * Created 2026-12-06 (kind 40 「しらす 災危通報」 on wss://yabu.me).
 */
export const CHANNEL = '47f628c4570c7b6231a0133021bf15b263f0be5266b87b37eee500d557d88493';
export const CHANNEL_MESSAGE_KIND = 42;

/** The kinds the page reads: kind 1, and the channel's kind 42 once there is a channel. */
export const postKinds = (channel = CHANNEL) => (channel ? [1, CHANNEL_MESSAGE_KIND] : [1]);

/** The relay filter for the bot's posts (kinds of postKinds), with `fields` such as since, until, limit. */
export const postFilter = (fields = {}, channel = CHANNEL) => ({ kinds: postKinds(channel), authors: [BOT], ...fields });

/**
 * Whether a received event is read (checked and counted in what the page has read): the bot's
 * events of the kinds the filter asks for. Which of them are shown is isPost.
 */
export function isRead(e, { author = BOT, channel = CHANNEL } = {}) {
  return e?.pubkey === author && postKinds(channel).includes(e.kind);
}

/**
 * Whether a post is a test or training post: the `#訓練` hashtag, or the machine flag the receiver adds
 * by the same rule (shirasu.flag training). The receiver puts `#訓練` on every test or training post,
 * not on channel-only repeats (isChannelOnly).
 */
export function isTraining(tags) {
  return tags.some((t) => (t[0] === 't' && t[1] === '訓練') || (t[0] === 'l' && t[1] === 'training' && t[2] === 'shirasu.flag'));
}

/** Whether a post is a repeated issuance the receiver put in the channel only (shirasu.flag channel-only). */
export function isChannelOnly(tags) {
  return tags.some((t) => t[0] === 'l' && t[1] === 'channel-only' && t[2] === 'shirasu.flag');
}

/**
 * Whether a bot event is a post the page shows: every kind 1, and every kind 42 posted in the channel (an
 * `e` tag with the root marker naming it, and no reply). A normal report's kind 42 is a copy of its
 * kind 1: the Feed (js/feed.js) keeps the two as one post, so nothing is counted twice.
 */
export function isPost(e, channel = CHANNEL) {
  if (e.kind === 1) return true;
  if (!channel || e.kind !== CHANNEL_MESSAGE_KIND) return false;
  const marked = (marker) => e.tags.some((t) => t[0] === 'e' && t[3] === marker);
  return e.tags.some((t) => t[0] === 'e' && t[1] === channel && t[3] === 'root') && !marked('reply');
}

/**
 * What a kind 1 post and its channel copy share: the author, `created_at` and `content` (the receiver
 * makes the copy from the signed kind 1's own, docs/design/nip28-channel.md 3章). Tags are not compared:
 * the copy has an `e` tag more, and a training copy may have `#訓練` more.
 */
export const copyKey = (e) => JSON.stringify([e.pubkey, e.created_at, e.content]);
export const STATUS_D = 'shirasu/status';
export const STALE_STATUS_SECONDS = 15 * 60;
/** How far ahead of this device's clock an event may be and still count (device clocks drift). */
export const CLOCK_SKEW_SECONDS = 5 * 60;

// Report families, in the order shown. Keys are the lowercase `t` tag values
// (the fixed vocabulary of shirasu/reports/publication.py).
export const TYPES = ['地震', '津波', '南海トラフ', '気象情報', '洪水', '台風', '火山', '降灰', '海上警報',
  'jアラート', 'lアラート', '自治体情報', '海外災害情報'];
const TYPE_LABEL = { 'jアラート': 'Jアラート', 'lアラート': 'Lアラート' };
export const label = (t) => TYPE_LABEL[t] || t || 'その他';

// Images come only from the image service, now or at its old address (old posts).
export const IMAGE_ORIGINS = ['https://shirasu-images.yabu.me', 'https://shirasu-images.vercel.app'];

/** The URL if it is an https image-service URL, else ''. Anything else (javascript:, data:, other hosts) is dropped. */
export function safeImage(value) {
  if (typeof value !== 'string' || value.length > 8192) return '';
  let u;
  try { u = new URL(value); } catch { return ''; }
  if (u.protocol !== 'https:' || u.username || u.password || !IMAGE_ORIGINS.includes(u.origin)) return '';
  return u.href;
}

const LEGACY_ATTRIBUTION = /^出典・利用条件：/;

/** A bot post (kind 1, or a post of the channel: isPost; already verified) as the page shows it. */
export function parse(e) {
  const ts = e.tags.filter((t) => t[0] === 't').map((t) => String(t[1] ?? ''));
  // The family is the one `t` tag of the fixed vocabulary; the area and 訓練 tags around it are not.
  const type = ts.find((t) => TYPES.includes(t)) || '';
  const imeta = e.tags.find((t) => t[0] === 'imeta');
  const im = {};
  if (imeta) {
    for (const part of imeta.slice(1)) {
      const i = part.indexOf(' ');
      if (i > 0) im[part.slice(0, i)] = part.slice(i + 1);
    }
  }
  let text = e.content;
  let nmea = [];
  const sep = text.lastIndexOf('\n---\n');
  if (sep >= 0) {
    nmea = text.slice(sep + 5).match(/\$QZQSM,[0-9A-Fa-f,]+\*[0-9A-Fa-f]{2}/g) || [];
    text = text.slice(0, sep);
  }
  let lines = text.split('\n');
  if (im.url && lines[0].trim() === im.url) lines = lines.slice(1);
  lines = lines.filter((l) => !/^(#\S+\s*)+$/.test(l.trim()) && !LEGACY_ATTRIBUTION.test(l.trim()));
  const body = lines.join('\n').trim();
  const bodyLines = body.split('\n').filter((l) => l.trim());
  const title = bodyLines[0] || '(本文なし)';
  const map = machineTags(e.tags);
  return {
    id: e.id, kind: e.kind, created_at: e.created_at, type, training: isTraining(e.tags),
    image: safeImage(im.url), alt: typeof im.alt === 'string' ? im.alt : '', body,
    title,
    rest: bodyLines.length ? body.slice(body.indexOf(title) + title.length).trim() : '',
    snippet: bodyLines.slice(1).join(' ').replace(/\s+/g, ' ').slice(0, 160),
    nmea, search: (body + ' ' + label(type)).toLowerCase(),
    // What the map draws, from the v1 machine-readable tags; null for posts made before them.
    map,
    // What the folding of marine warnings compares (js/marine.js); null for other posts.
    marine: map?.type === 'marine' ? { pairs: marinePairs(e.tags), issued: map.issued, truncated: map.truncated } : null,
  };
}

/**
 * Whether a post cancels or lifts something: the v1 tags say so (`cancel`, `all-clear`), or, for posts
 * made before those tags, its title has 取消・取り消し・解除 (the receiver's titles, e.g. 「…(取消)」「…解除」).
 */
export function isCleared(r) {
  return Boolean(r.map?.cleared) || /取消|取り消し|解除/.test(r.title || '');
}

const STATES = ['ok', 'degraded', 'down'];

/**
 * The receiver status carried by a verified kind 30078 event, or null if the event is not
 * one (wrong author, kind or d tag, bad JSON, unknown state) or is dated too far in the future.
 */
export function statusFrom(e, now, author = BOT) {
  if (e.pubkey !== author || e.kind !== STATUS_KIND) return null;
  if (!e.tags.some((t) => t[0] === 'd' && t[1] === STATUS_D)) return null;
  if (e.created_at > now + CLOCK_SKEW_SECONDS) return null;
  let c;
  try { c = JSON.parse(e.content); } catch { return null; }
  if (!c || typeof c !== 'object' || !STATES.includes(c.state)) return null;
  const last = c.last_received_at;
  return {
    state: c.state,
    last_received_at: Number.isSafeInteger(last) && last > 0 && last <= now + CLOCK_SKEW_SECONDS ? last : null,
    pending: Number.isSafeInteger(c.pending) && c.pending >= 0 ? c.pending : null,
    version: typeof c.version === 'string' ? c.version.slice(0, 32) : '',
    updated_at: e.created_at,
  };
}

/** 'ok' / 'degraded' / 'down' from a fresh status, else 'unknown' (none, or older than 15 minutes). */
export function overallState(status, now) {
  if (!status || now - status.updated_at > STALE_STATUS_SECONDS) return 'unknown';
  return status.state;
}

/**
 * Post counts per bucket over the last `hours`, oldest first. Buckets end on whole hours.
 * Buckets that start before `coveredSince` (when the history was cut by the relay's limit)
 * are marked as gaps rather than shown as empty, and those holding a `skipped` second
 * (js/feed.js nextPage) as partial.
 */
export function buckets(times, now, { hours = 72, size = 1, coveredSince = null, skipped = [] } = {}) {
  const n = Math.ceil(hours / size);
  const end = Math.ceil(now / 3600) * 3600;
  const start = end - n * size * 3600;
  const out = Array.from({ length: n }, (_, i) => {
    const from = start + i * size * 3600;
    return {
      from, to: from + size * 3600, count: 0, gap: coveredSince !== null && from < coveredSince,
      // A second with more posts than the relay returns in one page: some of them are not loaded.
      partial: skipped.some((t) => t >= from && t < from + size * 3600),
    };
  });
  for (const t of times) {
    const i = Math.floor((t - start) / (size * 3600));
    if (i >= 0 && i < n) out[i].count += 1;
  }
  return out;
}
