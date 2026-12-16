import { Relay, bech32, nevent } from './js/relay.js';
import { areaNames, loadPost, noteHash, parseTarget, permalinkSearch } from './js/permalink.js';
import { createVerifier } from './js/verifier.js';
import { Feed, nextPage } from './js/feed.js';
import { diffText, foldRows, marineDiffs } from './js/marine.js';
import { wellFormed } from './js/verify.js';
import {
  BOT, CHANNEL, CHANNEL_MESSAGE_KIND, STATUS_KIND, STATUS_D, TYPES, label, parse, statusFrom, overallState, buckets, isCleared, isPost, isRead,
  postFilter,
} from './js/model.js';
import { renderMarkdown, repoLinkResolver } from './js/markdown.js';
import { ReportMap } from './js/map.js';
import { LAYER, cityFile, drawKey, drawnAreas, levelText } from './js/map-model.js';
import { features } from './js/topo.js';
import { CatchUp, calendar, countSince, coverage, dayStart, weekStart } from './js/stats.js';
import {
  ALL, Q_MAX, REACH, advance, cover, defaultRate, ends, moveThumb, playPlan, preset, presetOf, readView, resolve, shownBy, sliderMin, thumbs, within, writeView,
} from './js/period.js';

// ---- settings -------------------------------------------------------------
const RELAY = 'wss://yabu.me';
const WEB = 'https://yabu.me';                  // web viewer for "Nostr で開く"
const REPO = 'https://github.com/ikuradon/shirasu';
const IMAGES_HEALTH_URL = '/healthz/images';     // same-origin route to the image service's /healthz
const PAGE = 30;
const HOURS = 72;
// yabu.me (strfry) caps a REQ's limit at 500 (maxFilterLimit) and answers more with 500 and EOSE,
// so never ask for more: a full answer then means "there may be more", and we page back.
const RELAY_MAX_LIMIT = 500;
const HISTORY_LIMIT = RELAY_MAX_LIMIT;
const BACKFILL_PAGES = 4;                        // up to 500 + 4 × 500 posts to cover the 72 hours
const COVER_PAGES = 10;                          // a period from a link may read this many more pages back
const HISTORY_TIMEOUT_MS = 15000;
const LIVE_OVERLAP_SECONDS = 120;                // re-read this much before the newest post on reconnect

// ---- helpers --------------------------------------------------------------
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const now = () => Math.floor(Date.now() / 1000);
const jst = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const jstTime = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit' });
const jstDate = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', weekday: 'short' });
const jstMinute = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', dateStyle: 'long', timeStyle: 'short' });
const jstFull = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', dateStyle: 'long', timeStyle: 'medium' });
function ago(sec) {
  const d = now() - sec;
  if (d < 0) return '端末の時計より先';
  if (d < 60) return 'たった今';
  if (d < 3600) return `${Math.floor(d / 60)}分前`;
  if (d < 86400) return `${Math.floor(d / 3600)}時間前`;
  return `${Math.floor(d / 86400)}日前`;
}
let toastTimer;
function toast(msg) {
  const t = $('#toast');
  t.textContent = msg; t.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 1800);
}
async function copy(text, msg) {
  try { await navigator.clipboard.writeText(text); toast(msg); } catch { toast('コピーできませんでした'); }
}
const typeColor = (t) => `var(--t-${TYPES.includes(t) ? t : 'other'})`;
const MARINE = '海上警報';
/** Marine warnings are drawn muted on the map, unless they are the only type chosen. */
const marineOnly = () => state.types.size === 1 && state.types.has(MARINE);
const mapMuted = (family) => family === MARINE && !marineOnly();
const mapColor = (family) => (mapMuted(family) ? 'var(--muted-marine)' : typeColor(family));

/**
 * The post that appeared last in the time-lapse (the newest of those drawn together), marked "いま"
 * until the next one. From the plan, so a post taking its copy's place is followed.
 */
const playingPost = () => (state.play?.count ? state.play.plan.posts[state.play.count - 1] : null);
const TAG_NOW = '<span class="tag-now">いま</span>';

/** Re-render a container and give focus back to the element with the same data key. */
function keepFocus(container, key, fn) {
  const active = document.activeElement;
  const value = container.contains(active) ? active.dataset[key] : undefined;
  fn();
  if (value !== undefined) {
    const el = [...container.querySelectorAll(`[data-${key}]`)].find((x) => x.dataset[key] === value);
    if (el) el.focus({ preventScroll: true });
  }
}

// ---- state ----------------------------------------------------------------
// An old `#note1…` link opens the permanent page, before anything else writes the URL.
const oldLink = noteHash(location.hash);
if (oldLink) history.replaceState(null, '', `${location.pathname}?${permalinkSearch(location.search, nevent(parseTarget(oldLink).id, RELAY, BOT))}`);
const params = new URLSearchParams(location.search);
// The `e` of the URL names one report: its permanent page is shown instead of the list.
let permaValue = params.get('e');
// The view in the URL (js/period.js): values that do not parse are ignored. A permanent page has none.
const view = readView(permaValue === null ? location.search : '', { types: TYPES, now: now() });
let detailId = null;     // the post in the detail dialog, whose link the URL then is
const state = {
  events: null,            // verified posts by id (the Feed's map, set below)
  types: new Set(view.types),
  training: view.training,
  q: view.q,
  period: view.period || ALL,   // the map's and the list's period (js/period.js)
  area: view.area,         // the area or mark chosen on the map (its key), kept in the URL
  // The time-lapse: {plan, at, rate, running, count, batch: posts that appeared together last,
  // shown: Set of the ids played so far}
  play: null,
  bucket: null,            // index into the activity bars, or null
  bucketSize: 1,           // hours per bar (3 on narrow screens)
  shown: PAGE,
  foldOpen: new Set(),     // the streams whose folded marine warnings are expanded
  oldest: Infinity,
  newest: 0,
  history: 'loading',      // loading | done | timeout | closed
  historyCount: 0,
  historyFull: false,      // the first answer hit the limit: older posts in the 72 hours may be missing
  truncated: false,        // after paging back, the 72 hours are still not all loaded
  olderUntil: null,        // where the next older page starts (inclusive); null: from the oldest post
  olderLoading: false,
  olderError: '',
  exhausted: false,
  skipped: new Set(),      // seconds with more posts than one page holds: not all loaded (feed.nextPage)
  // After the history: when the live subscription was lost (disconnected or CLOSED), what it asked for on
  // coming back, and the spans it missed (stats.missedWhileAway).
  liveLost: null,
  catchUp: null,           // a stats.CatchUp until the EOSE after coming back
  missed: [],
};
/** Served from this machine (a local preview or the page tests), not from the site. */
const LOCAL = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
// The samples (unsigned posts from tests/fixtures/map-sample.json, a made-up status) work only there:
// on the site ?map=sample and ?status=sample are ignored and the page reads the relay as usual.
const SAMPLE_MAP = LOCAL && params.get('map') === 'sample';
const SAMPLE_STATUS = LOCAL && params.get('status') === 'sample';
const freshIds = new Set();
// Posts that just arrived (live, or appearing in a time-lapse), by when: their map shapes glow.
const arrived = new Map();
const GLOW_MS = 2600;

/** The list's URL: the view, and the other parameters but `e`. */
function listUrl() {
  const p = new URLSearchParams(location.search);
  p.delete('e');
  const s = writeView(p.toString(), state);
  return location.pathname + (s ? '?' + s : '');
}
const permalinkUrl = (value) => `${location.pathname}?${permalinkSearch(location.search, value)}`;
const neventOf = (r) => nevent(r.id, RELAY, BOT, r.kind === CHANNEL_MESSAGE_KIND ? r.kind : undefined);

function saveUrl() {
  // On a permanent page or with the dialog open the URL is that report's: the view is written when it is left.
  if (permaValue !== null || detailId) return;
  const s = writeView(location.search, state);
  const url = location.pathname + (s ? '?' + s : '') + location.hash;
  if (url !== location.pathname + location.search + location.hash) history.replaceState(null, '', url);
}
saveUrl();   // the link as read: what did not parse is gone, the search is cut to what the box takes
if (permaValue !== null) history.replaceState(null, '', permalinkUrl(permaValue) + location.hash);

// The sorted list is kept until the posts change (a copy replaced by its post keeps the count).
let sortedCache = { version: -1, list: [] };
function sorted() {
  if (sortedCache.version !== feed.version) {
    sortedCache = { version: feed.version, list: [...state.events.values()].sort((a, b) => b.created_at - a.created_at || (a.id < b.id ? -1 : 1)) };
  }
  return sortedCache.list;
}
/**
 * Whether a post is marked as in the channel only: no kind 1 of it (training, or a report the receiver
 * does not post to kind 1). Said only once the history is read, and not at the edge of what was read,
 * where the kind 1 may be just outside.
 */
const channelOnly = (r) => r.kind === CHANNEL_MESSAGE_KIND && state.history === 'done' &&
  (state.exhausted || r.created_at > state.oldest) && !state.skipped.has(r.created_at);
const TAG_ONLY = '<span class="tag-channel">チャンネルのみ</span>';
// The activity bars, once per drawing (matches() asks for them for every post while a bar is chosen).
let barsCache = null;
const bars = () => (barsCache ??= barsNow());
// Each bar also counts its marine warnings, drawn apart.
const barsNow = () => {
  const records = [...state.events.values()].filter((r) => matches(r, { ignoreBucket: true, ignorePeriod: true }));
  const count = (list) => buckets(list.map((r) => r.created_at), now(),
    { hours: HOURS, size: state.bucketSize, coveredSince: state.truncated ? state.oldest : null, skipped: [...state.skipped] });
  const marine = count(records.filter((r) => r.type === MARINE));
  return count(records).map((b, i) => ({ ...b, marine: marine[i].count }));
};
/**
 * Whether a post is in the period. During a time-lapse only the posts the play has reached count:
 * the play works on the posts it started with, so posts verified later or loaded from older pages,
 * and the clock moving the period on, change nothing until it stops.
 */
