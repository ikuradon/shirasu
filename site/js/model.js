// Pure logic shared by the page and its tests (no DOM, no network).
import { machineTags } from './map-model.js';

export const BOT = '00810deaa0cbe5c3aacdf9adae77f44d3c3c3526596c82e7467acf69090bf8b5';
export const STATUS_KIND = 30078;
export const STATUS_D = 'shirasu/status';
export const STALE_STATUS_SECONDS = 15 * 60;
/** How far ahead of this device's clock an event may be and still count (device clocks drift). */
export const CLOCK_SKEW_SECONDS = 5 * 60;

// Report families, in the order shown. Keys are the lowercase `t` tag values
// (the fixed vocabulary of shirasu/reports/publication.py).
export const TYPES = ['地震', '津波', '南海トラフ', '気象情報', '洪水', '台風', '火山', '降灰', '海上警報',
  'jアラート', 'lアラート', '自治体情報', '海外災害情報'];
// Area hashtags follow the type (shirasu/reports/publication.py PREFECTURES, NATIONWIDE); they are not a family.
const AREA_TAGS = new Set(['全国', '北海道', '青森県', '岩手県', '宮城県', '秋田県', '山形県', '福島県', '茨城県', '栃木県',
  '群馬県', '埼玉県', '千葉県', '東京都', '神奈川県', '新潟県', '富山県', '石川県', '福井県', '山梨県', '長野県', '岐阜県',
  '静岡県', '愛知県', '三重県', '滋賀県', '京都府', '大阪府', '兵庫県', '奈良県', '和歌山県', '鳥取県', '島根県', '岡山県',
  '広島県', '山口県', '徳島県', '香川県', '愛媛県', '高知県', '福岡県', '佐賀県', '長崎県', '熊本県', '大分県', '宮崎県',
  '鹿児島県', '沖縄県']);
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

/** A bot post (kind 1, already verified) as the page shows it. */
export function parse(e) {
  const ts = e.tags.filter((t) => t[0] === 't').map((t) => String(t[1] ?? ''));
  const type = ts.find((t) => t !== 'qzss' && t !== '訓練' && !AREA_TAGS.has(t)) || '';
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
  return {
    id: e.id, created_at: e.created_at, type, training: ts.includes('訓練'),
    image: safeImage(im.url), alt: typeof im.alt === 'string' ? im.alt : '', body,
    title,
    rest: bodyLines.length ? body.slice(body.indexOf(title) + title.length).trim() : '',
    snippet: bodyLines.slice(1).join(' ').replace(/\s+/g, ' ').slice(0, 160),
    nmea, search: (body + ' ' + label(type)).toLowerCase(),
    // What the map draws, from the v1 machine-readable tags; null for posts made before them.
    map: machineTags(e.tags),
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