function inPeriod(r) {
  return state.play ? state.play.shown.has(r.id) : within(r, resolve(state.period, now()));
}
function matches(r, { ignoreType = false, ignoreBucket = false, ignorePeriod = false } = {}) {
  if (!ignoreType && state.types.size && !state.types.has(r.type)) return false;
  if (!ignorePeriod && !inPeriod(r)) return false;
  if (state.training === 'real' && r.training) return false;
  if (state.training === 'only' && !r.training) return false;
  if (state.q && !state.q.toLowerCase().split(/\s+/).every((w) => r.search.includes(w))) return false;
  if (!ignoreBucket && state.bucket !== null) {
    const b = bars()[state.bucket];
    if (!b || r.created_at < b.from || r.created_at >= b.to) return false;
  }
  return true;
}

// ---- rendering ------------------------------------------------------------
function renderChips() {
  const counts = {};
  for (const r of state.events.values()) if (matches(r, { ignoreType: true })) counts[r.type] = (counts[r.type] || 0) + 1;
  // During a time-lapse the counts grow with the play, but every type of the period keeps its chip.
  const inWindow = new Set(state.play ? state.play.plan.posts.map((r) => r.type) : []);
  const present = TYPES.filter((t) => counts[t] || state.types.has(t) || inWindow.has(t));
  const extra = Object.keys(counts).filter((t) => !TYPES.includes(t));
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  const el = $('#chips');
  keepFocus(el, 'type', () => {
    el.innerHTML =
      `<button type="button" class="chip all" data-type="" aria-pressed="${!state.types.size}">すべて <span class="n">${total}</span></button>` +
      [...present, ...extra].map((t) => `<button type="button" class="chip" data-type="${esc(t)}" aria-pressed="${state.types.has(t)}">${esc(label(t))} <span class="n">${counts[t] || 0}</span></button>`).join('');
    // Colors go through CSSOM: the CSP has no 'unsafe-inline' for style attributes.
    for (const b of el.querySelectorAll('.chip:not(.all)')) b.style.setProperty('--c', typeColor(b.dataset.type));
  });
}

// Cards are kept by id and rebuilt only when their time text changes (once a minute), so a redraw
// (a new post, a time-lapse step) moves existing cards instead of building every card again.
let cardCache = new Map();
// Against the issuance before, over every post loaded: the same whatever the page shows.
let diffCache = { key: '', map: new Map() };
function diffOf(r) {
  const gaps = [...[...state.skipped].map((t) => ({ from: t, to: t })), ...missedSpans()];
  const key = `${feed.version}|${gaps.map((g) => `${g.from}-${g.to}`)}`;
  if (diffCache.key !== key) diffCache = { key, map: marineDiffs(state.events.values(), gaps) };
  return diffText(diffCache.map.get(r.id));
}

/** What the live subscription missed, and what it is missing while it is away. */
const missedSpans = () => (state.liveLost !== null ? [...state.missed, { from: state.liveLost, to: Infinity }] : state.missed);

function cardFor(r) {
  const stamp = `${Math.floor(now() / 60)}:${channelOnly(r)}:${diffOf(r)}`;
  let li = cardCache.get(r.id);
  const reused = li && li.dataset.stamp === stamp;
  if (!reused) {
    li = card(r);
    li.dataset.stamp = stamp;
  }
  if (freshIds.has(r.id)) {
    if (reused) { li.classList.remove('new'); void li.offsetWidth; }   // restart the slide-in on a reused card
    li.classList.add('new');
  }
  const playing = r.id === playingPost()?.id;
  li.classList.toggle('playing', playing);
  if (playing) li.setAttribute('aria-current', 'true'); else li.removeAttribute('aria-current');
  return li;
}

function card(r) {
  const li = document.createElement('li');
  li.className = 'card';
  li.addEventListener('animationend', (ev) => { if (ev.animationName === 'flash') li.classList.remove('new'); });
  li.style.setProperty('--c', typeColor(r.type));
  li.tabIndex = 0;
  li.dataset.id = r.id;
  const diff = diffOf(r);
  li.setAttribute('aria-label', `${label(r.type)} ${r.title}${diff ? ` ${diff}` : ''}`);
  li.innerHTML = `
    <div class="thumb">${r.image ? `<img loading="lazy" decoding="async" alt="" src="${esc(r.image)}">` : '<span class="noimg">画像なし</span>'}</div>
    <div class="card-body">
      <div class="meta">${TAG_NOW}<span class="type">${esc(label(r.type))}</span>${r.training ? '<span class="tag-train">訓練・試験</span>' : ''}${channelOnly(r) ? TAG_ONLY : ''}
        <time class="time" datetime="${new Date(r.created_at * 1000).toISOString()}" title="${esc(jstFull.format(r.created_at * 1000))}">${jst.format(r.created_at * 1000)}・${ago(r.created_at)}</time></div>
      <h3>${esc(r.title)}</h3>
      ${diff ? `<p class="marine-diff">${esc(diff)}</p>` : ''}
      ${r.snippet ? `<p class="snippet">${esc(r.snippet)}</p>` : ''}
    </div>`;
  const img = li.querySelector('img');
  if (img) {
    img.onload = () => img.classList.add('ok');
    img.onerror = () => { img.parentElement.innerHTML = '<span class="noimg">画像を読み込めません</span>'; };
  }
  return li;
}

const skeletons = () => Array.from({ length: 6 }, () => '<li class="skeleton" aria-hidden="true"></li>').join('');
const HISTORY_ERROR = {
  timeout: 'リレーから応答がありません。接続が戻ると自動で読み込みます。',
  closed: 'リレーが読み込みを断りました。しばらくしてから再読み込みしてください。',
};

/** One row for a stream's regular marine warnings (js/marine.js foldRows), with each of them inside. */
function foldRow({ stream, records }, cards) {
  const li = document.createElement('li');
  li.className = 'fold';
  const open = state.foldOpen.has(stream);
  const [newest] = records;
  const range = `${jst.format(records.at(-1).created_at * 1000)}〜${jst.format(newest.created_at * 1000)}`;
  const diff = diffOf(newest);
  li.innerHTML = `<button type="button" class="fold-btn" data-id="fold:${stream}" data-fold="${stream}" aria-expanded="${open}"${open ? ` aria-controls="fold-${stream}"` : ''}>
      <span class="fold-title">${TAG_NOW}<span class="type">${esc(label(MARINE))}</span>${newest.training ? '<span class="tag-train">訓練・試験</span>' : ''}
        <b>定時の海上警報 ${records.length} 件</b> <span class="fold-range">（${range}）</span></span>
      ${diff ? `<span class="marine-diff">${esc(diff)}</span>` : ''}
    </button>${open ? `<ul class="cards fold-cards" id="fold-${stream}"></ul>` : ''}`;
  li.style.setProperty('--c', typeColor(MARINE));
  if (open) {
    const inner = records.map(cardFor);
    cards.push(...inner);
    li.querySelector('ul').append(...inner);
  }
  if (records.some((r) => freshIds.has(r.id))) li.classList.add('new');
  // A closed fold stands for the post inside that appeared last; an open one marks the card itself.
  if (!open && records.some((r) => r.id === playingPost()?.id)) li.classList.add('playing');
  li.addEventListener('animationend', (ev) => { if (ev.animationName === 'flash') li.classList.remove('new'); });
  return li;
}

function renderList() {
  const all = sorted().filter((r) => matches(r));
  const rows = foldRows(all);
  const list = $('#cards');
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.id : undefined;
  keepFocus(list, 'id', () => {
    const cards = [];
    const items = rows.slice(0, state.shown).map((row) => {
      if (!row.record) return foldRow(row, cards);
      const li = cardFor(row.record);
      cards.push(li);
      return li;
    });
    cardCache = new Map(cards.map((li) => [li.dataset.id, li]));
    list.replaceChildren(...items);
    if (!all.length) {
      list.innerHTML = state.history === 'loading' ? skeletons()
        : `<li class="empty">${esc(HISTORY_ERROR[state.history] && !state.events.size ? HISTORY_ERROR[state.history] : '条件に合う通報はありません')}</li>`;
    }
  });
  // A focused card that a new warning folded away: the focus moves to its fold rather than being lost.
  if (focused && !list.contains(document.activeElement)) {
    const row = rows.find((x) => x.records?.some((r) => r.id === focused));
    if (row) list.querySelector(`[data-fold="${row.stream}"]`)?.focus({ preventScroll: true });
  }
  freshIds.clear();
  const b = state.bucket !== null ? bars()[state.bucket] : null;
  const bucketNote = b ? `（${jst.format(b.from * 1000)}〜${jstTime.format(b.to * 1000)}）` : '';
  const rejected = feed.rejected ? ` ・ 署名を確認できず除外 ${feed.rejected}件` : '';
  $('#result-count').textContent = state.events.size
    ? `${periodText()}の${all.length}件${bucketNote}を表示中 ・ 読み込み済み ${state.events.size}件（${jst.format(state.oldest * 1000)}以降）${rejected}` : rejected.replace(' ・ ', '');
  const more = $('#more');
  more.hidden = state.exhausted && rows.length <= state.shown;
  more.disabled = state.olderLoading;
  more.textContent = state.olderLoading ? '読み込み中…' : state.olderError ? `${state.olderError}もう一度読み込む` : 'さらに読み込む';
  renderChips();
}

let activityKey = '';
function renderActivity() {
  const bs = bars();
  if (state.bucket !== null && (state.bucket >= bs.length || bs[state.bucket].gap)) state.bucket = null;
  // The 72 bars change with the posts and the hour, not with a time-lapse step: skip a redraw that changes nothing.
  const key = [state.bucket, state.bucketSize, state.truncated, state.oldest, state.skipped.size, ...bs.map((b) => `${b.from}:${b.count}:${b.marine}:${+b.gap}:${+b.partial}`)].join('|');
  if (key === activityKey) return;
  activityKey = key;
  const max = Math.max(1, ...bs.map((b) => b.count));
  const el = $('#bars');
  keepFocus(el, 'b', () => {
    el.innerHTML = bs.map((b, i) => {
      const when = `${jst.format(b.from * 1000)}〜${jstTime.format(b.to * 1000)}`;
      const sea = b.marine ? `（うち海上警報 ${b.marine}件）` : '';
      const text = b.gap ? `${when}: 未取得` : `${when}: ${b.count}件${sea}${b.partial ? '（一部未取得の可能性）' : ''}`;
      return `<button type="button" class="${b.count ? 'has' : ''}${b.gap ? ' gap' : ''}${b.partial ? ' partial' : ''}" data-b="${i}" aria-pressed="${state.bucket === i}"${b.gap ? ' disabled' : ''} title="${text}" aria-label="${text}"><span>${b.marine && !b.gap ? '<i class="sea"></i>' : ''}</span></button>`;
    }).join('');
    // Bar heights through CSSOM (CSP). The button is the full height, so the tap target is too.
    el.querySelectorAll('button').forEach((btn, i) => {
      const n = bs[i].count;
      btn.firstChild.style.height = `${bs[i].gap ? 100 : n ? Math.max(8, Math.round((n / max) * 100)) : 4}%`;
      const sea = btn.querySelector('.sea');
      if (sea) sea.style.height = `${(bs[i].marine / n) * 100}%`;
    });
  });
  const total = bs.reduce((a, b) => a + b.count, 0);
  $('#activity-total').textContent = `${total}件・棒で${state.bucketSize}時間ごとに絞り込み`;
  const note = $('#activity-note');
  const notes = [];
  if (state.truncated) notes.push(`件数が多いため、${jst.format(state.oldest * 1000)}より前は読み込んでいません（斜線の棒）。`);
  if (state.skipped.size) {
    const seconds = [...state.skipped].sort((a, b) => a - b).map((t) => jstFull.format(t * 1000)).join('、');
    notes.push(`${seconds} の1秒だけでリレーの上限（${RELAY_MAX_LIMIT}件）が埋まりました。その秒は一部未取得の可能性があります（点線の棒）。`);
  }
  note.hidden = !notes.length;
  note.textContent = notes.join(' ');
}

let renderQueued = false;
function render() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false; barsCache = null;
    renderPeriod(); renderNow(); renderList(); renderActivity(); renderStatus(); renderMap(); renderStats(); renderPermalinkTime();
  });
}

// ---- map --------------------------------------------------------------------
const FLAG_LABEL = { cancel: '取消', correction: '訂正', 'all-clear': '解除', update: '更新', test: '試験', training: '訓練' };
let mapShown = [];           // posts in the map's window (with tags or without)
let mapDrawn = null;         // the last drawing: {choices, drawn, failed}
let mapState = 'idle';
let mapLastChoice = null;    // the list item chosen last, to return focus to when the list comes back
let pendingArea = state.area;   // from the URL, until it is drawn or another is chosen

const reportMap = new ReportMap({
  svg: $('#map'),
  color: (family) => mapColor(family),
  muted: (family) => mapMuted(family),
  onSelect(selection) {
    renderMapSide(selection);
    // A selection lost while a time-lapse runs comes back with the URL's value afterwards.
    if (!state.play && !pendingArea) { state.area = selection?.key || null; saveUrl(); }
  },
  onState(s) { mapState = s; renderMapNote(); },
  onDrawn(result) {
    mapDrawn = result;
    renderMapNote();
    // The area from the URL is chosen once it is drawn (the posts and map data arrive later).
    if (pendingArea && result.choices.some((c) => c.key === pendingArea)) {
      const key = pendingArea;
      pendingArea = null;
      reportMap.select(key, { keep: true });
      return;
    }
    if (!reportMap.selected) renderMapSide(null);
  },
});

/** Redraw the map only. It follows the filters and the period, but not the activity bars. */
// The map is the slowest part of a redraw: it is drawn again only when its posts changed, and while a
// time-lapse plays at most once a second (the list follows every step).
const MAP_PLAY_MS = 1000;
let mapKey = '';
let mapDrawnAt = 0;
let mapTimer = null;
function renderMap() {
  clearTimeout(mapTimer);
  const wait = MAP_PLAY_MS - (performance.now() - mapDrawnAt);
  if (state.play?.running && wait > 0) { mapTimer = setTimeout(renderMap, wait); return; }
  mapShown = [...state.events.values()].filter((r) => matches(r, { ignoreBucket: true }));
  const tagged = mapShown.filter((r) => r.map);
  // The marine colour follows the type filter, and the time-lapse's "いま" may move to a post with
  // nothing to draw: both can leave the posts drawn the same.
  const latest = playingPost()?.id ?? null;
  const key = `${marineOnly()}|${latest}|${drawKey(tagged)}`;
  if (key !== mapKey) {
    mapKey = key;
    mapDrawnAt = performance.now();
    reportMap.show(tagged, { glow: glowAges(), latest });
  }
  renderMapNote();
}

/** Ages (ms) of the posts whose shapes are still glowing; none with reduced motion. */
function glowAges() {
  const t = performance.now();
  const ages = new Map();
  for (const [id, at] of arrived) {
    if (t - at > GLOW_MS || reduceMotion.matches) arrived.delete(id); else ages.set(id, t - at);
  }
  return ages;
}
function markArrived(id) {
  if (reduceMotion.matches) return;
  arrived.set(id, performance.now());
}

/** The legend: the families actually drawn, then the marks. */
function renderLegend(tagged) {
  const families = [...new Set(tagged.filter((r) => mapDrawn?.drawn.has(r.id)).map((r) => r.map.family).filter(Boolean))];
  const legend = $('#map-legend');
  legend.innerHTML = families.map((f) => `<span class="lg" data-f="${esc(f)}"><i></i>${esc(label(f))}</span>`).join('') +
    '<span class="lg mark">× 震源</span><span class="lg mark">● 台風（実況）○ 予報</span><span class="lg mark">▲ 火山</span>' +
    '<span class="lg mark">⬭ 対象範囲</span><span class="lg cleared"><i></i>取消・解除</span><span class="lg approx"><i></i>区域の一部を省略</span>';
  for (const sp of legend.querySelectorAll('[data-f]')) sp.style.setProperty('--c', mapColor(sp.dataset.f));
}

/** The notes under the map, from what was actually drawn. */
function renderMapNote() {
  const st = $('#map-state');
  st.hidden = mapState === 'ready' && !mapDrawn?.failed.length;
  if (mapState === 'error' || mapDrawn?.failed.length) {
    const failed = mapDrawn?.failed || [];
    const what = [failed.some((f) => f.startsWith('city/')) && '市町村', failed.includes('flood.json') && '洪水予報河川']
      .filter(Boolean).join('と') || '一部の区域';
    st.innerHTML = `${mapState === 'error' ? '地図のデータを読み込めませんでした。' : `${esc(what)}の形を読み込めませんでした（その区域は描いていません）。`}` +
      '<button type="button" class="btn map-retry">再試行</button>';
  } else {
    st.textContent = '地図を読み込み中…';
  }
  const tagged = mapShown.filter((r) => r.map);
  renderLegend(tagged);
  const old = mapShown.length - tagged.length;
  const drawn = mapDrawn ? tagged.filter((r) => mapDrawn.drawn.has(r.id)).length : 0;
  const notes = [`${periodText()}の対象 ${mapShown.length}件のうち、地図に描いたもの ${drawn}件（上の絞り込みを反映）`];
  if (old) notes.push(`地図用のタグがない以前の投稿 ${old}件は下の一覧にだけ出ます`);
  if (mapDrawn && tagged.length > drawn) {
    notes.push(`形や位置を描けない通報 ${tagged.length - drawn}件（南海トラフ・北西太平洋の津波・地図の範囲外など）は一覧で`);
  }
  const truncated = tagged.filter((r) => r.map.truncated).length;
  if (truncated) notes.push(`区域の一部を省略した投稿 ${truncated}件は残った区域だけを描きます（府県だけなら破線）`);
  $('#map-note').textContent = notes.join('。') + '。';
}

function renderMapSide(selection) {
  const side = $('#map-side');
  keepFocus(side, 'key', () => {
    if (!selection) {
      // Every area and mark drawn, as buttons: the keyboard's way to choose one.
      const choices = mapDrawn?.choices || [];
      side.innerHTML = `<p class="map-hint">地図の区域・印、または下の一覧から選ぶと、その通報が出ます。</p>` +
        (choices.length ? `<ul class="map-choices" aria-label="地図に描いた区域と印">${choices.map((c) =>
          `<li><button type="button" data-key="${esc(c.key)}" data-f="${esc(c.family)}"><i></i><span>${esc(c.name)}</span><b>${c.count}件</b></button></li>`).join('')}</ul>`
          : '<p class="muted">この期間に地図に描ける通報はありません。</p>');
      return;
    }
    const { key, title, items } = selection;
    mapLastChoice = key;   // chosen on the map or from the list
    side.innerHTML = `<div class="map-side-head"><b>${esc(title || label(items[0].record.map.family))}</b><span class="muted">${items.length}件</span>
        <button type="button" class="map-close" data-key="close" aria-label="選択を解除して一覧に戻る">✕</button></div>
      <ul class="map-items">${items.map(({ record: r, area }) => {
        const flags = r.map.flags.map((f) => FLAG_LABEL[f]).filter(Boolean);
        const level = area ? levelText(r.map.type, area.system, area.level) : '';
        const via = area?.via ? `広域 ${area.via} として` : '';
        return `<li><button type="button" data-key="id:${esc(r.id)}" data-id="${esc(r.id)}" data-f="${esc(r.map.family || r.type)}"><i></i><span class="when">${jst.format(r.created_at * 1000)}</span>
          <span class="t">${esc(r.title)}</span><span class="sub">${esc([label(r.map.family || r.type), level, via, ...flags, r.map.truncated ? '区域の一部を省略' : ''].filter(Boolean).join('・'))}</span></button></li>`;
      }).join('')}</ul>`;
  });
  for (const b of side.querySelectorAll('[data-f]')) b.style.setProperty('--c', mapColor(b.dataset.f));
}

$('#map-side').addEventListener('click', (ev) => {
  const b = ev.target.closest('button');
  if (!b) return;
  if (b.dataset.key) pendingArea = null;   // the user chose: the URL's area no longer waits
  if (b.classList.contains('map-close')) {
    // Back to the list: focus the item chosen before, or the first one if it is gone.
    const last = mapLastChoice;
    reportMap.select(null);
    const again = [...$('#map-side').querySelectorAll('.map-choices [data-key]')].find((x) => x.dataset.key === last);
    (again || $('#map-side .map-choices button') || $('#map-side button'))?.focus();
    return;
  }
  if (b.dataset.id) { openDetail(b.dataset.id); return; }
  if (b.dataset.key) { mapLastChoice = b.dataset.key; reportMap.select(b.dataset.key); $('#map-side .map-close')?.focus(); }
});
$('#map-state').addEventListener('click', (ev) => {
  if (ev.target.closest('.map-retry')) reportMap.retry();
});
document.querySelectorAll('[data-zoom]').forEach((b) => b.addEventListener('click', () => {
  const z = b.dataset.zoom;
  if (z === 'reset') reportMap.reset(); else reportMap.zoom(z === 'in' ? 0.6 : 1 / 0.6);
}));
// The map data is read when the map comes into view, so the rest of the page is not slowed down.
new IntersectionObserver((entries, observer) => {
  if (entries.some((e) => e.isIntersecting)) { observer.disconnect(); reportMap.start().catch(() => {}); }
}, { rootMargin: '200px' }).observe($('#map-panel'));

// Clicking or pressing keys on the map itself means the URL's area no longer waits to be chosen
// (capture: before js/map.js handles the event and reports the selection).
for (const type of ['click', 'keydown']) $('#map').addEventListener(type, () => { pendingArea = null; }, true);

// ---- period and time-lapse ---------------------------------------------------
const fromInput = $('#period-from');
const toInput = $('#period-to');
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');

/** The slider's left end: 72 hours back, or further to the oldest post loaded. */
const periodMin = () => sliderMin(now(), state.oldest);

function whenText(t) {
  return Number.isFinite(t) ? jst.format(t * 1000) : '';
}

/** The period in words, for the notes and the list's count. */
function periodText() {
  const p = state.period;
  if (p.kind === 'all') return '読み込んだ全期間';
  if (p.kind === 'last') {
    const h = p.seconds / 3600;
    return `直近${Number.isInteger(h) ? `${h}時間` : `${Math.round(p.seconds / 60)}分`}`;
  }
  return `${whenText(p.from)}〜${whenText(p.to)}`;
}

/** The slider, the preset buttons and the label, from the state. */
function renderPeriod() {
  const t = now();
  const min = periodMin();
  const th = thumbs(state.period, t, min);
  for (const input of [fromInput, toInput]) input.min = String(min);
  fromInput.value = String(th.from);
  toInput.value = String(th.to);
  // Each thumb reads out the period's own time (seconds before now are not useful to hear),
  // and both say how far they can move.
  const e = ends(state.period, t);
  fromInput.setAttribute('aria-valuetext', e.from === null
    ? `読み込んだ最も古い通報から（${jstMinute.format((t + min) * 1000)}）` : `${jstMinute.format(e.from * 1000)}から`);
  toInput.setAttribute('aria-valuetext', e.to === null ? 'いままで' : `${jstMinute.format(e.to * 1000)}まで`);
  $('#period-range').textContent = `つまみは${jstMinute.format((t + min) * 1000)}からいままで、10分ごとに動きます` +
    '（Page Up・Page Down で1時間）。始まりは終わりより前に、左端は読み込んだすべて、右端はいまです。';
  // The thumb near the right end goes on top, so the start can still be dragged when both are there.
  fromInput.classList.toggle('front', th.from > min / 2);
  const span = -min;
  const fill = $('#range2-fill');
  fill.style.setProperty('--a', `${((th.from - min) / span) * 100}%`);
  fill.style.setProperty('--b', `${((th.to - min) / span) * 100}%`);
  const pressed = presetOf(state.period);
  document.querySelectorAll('[data-preset]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.preset) === String(pressed)));
  renderPlay();
}

/** The label under the slider: the period, or where the time-lapse is. */
function periodLabel() {
  const play = state.play;
  if (play) {
    const done = play.at >= play.plan.end;
    return `${done ? '再生終了' : play.running ? '再生中' : '一時停止'} ${jst.format(Math.floor(play.at) * 1000)}` +
      `（${play.count}/${play.plan.posts.length}件）${done ? '・■ 停止でいまの表示に戻ります' : ''}`;
  }
  const t = now();
  const e = ends(state.period, t);
  if (e.to !== null) return periodText();
  return `${periodText()}（${whenText(e.from ?? t + periodMin())}〜いま）`;
}

function renderPlay() {
  const play = state.play;
  $('#period-label').textContent = periodLabel();
  const btn = $('#play');
  const done = play && play.at >= play.plan.end;
  btn.textContent = play?.running ? '❚❚ 一時停止' : done ? '▶ もう一度' : play ? '▶ 続きから' : '▶ 再生';
  btn.setAttribute('aria-label', play?.running ? 'タイムラプスを一時停止' : done ? 'タイムラプスを最初から再生'
    : play ? 'タイムラプスを続きから再生' : '選んだ期間をタイムラプスで再生');
  $('#play-stop').disabled = !play;
  // The play head on the slider's track.
  const head = $('#range2-head');
  head.hidden = !play;
  if (play) {
    const min = periodMin();
    head.style.setProperty('--p', `${Math.min(100, Math.max(0, ((play.at - now() - min) / -min) * 100))}%`);
  }
  // Before a play, the rate it would start with.
  const rate = play?.rate ?? playRate ?? defaultRate(planNow());
  document.querySelectorAll('[data-rate]').forEach((b) => b.setAttribute('aria-pressed', String(Number(b.dataset.rate) === rate)));
  renderClock();
}

/** Text only when it changes: the clock is looked at 10 times a second. */
function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

/**
 * The large date and time over the map while a time-lapse plays or is paused, with the count, the rate
 * and the post that appeared last. For the eyes only (aria-hidden): #play-status and the slider's
 * label say where the play is.
 */
function renderClock() {
  const play = state.play;
  $('#play-clock').hidden = !play;
  if (!play) return;
  const at = Math.floor(play.at) * 1000;
  setText($('#clock-time'), `${jstDate.format(at)} ${jstTime.format(at)}`);
  setText($('#clock-sub'), `${play.count}/${play.plan.posts.length}件・${$(`[data-rate="${play.rate}"]`).textContent}`);
  const r = playingPost();
  const more = play.batch > 1 ? `（ほか${play.batch - 1}件）` : '';
  setText($('#clock-latest'), r ? `${label(r.type)}${r.training ? '（訓練・試験）' : ''} ${r.title}` : '');
  setText($('#clock-more'), r ? more : '');
}

function setPeriod(period) {
  stopPlay({ quiet: true });
  state.period = period;
  state.shown = PAGE;
  saveUrl();
  render();
  coverPeriod();
}

/**
 * A period reaching before the posts loaded (from a link, or the slider after reading older pages)
 * makes the page read older pages until it is covered, the relay has no more, or a bound is hit.
 */
let covering = null;
let coverAgain = false;
async function coverPeriod() {
  if (state.history !== 'done') return;
  // One at a time; a period chosen meanwhile is looked at again when this one ends.
  if (covering) { coverAgain = true; return; }
  covering = cover({
    need: () => Math.max(resolve(state.period, now()).from, now() - REACH),
    loaded: () => ({ oldest: state.oldest, exhausted: state.exhausted, error: state.olderError }),
    busy: () => olderRun,
    load: () => loadOlder(RELAY_MAX_LIMIT),
    pages: COVER_PAGES,
  });
  try { await covering; } finally { covering = null; }
  if (coverAgain) { coverAgain = false; coverPeriod(); }
}

document.querySelectorAll('[data-preset]').forEach((b) => b.addEventListener('click', () => {
  setPeriod(preset(b.dataset.preset === 'all' ? 'all' : Number(b.dataset.preset)));
}));
for (const [input, which] of [[fromInput, 'from'], [toInput, 'to']]) {
  input.addEventListener('input', () => {
    const t = now();
    const min = periodMin();
    setPeriod(moveThumb(thumbs(state.period, t, min), which, Number(input.value), min, t));
    // Keep the moved thumb where the rule allows (it cannot pass the other one).
    input.value = String(thumbs(state.period, t, min)[which]);
  });
  input.addEventListener('keydown', (ev) => {
    // Page Up / Page Down move an hour (the arrow keys move one step of 10 minutes).
    const delta = { PageUp: 3600, PageDown: -3600 }[ev.key];
    if (!delta) return;
    ev.preventDefault();
    const t = now();
    const min = periodMin();
    const th = thumbs(state.period, t, min);
    setPeriod(moveThumb(th, which, th[which] + delta, min, t));
  });
}

// The time-lapse plays the chosen period: posts appear on the map and in the list in time order.
let playRate = null;           // the rate the user chose (kept while the page is open); null: the default
let playTimer = null;
let playLast = 0;
const PLAY_TICK_MS = 100;        // the play head moves 10 times a second; the page redraws only when a post appears
const PLAY_DRAWS_PER_SECOND = 4;
let playDrawn = 0;
// With reduced motion the play head still moves (the user started it), but only once a second.
const tickDelay = () => (reduceMotion.matches ? 1000 : PLAY_TICK_MS);

/** What a time-lapse started now would play. */
const planNow = () => playPlan([...state.events.values()].filter((r) => matches(r, { ignoreBucket: true, ignorePeriod: true })),
  state.period, now());

// A one-line hint on the first play, once per browser; every time where nothing can be stored.
const HINT_KEY = 'shirasu-play-hint';
function showPlayHint() {
  try {
    if (localStorage.getItem(HINT_KEY)) return;
    localStorage.setItem(HINT_KEY, '1');
  } catch { /* cannot remember: show it */ }
  $('#play-hint').hidden = false;
}
$('#play-hint-close').addEventListener('click', () => { $('#play-hint').hidden = true; $('#play').focus(); });

function startPlay() {
  if (state.play) { resumePlay(); return; }
  const plan = planNow();
  if (!plan.posts.length) { $('#play-status').textContent = 'この期間に再生できる通報はありません。'; toast('この期間の通報はありません'); return; }
  state.play = { plan, at: plan.start, rate: playRate ?? defaultRate(plan), running: false, count: 0, batch: 0, shown: new Set() };
  showPlayHint();
  $('#play-status').textContent = `${plan.posts.length}件の通報をタイムラプスで再生します。`;
  resumePlay();
  render();
}

function resumePlay() {
  const play = state.play;
  if (!play || play.running) return;
  if (play.at >= play.plan.end) { play.at = play.plan.start; play.count = 0; play.batch = 0; play.shown.clear(); render(); }
  play.running = true;
  playLast = performance.now();
  clearTimeout(playTimer);
  playTimer = setTimeout(tickPlay, tickDelay());
  renderPlay();
}

function pausePlay() {
  const play = state.play;
  if (!play?.running) return;
  play.running = false;
  clearTimeout(playTimer);
  renderPlay();
}

function stopPlay({ quiet = false, why = '' } = {}) {
  if (!state.play) return;
  clearTimeout(playTimer);
  state.play = null;
  $('#play-hint').hidden = true;
  renderClock();
  if (!quiet) {
    $('#play-status').textContent = `${why}タイムラプスを止めました。期間の全部を表示しています。`;
    // The buttons answer at once; the list and the map are drawn again after that frame.
    renderPlay();
    requestAnimationFrame(() => setTimeout(render));
  }
}
/** Changing what is shown ends a time-lapse: it played the posts the old filters picked. */
const filtersChanged = () => { barsCache = null; stopPlay({ why: '絞り込みが変わったので' }); };

function tickPlay() {
  const play = state.play;
  if (!play?.running) return;
  const t = performance.now();
  const ms = Math.min(1000, t - playLast);
  playLast = t;
  play.at = advance(play.plan, play.at, ms, play.rate);
  const count = shownBy(play.plan, play.at);
  // Posts that appear close together are drawn together: at most PLAY_DRAWS_PER_SECOND redraws.
  if (count !== play.count && (t - playDrawn >= 1000 / PLAY_DRAWS_PER_SECOND || play.at >= play.plan.end)) {
    for (const r of play.plan.posts.slice(play.count, count)) {
      play.shown.add(r.id);
      // No slide-in or glow with reduced motion.
      if (!reduceMotion.matches) { freshIds.add(r.id); markArrived(r.id); }
    }
    play.batch = count - play.count;
    play.count = count;
    playDrawn = t;
    render();
  } else {
    renderPlay();
  }
  if (play.at >= play.plan.end) {
    play.running = false;
    $('#play-status').textContent = `再生が終わりました（${play.plan.posts.length}件）。`;
    renderPlay();
    return;
  }
  playTimer = setTimeout(tickPlay, tickDelay());
}

$('#play').addEventListener('click', () => (state.play?.running ? pausePlay() : startPlay()));
$('#play-stop').addEventListener('click', () => { stopPlay(); $('#play').focus(); });
document.querySelectorAll('[data-rate]').forEach((b) => b.addEventListener('click', () => {
  playRate = Number(b.dataset.rate);
  if (state.play) state.play.rate = playRate;
  renderPlay();
}));
// A hidden tab does not play: pause, and let the user continue when they come back.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) pausePlay();
  // The night sky (style.css) stops while the tab is hidden.
  document.documentElement.classList.toggle('tab-hidden', document.hidden);
});

// ---- "最新の受信通報": the newest post, large ----------------------------------
// It says where it comes from (this unofficial bot's receiver), and the local sample says it is one.
function renderNow() {
  const el = $('#now');
  const r = sorted()[0];
  el.hidden = !r;
  if (!r) return;
  const cancel = isCleared(r);
  const when = `${jst.format(r.created_at * 1000)}・${ago(r.created_at)}`;
  const sample = SAMPLE_MAP ? '見本（署名なしの手元のデータ）・' : '';
  const aria = `${sample}しらすが受信した最新の通報（非公式）: ${label(r.type)}${r.training ? '（訓練・試験）' : ''}` +
    `${cancel ? '（取消・解除）' : ''} ${r.title}、${ago(r.created_at)}。詳細を開く`;
  const only = channelOnly(r);
  if (el.dataset.id === r.id && el.dataset.only === String(only)) {
    // The same post: only the time moves on (the button stays, and so does its focus).
    el.querySelector('.time').textContent = when;
    el.querySelector('button').setAttribute('aria-label', aria);
    return;
  }
  // Not while the history is still filling in, nor when only the mark changes.
  const isNew = Boolean(el.dataset.id) && el.dataset.id !== r.id && state.history === 'done';
  const hadFocus = el.contains(document.activeElement);
  el.dataset.id = r.id;
  el.dataset.only = String(only);
  el.className = `now${r.training ? ' training' : ''}${cancel ? ' cancel' : ''}${isNew ? ' new' : ''}`;
  el.style.setProperty('--c', typeColor(r.type));
  const flags = [
    SAMPLE_MAP && '<span class="tag-sample">見本・署名なし</span>',
    r.training && '<span class="tag-train">訓練・試験</span>',
    cancel && '<span class="tag-cancel">取消・解除</span>',
    only && TAG_ONLY,
  ].filter(Boolean).join('');
  el.innerHTML = `<button type="button" class="now-btn" data-id="${esc(r.id)}">
      <span class="now-head"><span class="now-label">最新の受信通報</span><span class="now-source">しらす（非公式）</span>
        <span class="type">${esc(label(r.type))}</span>${flags}
        <time class="time" datetime="${new Date(r.created_at * 1000).toISOString()}">${when}</time></span>
      <span class="now-title">${esc(r.title)}</span>
      ${r.snippet ? `<span class="now-snippet">${esc(r.snippet)}</span>` : ''}
    </button>`;
  const button = el.querySelector('button');
  button.setAttribute('aria-label', aria);
  // A newer post replaced the one in focus: the focus moves to the new button rather than being lost.
  if (hadFocus) button.focus({ preventScroll: true });
}
$('#now').addEventListener('click', (ev) => { const b = ev.target.closest('[data-id]'); if (b) openDetail(b.dataset.id); });

// ---- statistics ---------------------------------------------------------------
const WEEKDAYS = ['月', '火', '水', '木', '金', '土', '日'];
let statsKey = '';

function countCard(title, c, cov) {
  const why = cov.since === null ? '履歴をまだ読み終えていない（応答待ち・失敗を含む）ので、受け取った分だけです。'
    : !Number.isFinite(cov.since) || cov.since <= c.from
      ? 'リレーの上限で読み切れなかった秒や、リレーとの接続が切れていた間があるので、少ないかもしれません。'
      : `${jst.format(cov.since * 1000)}より前は読み込んでいないので、その分は入っていません。`;
  const max = Math.max(1, ...c.types.map((x) => x.count));
  const rows = c.types.map(({ type, count }) =>
    `<li data-t="${esc(type)}"><span class="k">${esc(label(type))}</span><span class="bar"><i data-w="${Math.round((count / max) * 100)}"></i></span><b>${count}</b></li>`).join('');
  const partial = c.covered ? '' : `<p class="fine stats-partial">${esc(why)}</p>`;
  return `<h3 class="stats-title">${esc(title)} <span class="muted">${c.total}件${c.training ? `（うち訓練・試験 ${c.training}件）` : ''}</span></h3>
    ${c.total ? `<ul class="stats-types">${rows}</ul>` : '<p class="muted">通報はありません。</p>'}${partial}`;
}

function renderStats() {
  const t = now();
  const cov = coverage({
    history: state.history, oldest: state.oldest, windowStart: t - HOURS * 3600,
    truncated: state.truncated, exhausted: state.exhausted, skipped: state.skipped,
    missed: missedSpans(),
  });
  // Posts dated after this device's clock are left out until their time comes: count them in the key.
  const records = sorted();
  let ahead = 0;
  while (ahead < records.length && records[ahead].created_at > t) ahead += 1;
  // Rebuild only when the numbers can have changed: the posts, what is loaded, or the day.
  const key = [feed.version, ahead, state.history, cov.since, cov.gaps.map((g) => `${g.from}-${g.to}`).join(','), dayStart(t)].join(':');
  if (key === statsKey) return;
  statsKey = key;
  const today = countSince(records, dayStart(t), { order: TYPES, now: t, coverage: cov });
  const week = countSince(records, weekStart(t), { order: TYPES, now: t, coverage: cov });
  $('#stats-today').innerHTML = countCard('今日', today, cov);
  $('#stats-week').innerHTML = countCard('今週（月曜から）', week, cov);
  for (const li of document.querySelectorAll('.stats-types li')) {
    li.style.setProperty('--c', typeColor(li.dataset.t));
    const bar = li.querySelector('i');
    bar.style.setProperty('width', `${bar.dataset.w}%`);
  }
  const range = cov.since === null ? null : Number.isFinite(cov.since) ? `${jstMinute.format(cov.since * 1000)}以降` : 'ボットの投稿すべて';
  const span = (g) => (g.to === Infinity ? `${jstMinute.format(g.from * 1000)}から（リレーとの接続が切れています）`
    : g.from === g.to ? `${jstFull.format(g.from * 1000)}の1秒` : `${jstMinute.format(g.from * 1000)}〜${jstMinute.format(g.to * 1000)}`);
  const gaps = cov.gaps.length ? `。ただし ${cov.gaps.map(span).join('、')} は一部未取得の可能性があります` : '';
  $('#stats-scope').textContent = state.history === 'loading' ? '履歴を読み込み中です。いまは受け取った分だけを数えています。'
    : range === null ? `リレーから履歴を読み終えていません（${HISTORY_ERROR[state.history] || ''}）。受け取った分だけを数えています。`
      : `このページが読み込めた範囲（${range}${gaps}）の通報を、絞り込みに関係なく日本時間で数えています。` +
        '「さらに読み込む」で古い投稿を読むと、その分も入ります。';
  const since = Number.isFinite(cov.since) ? cov.since : Math.min(state.oldest, t - HOURS * 3600);
  const cal = calendar(records, { now: t, since, coverage: cov });
  const STATE_TEXT = { missing: '読み込んでいません', future: '', partial: '（一部）', full: '' };
  const caption = range === null ? '履歴を読み終えていないので受け取った分だけ' : `${range}を読み込み済み`;
  $('#heat').innerHTML = `<table class="heat"><caption class="sr">日ごとの通報の件数（${esc(caption)}）</caption>
    <thead><tr>${WEEKDAYS.map((d) => `<th scope="col">${d}</th>`).join('')}</tr></thead>
    <tbody>${cal.weeks.map((week) => `<tr>${week.map((d) => {
      const date = jstDate.format(d.start * 1000);
      const text = d.state === 'future' ? '' : d.state === 'missing' ? `${date}: ${STATE_TEXT.missing}` : `${date}: ${d.count}件${STATE_TEXT[d.state]}`;
      const day = Number(d.key.slice(8));
      return `<td class="${d.state} l${d.level}"${text ? ` title="${esc(text)}"` : ''}><span class="sr">${esc(text)}</span><span aria-hidden="true">${d.state === 'future' ? '' : day}</span></td>`;
    }).join('')}</tr>`).join('')}</tbody></table>`;
}

// ---- one report: the detail dialog and its permanent page ----------------------
/** The links and copy buttons of a report, for the dialog and the permanent page. */
function reportLinks(r) {
  const ne = neventOf(r);
  const page = `${location.origin}${location.pathname}?e=${ne}`;
  return `<a class="btn" data-act="web" href="${WEB}/${ne}" target="_blank" rel="noopener noreferrer">Nostr で開く</a>
    <a class="btn" data-act="app" href="nostr:${ne}">アプリで開く</a>
    <a class="btn" data-act="njump" href="https://njump.me/${ne}" target="_blank" rel="noopener noreferrer">njump で開く</a>
    <button class="btn" type="button" data-act="body" data-copy="${esc(r.body)}">本文をコピー</button>
    ${r.nmea.length ? `<button class="btn" type="button" data-act="nmea" data-copy="${esc(r.nmea.join('\n'))}">NMEA をコピー</button>` : ''}
    <button class="btn ghost" type="button" data-act="link" data-copy="${esc(page)}">このページのリンクをコピー</button>`;
}

const reportImage = (r) =>
  // r.image is already limited to https URLs of the image service (model.safeImage).
  (r.image ? `<a class="detail-img" data-act="image" href="${esc(r.image)}" target="_blank" rel="noopener noreferrer"><img src="${esc(r.image)}" alt="${esc(r.alt)}"></a>` : '');
const reportNmea = (r) =>
  (r.nmea.length ? `<details class="nmea"><summary data-act="telegrams">受信した電文（NMEA ${r.nmea.length}件）</summary>${r.nmea.map(esc).join('<br>')}</details>` : '');
const reportFlags = (r, only) => `<span class="type">${esc(label(r.type))}</span>${r.training ? '<span class="tag-train">訓練・試験</span>' : ''}` +
  `${isCleared(r) ? '<span class="tag-cancel">取消・解除</span>' : ''}${only ? TAG_ONLY : ''}`;

function openDetail(id) {
  const r = state.events.get(id);
  if (!r) return;
  const d = $('#detail');
  d.style.setProperty('--c', typeColor(r.type));
  // A redraw of an open dialog (a post took its copy's place) keeps the focus on the same control.
  keepFocus($('#detail-body'), 'act', () => { $('#detail-body').innerHTML = `
    ${reportImage(r)}
    <div class="detail-main">
      <div class="meta">${reportFlags(r, channelOnly(r))}
        <span class="time at">投稿 ${esc(jstFull.format(r.created_at * 1000))}（${ago(r.created_at)}）</span></div>
      <h3 id="detail-title">${esc(r.title)}</h3>
      ${r.rest ? `<pre>${esc(r.rest)}</pre>` : ''}
      ${reportNmea(r)}
      <div class="detail-actions">
        <a class="btn primary" id="detail-page" data-act="page" href="${esc(permalinkUrl(neventOf(r)))}">この通報のページ</a>
        ${reportLinks(r)}
      </div>
    </div>`; });
  detailId = r.id;
  history.replaceState(null, '', permalinkUrl(neventOf(r)));
  if (!d.open) d.showModal();
}
/** Put the list's URL back once the dialog's report is left. */
function leaveDetail() {
  if (!detailId) return;
  detailId = null;
  history.replaceState(null, '', listUrl());
}
$('#detail').addEventListener('close', () => { if (!$('#detail').open) leaveDetail(); });
$('#detail').addEventListener('click', (ev) => {
  if (ev.target === ev.currentTarget) ev.currentTarget.close();   // click on backdrop
  const c = ev.target.closest('[data-copy]');
  if (c) copy(c.dataset.copy, 'コピーしました');
  const page = ev.target.closest('#detail-page');
  // A plain click stays in this page (the report is loaded); a new tab or window works as a link.
  if (page && !ev.metaKey && !ev.ctrlKey && !ev.shiftKey && ev.button === 0) {
    ev.preventDefault();
    const value = neventOf(state.events.get(detailId) || feed.posts.get(detailId));
    leaveDetail();
    ev.currentTarget.close();
    history.pushState(null, '', permalinkUrl(value));
    focusTitle = true;   // the dialog's focus was on a card that is now hidden
    route();
  }
});

// The area names come from the map data; what cannot be read is shown as codes.
let areaData = null;
async function loadNames(map) {
  const fetchJson = async (file) => {
    const res = await fetch(`map/${file}`);
    if (!res.ok) throw new Error(`${file}: ${res.status}`);
    return res.json();
  };
  const layers = new Map();   // `${system}:${code}` -> name
  const add = (topology, system) => {
    for (const f of features(topology)) {
      const s = system || Object.keys(LAYER).find((k) => LAYER[k] === f.object);
      if (f.code) layers.set(`${s}:${f.code}`, f.name);
    }
  };
  areaData ??= Promise.all(['base', 'marine', 'tsunami', 'groups', 'volcano'].map((n) => fetchJson(`${n}.json`)));
  let groups = {};
  try {
    const [base, marine, tsunami, g, volcanoes] = await areaData;
    groups = g;
    add(base);
    add(marine, 'marine');
    add(tsunami, 'tsunami');
    for (const [code, v] of Object.entries(volcanoes)) layers.set(`volcano:${code}`, v[2]);
    const areas = drawnAreas(map.areas, groups);
    const files = [...new Set(areas.filter((a) => a.system === 'city').map((a) => `city/${cityFile(a.code)}.json`))];
    if (areas.some((a) => a.system === 'flood')) files.push('flood.json');
    const more = await Promise.allSettled(files.map(fetchJson));
    more.forEach((r, i) => { if (r.status === 'fulfilled') add(r.value, files[i] === 'flood.json' ? 'flood' : 'city'); });
  } catch {
    areaData = null;   // read again next time
  }
  return areaNames(map, groups, (system, code) => layers.get(`${system}:${code}`) || null);
}

const PERMALINK_ERROR = {
  link: 'リンクを読み取れません。通報の ID（nevent・note・64桁の16進）を確かめてください。',
  author: 'このリンクは、しらすの投稿ではありません。',
  missing: 'この通報は見つかりません。リレーに残っていないか、しらすの投稿ではありません。',
  signature: '署名を確認できないため、表示しません。',
  closed: 'リレーが読み込みを断りました。しばらくしてから再試行してください。',
  timeout: 'リレーから応答がありません。しばらくしてから再試行してください。',
};
const LIST_TITLE = document.title;
let permaSeq = 0;
let permaRecord = null;
let focusTitle = false;   // move the focus to the report's title once it is shown

function permalinkShell(body) {
  $('#permalink-body').innerHTML = body;
}

/** Show the report `value` names. It stays the one in the link, even if a copy or its post replaces it in the list. */
async function openPermalink(value) {
  const seq = ++permaSeq;
  permaRecord = null;
  document.title = LIST_TITLE;
  const target = parseTarget(value);
  const fail = (state) => {
    permalinkShell(`<p class="perma-state" data-state="${state}" role="alert">${esc(PERMALINK_ERROR[state])}</p>` +
      (state === 'timeout' || state === 'closed' ? '<button class="btn" type="button" id="permalink-retry">再試行</button>' : ''));
  };
  if (target.error) { focusTitle = false; fail(target.error); return; }
  permalinkShell('<p class="perma-state muted" data-state="loading" role="status">通報を読み込み中…</p>');
  // The sample loads at once, so a sample post is found among the loaded ones.
  await sampleLoaded;
  const result = await loadPost(target.id, {
    known: feed.posts.get(target.id), fetch: (filters) => relay.fetch(filters), verify, parse,
  });
  if (seq !== permaSeq) return;
  if (result.state !== 'ok') { focusTitle = false; fail(result.state); return; }
  renderPermalink(result.record);
}

function renderPermalink(r) {
  permaRecord = r;
  // The mark only for a post the list also holds as it is (a fetched one may have a kind 1 unread).
  const only = state.events.get(r.id) === r && channelOnly(r);
  permalinkShell(`
    <article class="perma">
      ${reportImage(r)}
      <div class="detail-main">
        <div class="meta">${reportFlags(r, only)}</div>
        <h2 id="permalink-title" tabindex="-1">${esc(r.title)}</h2>
        <p class="perma-time muted">投稿 <time datetime="${new Date(r.created_at * 1000).toISOString()}">${esc(jstFull.format(r.created_at * 1000))}</time>
          （<span id="permalink-ago">${ago(r.created_at)}</span>）</p>
        ${r.rest ? `<pre>${esc(r.rest)}</pre>` : ''}
        <div class="perma-areas" id="permalink-areas" hidden><h3>区域</h3><ul></ul></div>
        ${reportNmea(r)}
        <div class="detail-actions">${reportLinks(r)}</div>
      </div>
    </article>`);
  // Colors go through CSSOM (CSP); on the article, which sets its own default.
  $('#permalink-body .perma').style.setProperty('--c', typeColor(r.type));
  document.title = `${r.title} | しらす`;
  if (focusTitle) { focusTitle = false; $('#permalink-title').focus({ preventScroll: true }); }
  if (r.map && (r.map.areas.length || r.map.volcanoes.length)) {
    loadNames(r.map).then((names) => {
      if (permaRecord !== r || !names.length) return;
      $('#permalink-areas ul').innerHTML = names.map((n) => `<li>${esc(n)}</li>`).join('');
      $('#permalink-areas').hidden = false;
    });
  }
}

function renderPermalinkTime() {
  const el = $('#permalink-ago');
  if (el && permaRecord) el.textContent = ago(permaRecord.created_at);
}

$('#permalink').addEventListener('click', (ev) => {
  const c = ev.target.closest('[data-copy]');
  if (c) copy(c.dataset.copy, 'コピーしました');
  if (ev.target.closest('#permalink-retry')) openPermalink(permaValue);
});

/** The list or a permanent page, as the URL says. */
function route() {
  permaValue = new URLSearchParams(location.search).get('e');
  const single = permaValue !== null;
  for (const section of document.querySelectorAll('[data-list]')) section.hidden = single;
  $('#permalink').hidden = !single;
  $('.skip').setAttribute('href', single ? '#permalink' : '#reports');
  if (single) {
    pausePlay();
    window.scrollTo(0, 0);
    openPermalink(permaValue);
  } else {
    permaSeq += 1;
    permaRecord = null;
    focusTitle = false;
    document.title = LIST_TITLE;
    $('#permalink-body').replaceChildren();
    startList();
    render();
  }
}
/** Leave the permanent page for the list, then go to the section `hash` names. */
function showList(hash = '') {
  history.pushState(null, '', listUrl() + hash);
  route();
  if (hash) document.querySelector(hash)?.scrollIntoView();
}
window.addEventListener('popstate', () => {
  if (detailId) { detailId = null; $('#detail').close(); }
  // A link to a section of the page (#licenses) also fires popstate: nothing to route then.
  if (new URLSearchParams(location.search).get('e') !== permaValue) route();
});
// Links to the list's sections (and "← 最近の通報へ") on a permanent page leave it.
document.addEventListener('click', (ev) => {
  if (permaValue === null || ev.defaultPrevented || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button !== 0) return;
  const a = ev.target.closest('a');
  const href = a?.getAttribute('href');
  if (a?.id === 'permalink-back') { ev.preventDefault(); showList(); return; }
  if (!href?.startsWith('#') || href === '#licenses' || href === '#permalink' || href.startsWith('#lic-')) return;
  ev.preventDefault();
  showList(href === '#' ? '' : href);
});

// ---- loading from the relay -------------------------------------------------
const verify = createVerifier();
let liveNote = '';
const LIVE_TEXT = { connecting: '接続中…', live: `${RELAY.replace('wss://', '')} からライブ受信中`, error: '再接続しています…' };
let relayState = 'connecting';
function renderLive() {
  const el = $('#live');
  el.dataset.state = liveNote ? 'error' : relayState;
  el.lastElementChild.textContent = liveNote || LIVE_TEXT[relayState];
}
const relay = new Relay(RELAY, { onState(s) { relayState = s; renderLive(); } });

// Only a verified post claims its id (js/feed.js), so an invalid copy cannot hide the real one.
const feed = new Feed({
  verify,
  // Every bot event of the kinds read is checked, so paging moves on even past a page of copies;
  // only the posts are shown (js/model.js isPost).
  accept: (e) => wellFormed(e) && isRead(e),
  show: (e) => isPost(e),
  parse,
});
state.events = feed.events;

/** Verify and add one post; resolves true if it was new and valid. */
async function ingest(e, { live = false } = {}) {
  const before = feed.rejected;
  const r = await feed.add(e);
  if (feed.rejected !== before) render();
  // What was read reaches as far as any verified event, shown or not.
  const at = feed.verifiedAt(e?.id);
  if (at === e?.created_at) {
    state.oldest = Math.min(state.oldest, at);
    state.newest = Math.max(state.newest, at);
  }
  if (!r) { followCopy(e?.id); return false; }
  if (r.replaced) adopt(r.replaced, r);
  else if (live) { freshIds.add(r.id); markArrived(r.id); toast(`新しい通報: ${label(r.type)}`); }
  render();
  return true;
}

/** A copy that is not listed: a shared link naming it (area=post:<id>) means the post shown for it. */
function followCopy(id) {
  const shown = feed.shownFor(id);
  if (!shown || shown === id || pendingArea !== `post:${id}`) return;
  state.area = pendingArea = `post:${shown}`;
  // Drawn already: nothing redraws for a copy, so it is chosen now.
  if (mapDrawn?.choices.some((c) => c.key === pendingArea)) {
    pendingArea = null;
    reportMap.select(state.area, { keep: true });
  }
  saveUrl();
}

/** A post took the place of its copy: everything that holds the old id follows, so nothing shows twice. */
function adopt(old, r) {
  if (freshIds.delete(old)) freshIds.add(r.id);
  if (arrived.has(old)) { arrived.set(r.id, arrived.get(old)); arrived.delete(old); }
  const key = (k) => (k === `post:${old}` ? `post:${r.id}` : k);
  state.area = key(state.area);
  pendingArea = key(pendingArea);
  mapLastChoice = key(mapLastChoice);
  reportMap.selected = key(reportMap.selected);
  const play = state.play;
  if (play) {
    const i = play.plan.posts.findIndex((p) => p.id === old);
    if (i >= 0) play.plan.posts[i] = r;
    if (play.shown.delete(old)) play.shown.add(r.id);
  }
  // Elements keep the focus across the redraw by their id.
  for (const el of document.querySelectorAll(`#cards [data-id="${old}"], #map-side [data-id="${old}"], #now [data-id="${old}"]`)) {
    el.dataset.id = r.id;
    if (el.dataset.key === `id:${old}`) el.dataset.key = `id:${r.id}`;
  }
  if ($('#now').dataset.id === old) $('#now').dataset.id = r.id;
  if (detailId === old) openDetail(r.id);
  saveUrl();
}

// One subscription for history and live posts, so nothing published while the history
// loads is missed. After the first EOSE (and on every reconnect) the filter starts
// a little before the newest post seen, and duplicates are dropped by id.
function postsFilter() {
  if (state.history !== 'done') {
    return [postFilter({ since: now() - HOURS * 3600, limit: HISTORY_LIMIT })];
  }
  const since = Math.max(now() - HOURS * 3600, (state.newest || now()) - LIVE_OVERLAP_SECONDS);
  if (state.liveLost !== null) state.catchUp = new CatchUp({ lost: state.liveLost, since });
  return [postFilter({ since })];
}
let historyTimer;
function startPosts() {
  state.historyCount = 0;
  if (state.history !== 'done') state.history = 'loading';
  clearTimeout(historyTimer);
  historyTimer = setTimeout(() => { if (state.history === 'loading') { state.history = 'timeout'; render(); } }, HISTORY_TIMEOUT_MS);
  relay.sub(postsFilter, {
    onEvent(e) {
      const live = state.history === 'done';
      if (!live) state.historyCount += 1;
      const checked = ingest(e, { live });
      // Only a verified event (shown or not) moves where a catch-up is certain to start (stats.CatchUp).
      if (live && state.catchUp) {
        state.catchUp.received(checked.then(() => (feed.verifiedAt(e?.id) === e?.created_at ? e.created_at : null)));
      }
    },
    async onEose() {
      if (state.history === 'done') {
        // Back after a break: whatever the answer could not hold is a gap in what was received.
        const c = state.catchUp;
        if (c) {
          const at = now();
          c.close();                         // the answer is what arrived before this EOSE
          await c.settled();                 // place the boundary on the checked posts
          if (state.catchUp !== c) return;   // lost again meanwhile
          const gap = c.gap({ limit: RELAY_MAX_LIMIT, at });
          if (gap) state.missed.push(gap);
          state.catchUp = null;
          state.liveLost = null;
          render();
        }
        return;
      }
      clearTimeout(historyTimer);
      await feed.settled();                  // decide on the checked history, not on what is still being verified
      if (state.history === 'done') return;
      state.historyFull = state.historyCount >= HISTORY_LIMIT;
      state.history = 'done';
      liveNote = '';
      renderLive();
      render();
      // Then whatever older posts the period needs (a link may name an older one).
      if (state.historyFull) backfill().then(coverPeriod);
      else if (state.events.size < PAGE) loadOlder(PAGE).then(coverPeriod);
      else coverPeriod();
    },
    onClosed(reason) {
      // The relay ended the subscription: say so, and ask again later.
      liveNote = `リレーが購読を終了しました${reason ? `（${reason}）` : ''}。再試行します…`;
      if (state.history !== 'done') state.history = 'closed';
      else liveLost();
      clearTimeout(historyTimer);
      renderLive();
      render();
      setTimeout(() => { liveNote = ''; renderLive(); startPosts(); }, 30000);
    },
    onDisconnect() { if (state.history !== 'done') state.historyCount = 0; else liveLost(); },
  });
}

/** The live subscription is away from now: what arrives after this is unknown until it is back. */
function liveLost() {
  if (state.liveLost === null) state.liveLost = state.catchUp?.lost ?? now();
  state.catchUp = null;
  render();
}

/** Everything from the oldest loaded post onward is loaded (pages are contiguous). */
function updateCoverage() {
  const windowStart = now() - HOURS * 3600;
  state.truncated = state.historyFull && !state.exhausted && state.oldest > windowStart;
}

/** The first answer was capped: page back until the 72 hours are covered (or a bound is hit). */
async function backfill() {
  updateCoverage();
  for (let i = 0; i < BACKFILL_PAGES && state.truncated && !state.olderError; i++) {
    await loadOlder(RELAY_MAX_LIMIT);
    updateCoverage();
  }
  render();
}

/** Read one older page; while one is being read, the same promise (so callers can wait for it). */
let olderRun = null;
function loadOlder(limit = 100) {
  if (olderRun) return olderRun;
  if (state.exhausted) return Promise.resolve();
  olderRun = loadOlderPage(limit).finally(() => { olderRun = null; });
  return olderRun;
}

async function loadOlderPage(limit) {
  limit = Math.min(limit, RELAY_MAX_LIMIT);
  state.olderLoading = true;
  state.olderError = '';
  render();
  // until is inclusive: posts sharing the oldest second are fetched again and dropped by id.
  const until = state.olderUntil ?? (Number.isFinite(state.oldest) ? state.oldest : now());
  let page;
  for (;;) {
    const { events, end } = await relay.fetch([postFilter({ limit, until })]);
    await Promise.all(events.map((e) => ingest(e)));
    await feed.settled();
    // Only verified events (shown or not) move the cursor: a relay's unverified created_at could skip real posts.
    const times = events.filter((e) => e && feed.verifiedAt(e.id) === e.created_at).map((e) => e.created_at);
    page = nextPage({ until, limit, end, times, count: events.length, maxLimit: RELAY_MAX_LIMIT });
    // A small page filled by one second: ask again from the same second with the relay's full page.
    if (page.retry === null) break;
    limit = page.retry;
  }
  if (page.skipped !== null) state.skipped.add(page.skipped);
  if (page.error) state.olderError = '読み込めませんでした。';
  else { state.olderUntil = Math.min(page.until, Number.isFinite(state.oldest) ? state.oldest : page.until); state.exhausted = page.done; }
  updateCoverage();
  state.olderLoading = false;
  render();
}

// ---- interactions -----------------------------------------------------------
$('#chips').addEventListener('click', (ev) => {
  const b = ev.target.closest('.chip');
  if (!b) return;
  const t = b.dataset.type;
  if (!t) state.types.clear();
  else state.types.has(t) ? state.types.delete(t) : state.types.add(t);
  filtersChanged(); state.shown = PAGE; saveUrl(); render();
});
$('#bars').addEventListener('click', (ev) => {
  const b = ev.target.closest('button');
  if (!b || b.disabled) return;
  const i = Number(b.dataset.b);
  state.bucket = state.bucket === i ? null : i;
  state.shown = PAGE; render();
});
document.querySelectorAll('[data-training]').forEach((b) => {
  b.setAttribute('aria-pressed', b.dataset.training === state.training);
  b.addEventListener('click', () => {
    state.training = b.dataset.training;
    document.querySelectorAll('[data-training]').forEach((x) => x.setAttribute('aria-pressed', x === b));
    filtersChanged(); state.shown = PAGE; saveUrl(); render();
  });
});
const q = $('#q');
q.value = state.q;
let qTimer;
q.maxLength = Q_MAX;
q.addEventListener('input', () => {
  clearTimeout(qTimer);
  qTimer = setTimeout(() => {
    const value = q.value.trim().slice(0, Q_MAX);
    if (value === state.q) return;
    state.q = value; filtersChanged(); state.shown = PAGE; saveUrl(); render();
  }, 150);
});
$('#cards').addEventListener('click', (ev) => {
  const fold = ev.target.closest('[data-fold]');
  if (fold) {
    const stream = fold.dataset.fold;
    if (!state.foldOpen.delete(stream)) state.foldOpen.add(stream);
    renderList();
    return;
  }
  const c = ev.target.closest('.card');
  if (c) openDetail(c.dataset.id);
});
$('#cards').addEventListener('keydown', (ev) => {
  if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.classList.contains('card')) { ev.preventDefault(); openDetail(ev.target.dataset.id); }
});
$('#more').addEventListener('click', async () => {
  state.shown += PAGE;
  if (foldRows(sorted().filter((r) => matches(r))).length < state.shown) await loadOlder();
  render();
});
$('#copy-npub').addEventListener('click', () => copy(bech32('npub', BOT), '公開鍵（npub）をコピーしました'));
// Narrow screens get 3-hour bars, so each one is wide enough to tap.
const narrow = matchMedia('(max-width: 600px)');
narrow.addEventListener('change', () => { state.bucketSize = narrow.matches ? 3 : 1; state.bucket = null; render(); });
setInterval(render, 60000);

// ---- theme ------------------------------------------------------------------
const THEMES = ['auto', 'light', 'dark'];
const THEME_LABEL = { auto: '自動', light: 'ライト', dark: 'ダーク' };
function applyTheme(t) {
  if (t === 'auto') { delete document.documentElement.dataset.theme; localStorage.removeItem('shirasu-theme'); }
  else { document.documentElement.dataset.theme = t; localStorage.setItem('shirasu-theme', t); }
  $('#theme-label').textContent = THEME_LABEL[t];
}
$('#theme-label').textContent = THEME_LABEL[document.documentElement.dataset.theme || 'auto'];
$('#theme-btn').addEventListener('click', () => {
  const cur = document.documentElement.dataset.theme || 'auto';
  applyTheme(THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length]);
});

// ---- status -----------------------------------------------------------------
// The receiver publishes a replaceable event every 5 minutes (kind 30078, d=shirasu/status);
// see site/README.md. Only verified events count, and none dated too far ahead of this device.
let status = null;
let images = { state: 'unknown', checked: 0 };

async function takeStatus(e) {
  if (!wellFormed(e)) return;
  const s = statusFrom(e, now());
  if (!s || (status && !status.sample && status.updated_at >= s.updated_at)) return;
  if (!(await verify(e))) return;
  if (!status || status.sample || s.updated_at > status.updated_at) { status = s; beat(); render(); }
}

async function checkImages() {
  // 200 ok, 503 down (the image service's own answer); anything else means the route is missing: unknown.
  try {
    const res = await fetch(IMAGES_HEALTH_URL, { cache: 'no-store' });
    images = { state: res.ok ? 'ok' : res.status === 503 ? 'down' : 'unknown', checked: now() };
  } catch {
    images = { state: 'unknown', checked: now() };
  }
  render();
}

function startStatus() {
  if (SAMPLE_STATUS) {
    // Local preview only (?status=sample on localhost; ignored on the site): what the section looks like
    // once the receiver publishes, beating as a real receiver would every 5 minutes, here every 6 seconds.
    const t = now() - 120;
    status = { state: 'ok', last_received_at: t - (t % 60), pending: 0, version: 'r8', updated_at: t, sample: true };
    images = { state: 'ok', checked: now() };
    setTimeout(beat, 1500);
    setInterval(() => { status.updated_at = now() - 1; beat(); }, 6000);
    return;
  }
  relay.sub([{ kinds: [STATUS_KIND], authors: [BOT], '#d': [STATUS_D], limit: 1 }], {
    onEvent: takeStatus,
    onClosed: () => setTimeout(startStatus, 60000),
  });
}

/** The satellite in the status heading beats once for each new status event; it is still while the state is unknown. */
function beat() {
  const el = $('#beat');
  if (overallState(status, now()) === 'unknown' || reduceMotion.matches || document.hidden) return;
  el.classList.remove('pulse');
  void el.getBoundingClientRect();     // restart the animation
  el.classList.add('pulse');
}
$('#beat').addEventListener('animationend', (ev) => ev.currentTarget.classList.remove('pulse'));

const STATE_LABEL = { ok: '正常', degraded: '一部に問題', down: '停止中', unknown: '不明' };
let statusGrid = '';
function renderStatus() {
  const overall = overallState(status, now());
  const fresh = overall !== 'unknown';
  const last = sorted()[0];
  $('#status-badge').hidden = !status?.sample;
  $('#status-badge').textContent = '見本データ';
  const note = !status ? '受信機からの状態はまだ届いていません'
    : !fresh ? '受信機からの状態が15分以上届いていません（この端末の時計で判定）'
    : { ok: 'みちびきの電文を受信し、Nostr へ配信しています', degraded: '受信または配信に遅れが出ています', down: '受信または配信が止まっています' }[overall];
  $('#status-overall').className = `status-overall st-${overall}`;
  // The colour follows data-state (style.css); a pulse under way stops when the state becomes unknown.
  $('#beat').dataset.state = overall;
  if (overall === 'unknown') $('#beat').classList.remove('pulse');
  $('#beat-text').textContent = `受信機の状態: ${STATE_LABEL[overall]}`;
  $('#status-overall').innerHTML = `<span class="dot"></span><div><b>${STATE_LABEL[overall]}</b>
      <div class="muted note">${esc(note)}</div></div>
    <div class="sub">状態の更新: ${status ? ago(status.updated_at) : '—'}${status?.sample ? '（見本）' : ''}<br>版: ${esc(status?.version || '—')}</div>`;
  const items = [
    ['受信機', overall, fresh && status.last_received_at ? `最終受信 ${ago(status.last_received_at)}` : '—', 'みちびきの電文を最後に受信した時刻'],
    ['配信待ち', !fresh || status.pending === null ? 'unknown' : status.pending ? 'degraded' : 'ok', fresh && status.pending !== null ? status.pending : '—', '署名済みで未送信の投稿（件）'],
    ['画像サービス', images.state, STATE_LABEL[images.state], images.checked ? `確認 ${jstTime.format(images.checked * 1000)}・1分ごと` : 'shirasu-images.yabu.me'],
    ['最終投稿', last ? 'ok' : 'unknown', last ? ago(last.created_at) : '—', last ? `${label(last.type)}・リレーから取得` : 'リレーから取得'],
  ];
  const grid = items.map(([k, st, v, h]) =>
    `<div class="st-card st-${st}"><span class="k"><span class="dot"></span>${esc(k)}</span><span class="v">${esc(v)}</span><span class="h">${esc(h)}</span></div>`).join('');
  if (grid !== statusGrid) { statusGrid = grid; $('#status-grid').innerHTML = grid; }
}

// ---- licenses -----------------------------------------------------------------
async function loadLicenses() {
  try {
    const res = await fetch('data/licenses.md');
    if (!res.ok) throw new Error(res.status);
    const { html, headings } = renderMarkdown(await res.text(), {
      resolveLink: repoLinkResolver(REPO),
    });
    $('#lic-body').innerHTML = html;
    $('#lic-toc').innerHTML = headings.filter((h) => h.level === 2).map((h) => `<a href="#${h.id}">${esc(h.text)}</a>`).join('');
  } catch {
    $('#lic-body').innerHTML = `<p>読み込めませんでした。<a href="${REPO}/blob/main/licenses/README.md">GitHub の licenses/README.md</a> を参照してください。</p>`;
  }
}

state.bucketSize = narrow.matches ? 3 : 1;
async function loadSampleMap() {
  // Unsigned sample posts made from the public recordings (tools/preview/site_map_sample.py); never in production.
  $('#map-sample').hidden = false;
  try {
    const res = await fetch('tests/fixtures/map-sample.json');
    if (!res.ok) throw new Error(res.status);
    const t = now();
    for (const { age, event } of await res.json()) {
      const r = feed.insert({ ...event, created_at: t - age });
      if (!r) { followCopy(event.id); continue; }
      state.oldest = Math.min(state.oldest, r.created_at);
      state.newest = Math.max(state.newest, r.created_at);
    }
  } catch {
    toast('見本データを読み込めませんでした');
  }
  state.history = 'done';
  state.exhausted = true;
  render();
  // Local preview only (the sample file is not in the image): add a post later, as a relay would,
  // so tests/page.test.mjs can check late posts against the time-lapse.
  window.shirasuPreview = {
    add(event, { age = 0 } = {}) {
      const r = feed.insert({ ...event, created_at: now() - age });
      if (!r) { followCopy(event.id); return null; }
      state.oldest = Math.min(state.oldest, r.created_at);
      state.newest = Math.max(state.newest, r.created_at);
      if (r.replaced) adopt(r.replaced, r); else freshIds.add(r.id);
      render();
      return r.id;
    },
  };
}

// The channel's own link (its kind 40 event).
if (CHANNEL) {
  const channel = nevent(CHANNEL, RELAY, BOT, 40);
  $('#channel-web').href = `https://njump.me/${channel}`;
  $('#channel-app').href = `nostr:${channel}`;
  $('#channel-line').hidden = false;
}

// The posts are read when the list is first shown: a permanent page asks only for its own.
let listStarted = false;
function startList() {
  if (listStarted || SAMPLE_MAP) return;
  listStarted = true;
  startPosts();
}

loadLicenses();
startStatus();
if (!SAMPLE_STATUS) { checkImages(); setInterval(checkImages, 60000); }
const sampleLoaded = SAMPLE_MAP ? loadSampleMap() : Promise.resolve();
route();
