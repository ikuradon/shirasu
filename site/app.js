import { Relay, bech32, nevent } from './js/relay.js';
import { createVerifier } from './js/verifier.js';
import { Feed, nextPage } from './js/feed.js';
import { wellFormed } from './js/verify.js';
import {
  BOT, STATUS_KIND, STATUS_D, TYPES, label, parse, statusFrom, overallState, buckets,
} from './js/model.js';
import { renderMarkdown, repoLinkResolver } from './js/markdown.js';
import { ReportMap } from './js/map.js';
import { inWindow, levelText } from './js/map-model.js';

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
const HISTORY_TIMEOUT_MS = 15000;
const LIVE_OVERLAP_SECONDS = 120;                // re-read this much before the newest post on reconnect

// ---- helpers --------------------------------------------------------------
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const now = () => Math.floor(Date.now() / 1000);
const jst = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const jstTime = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit' });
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
const params = new URLSearchParams(location.search);
const state = {
  events: null,            // verified posts by id (the Feed's map, set below)
  types: new Set((params.get('type') || '').split(',').filter(Boolean)),
  training: ['all', 'real', 'only'].includes(params.get('training')) ? params.get('training') : 'all',
  q: params.get('q') || '',
  bucket: null,            // index into the activity bars, or null
  bucketSize: 1,           // hours per bar (3 on narrow screens)
  shown: PAGE,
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
  mapHours: 72,            // the map's window
  mapEnd: 0,               // hours before now the window ends (the slider; 0 = now)
};
const SAMPLE_MAP = params.get('map') === 'sample';   // local preview: tests/fixtures/map-sample.json
const freshIds = new Set();

function saveUrl() {
  const p = new URLSearchParams(location.search);
  state.types.size ? p.set('type', [...state.types].join(',')) : p.delete('type');
  state.training !== 'all' ? p.set('training', state.training) : p.delete('training');
  state.q ? p.set('q', state.q) : p.delete('q');
  const s = p.toString();
  history.replaceState(null, '', location.pathname + (s ? '?' + s : '') + location.hash);
}

const sorted = () => [...state.events.values()].sort((a, b) => b.created_at - a.created_at || (a.id < b.id ? -1 : 1));
const bars = () => buckets([...state.events.values()].filter((r) => matches(r, { ignoreBucket: true })).map((r) => r.created_at), now(),
  { hours: HOURS, size: state.bucketSize, coveredSince: state.truncated ? state.oldest : null, skipped: [...state.skipped] });
function matches(r, { ignoreType = false, ignoreBucket = false } = {}) {
  if (!ignoreType && state.types.size && !state.types.has(r.type)) return false;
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
  const present = TYPES.filter((t) => counts[t] || state.types.has(t));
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

function card(r) {
  const li = document.createElement('li');
  li.className = 'card' + (freshIds.has(r.id) ? ' new' : '');
  li.style.setProperty('--c', typeColor(r.type));
  li.tabIndex = 0;
  li.dataset.id = r.id;
  li.setAttribute('aria-label', `${label(r.type)} ${r.title}`);
  li.innerHTML = `
    <div class="thumb">${r.image ? `<img loading="lazy" decoding="async" alt="" src="${esc(r.image)}">` : '<span class="noimg">画像なし</span>'}</div>
    <div class="card-body">
      <div class="meta"><span class="type">${esc(label(r.type))}</span>${r.training ? '<span class="tag-train">訓練・試験</span>' : ''}
        <time class="time" datetime="${new Date(r.created_at * 1000).toISOString()}" title="${esc(jstFull.format(r.created_at * 1000))}">${jst.format(r.created_at * 1000)}・${ago(r.created_at)}</time></div>
      <h3>${esc(r.title)}</h3>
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

function renderList() {
  const all = sorted().filter((r) => matches(r));
  const list = $('#cards');
  keepFocus(list, 'id', () => {
    list.replaceChildren(...all.slice(0, state.shown).map(card));
    if (!all.length) {
      list.innerHTML = state.history === 'loading' ? skeletons()
        : `<li class="empty">${esc(HISTORY_ERROR[state.history] && !state.events.size ? HISTORY_ERROR[state.history] : '条件に合う通報はありません')}</li>`;
    }
  });
  freshIds.clear();
  const b = state.bucket !== null ? bars()[state.bucket] : null;
  const bucketNote = b ? `（${jst.format(b.from * 1000)}〜${jstTime.format(b.to * 1000)}）` : '';
  const rejected = feed.rejected ? ` ・ 署名を確認できず除外 ${feed.rejected}件` : '';
  $('#result-count').textContent = state.events.size
    ? `${all.length}件${bucketNote}を表示中 ・ 読み込み済み ${state.events.size}件（${jst.format(state.oldest * 1000)}以降）${rejected}` : rejected.replace(' ・ ', '');
  const more = $('#more');
  more.hidden = state.exhausted && all.length <= state.shown;
  more.disabled = state.olderLoading;
  more.textContent = state.olderLoading ? '読み込み中…' : state.olderError ? `${state.olderError}もう一度読み込む` : 'さらに読み込む';
  renderChips();
}

function renderActivity() {
  const bs = bars();
  if (state.bucket !== null && (state.bucket >= bs.length || bs[state.bucket].gap)) state.bucket = null;
  const max = Math.max(1, ...bs.map((b) => b.count));
  const el = $('#bars');
  keepFocus(el, 'b', () => {
    el.innerHTML = bs.map((b, i) => {
      const when = `${jst.format(b.from * 1000)}〜${jstTime.format(b.to * 1000)}`;
      const text = b.gap ? `${when}: 未取得` : `${when}: ${b.count}件${b.partial ? '（一部未取得の可能性）' : ''}`;
      return `<button type="button" class="${b.count ? 'has' : ''}${b.gap ? ' gap' : ''}${b.partial ? ' partial' : ''}" data-b="${i}" aria-pressed="${state.bucket === i}"${b.gap ? ' disabled' : ''} title="${text}" aria-label="${text}"><span></span></button>`;
    }).join('');
    // Bar heights through CSSOM (CSP). The button is the full height, so the tap target is too.
    el.querySelectorAll('button').forEach((btn, i) => {
      const n = bs[i].count;
      btn.firstChild.style.height = `${bs[i].gap ? 100 : n ? Math.max(8, Math.round((n / max) * 100)) : 4}%`;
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
  requestAnimationFrame(() => { renderQueued = false; renderList(); renderActivity(); renderStatus(); renderMap(); });
}

// ---- map --------------------------------------------------------------------
const FLAG_LABEL = { cancel: '取消', correction: '訂正', 'all-clear': '解除', update: '更新', test: '試験', training: '訓練' };
let mapShown = [];           // posts in the map's window (with tags or without)
let mapDrawn = null;         // the last drawing: {choices, drawn, failed}
let mapState = 'idle';
let mapLastChoice = null;    // the list item chosen last, to return focus to when the list comes back

const reportMap = new ReportMap({
  svg: $('#map'),
  color: (family) => typeColor(family),
  onSelect: renderMapSide,
  onState(s) { mapState = s; renderMapNote(); },
  onDrawn(result) { mapDrawn = result; renderMapNote(); if (!reportMap.selected) renderMapSide(null); },
});

function mapWindow() {
  const t = now();
  const end = state.mapEnd ? t + state.mapEnd * 3600 : null;
  const all = [...state.events.values()].filter((r) => matches(r, { ignoreBucket: true }));
  return inWindow(all, { end, hours: state.mapHours, now: t });
}

/** Redraw the map only (its own controls change nothing else on the page). */
function renderMap() {
  mapShown = mapWindow();
  const tagged = mapShown.filter((r) => r.map);
  const end = state.mapEnd ? (now() + state.mapEnd * 3600) * 1000 : null;
  const when = end ? jst.format(end) : 'いま';
  $('#map-time-label').textContent = when;
  $('#map-time').setAttribute('aria-valuetext', end ? `${jstFull.format(end)}まで` : 'いままで');
  reportMap.show(tagged);
  renderMapNote();
}

/** The legend: the families actually drawn, then the marks. */
function renderLegend(tagged) {
  const families = [...new Set(tagged.filter((r) => mapDrawn?.drawn.has(r.id)).map((r) => r.map.family).filter(Boolean))];
  const legend = $('#map-legend');
  legend.innerHTML = families.map((f) => `<span class="lg" data-f="${esc(f)}"><i></i>${esc(label(f))}</span>`).join('') +
    '<span class="lg mark">× 震源</span><span class="lg mark">● 台風（実況）○ 予報</span><span class="lg mark">▲ 火山</span>' +
    '<span class="lg mark">⬭ 対象範囲</span><span class="lg cleared"><i></i>取消・解除</span><span class="lg approx"><i></i>区域の一部を省略</span>';
  for (const sp of legend.querySelectorAll('[data-f]')) sp.style.setProperty('--c', typeColor(sp.dataset.f));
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
  const notes = [`${state.mapHours}時間の対象 ${mapShown.length}件のうち、地図に描いたもの ${drawn}件（上の絞り込みを反映）`];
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
  for (const b of side.querySelectorAll('[data-f]')) b.style.setProperty('--c', typeColor(b.dataset.f));
}

$('#map-side').addEventListener('click', (ev) => {
  const b = ev.target.closest('button');
  if (!b) return;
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
document.querySelectorAll('[data-hours]').forEach((b) => b.addEventListener('click', () => {
  state.mapHours = Number(b.dataset.hours);
  document.querySelectorAll('[data-hours]').forEach((x) => x.setAttribute('aria-pressed', x === b));
  renderMap();
}));
$('#map-time').addEventListener('input', (ev) => { state.mapEnd = Number(ev.target.value); renderMap(); });
document.querySelectorAll('[data-zoom]').forEach((b) => b.addEventListener('click', () => {
  const z = b.dataset.zoom;
  if (z === 'reset') reportMap.reset(); else reportMap.zoom(z === 'in' ? 0.6 : 1 / 0.6);
}));
// The map data is read when the map comes into view, so the rest of the page is not slowed down.
new IntersectionObserver((entries, observer) => {
  if (entries.some((e) => e.isIntersecting)) { observer.disconnect(); reportMap.start().catch(() => {}); }
}, { rootMargin: '200px' }).observe($('#map-panel'));

// ---- detail dialog ---------------------------------------------------------
function openDetail(id) {
  const r = state.events.get(id);
  if (!r) return;
  const note = bech32('note', r.id);
  const ne = nevent(r.id, RELAY, BOT);
  const d = $('#detail');
  d.style.setProperty('--c', typeColor(r.type));
  // r.image is already limited to https URLs of the image service (model.safeImage).
  $('#detail-body').innerHTML = `
    ${r.image ? `<a class="detail-img" href="${esc(r.image)}" target="_blank" rel="noopener noreferrer"><img src="${esc(r.image)}" alt="${esc(r.alt)}"></a>` : ''}
    <div class="detail-main">
      <div class="meta"><span class="type">${esc(label(r.type))}</span>${r.training ? '<span class="tag-train">訓練・試験</span>' : ''}
        <span class="time at">投稿 ${esc(jstFull.format(r.created_at * 1000))}（${ago(r.created_at)}）</span></div>
      <h3 id="detail-title">${esc(r.title)}</h3>
      ${r.rest ? `<pre>${esc(r.rest)}</pre>` : ''}
      ${r.nmea.length ? `<details class="nmea"><summary>受信した電文（NMEA ${r.nmea.length}件）</summary>${r.nmea.map(esc).join('<br>')}</details>` : ''}
      <div class="detail-actions">
        <a class="btn" href="${WEB}/${ne}" target="_blank" rel="noopener">Nostr で開く</a>
        <a class="btn" href="nostr:${ne}">アプリで開く</a>
        <button class="btn" type="button" data-copy="${esc(r.body)}">本文をコピー</button>
        ${r.nmea.length ? `<button class="btn" type="button" data-copy="${esc(r.nmea.join('\n'))}">NMEA をコピー</button>` : ''}
        <button class="btn ghost" type="button" data-copy="${esc(location.origin + location.pathname)}#${note}">リンクをコピー</button>
      </div>
    </div>`;
  if (location.hash !== '#' + note) history.replaceState(null, '', location.pathname + location.search + '#' + note);
  if (!d.open) d.showModal();
}
$('#detail').addEventListener('close', () => {
  if (location.hash.startsWith('#note1')) history.replaceState(null, '', location.pathname + location.search);
});
$('#detail').addEventListener('click', (ev) => {
  if (ev.target === ev.currentTarget) ev.currentTarget.close();   // click on backdrop
  const c = ev.target.closest('[data-copy]');
  if (c) copy(c.dataset.copy, 'コピーしました');
});
let deepLink = location.hash.startsWith('#note1') ? location.hash.slice(1) : '';
function openDeepLink() {
  if (!deepLink) return;
  const r = [...state.events.values()].find((x) => bech32('note', x.id) === deepLink);
  if (r) { deepLink = ''; openDetail(r.id); }
}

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
  accept: (e) => wellFormed(e) && e.pubkey === BOT && e.kind === 1,
  parse,
});
state.events = feed.events;

/** Verify and add one post; resolves true if it was new and valid. */
async function ingest(e, { live = false } = {}) {
  const before = feed.rejected;
  const r = await feed.add(e);
  if (feed.rejected !== before) render();
  if (!r) return false;
  state.oldest = Math.min(state.oldest, r.created_at);
  state.newest = Math.max(state.newest, r.created_at);
  if (live) { freshIds.add(r.id); toast(`新しい通報: ${label(r.type)}`); }
  render();
  openDeepLink();
  return true;
}

// One subscription for history and live posts, so nothing published while the history
// loads is missed. After the first EOSE (and on every reconnect) the filter starts
// a little before the newest post seen, and duplicates are dropped by id.
function postsFilter() {
  if (state.history !== 'done') {
    return [{ kinds: [1], authors: [BOT], since: now() - HOURS * 3600, limit: HISTORY_LIMIT }];
  }
  const since = Math.max(now() - HOURS * 3600, (state.newest || now()) - LIVE_OVERLAP_SECONDS);
  return [{ kinds: [1], authors: [BOT], since }];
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
      ingest(e, { live });
    },
    async onEose() {
      if (state.history === 'done') return;
      clearTimeout(historyTimer);
      await feed.settled();                  // decide on the checked history, not on what is still being verified
      if (state.history === 'done') return;
      state.historyFull = state.historyCount >= HISTORY_LIMIT;
      state.history = 'done';
      liveNote = '';
      renderLive();
      render();
      if (state.historyFull) backfill();
      else if (state.events.size < PAGE) loadOlder(PAGE);
    },
    onClosed(reason) {
      // The relay ended the subscription: say so, and ask again later.
      liveNote = `リレーが購読を終了しました${reason ? `（${reason}）` : ''}。再試行します…`;
      if (state.history !== 'done') state.history = 'closed';
      clearTimeout(historyTimer);
      renderLive();
      render();
      setTimeout(() => { liveNote = ''; renderLive(); startPosts(); }, 30000);
    },
    onDisconnect() { if (state.history !== 'done') state.historyCount = 0; },
  });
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

async function loadOlder(limit = 100) {
  limit = Math.min(limit, RELAY_MAX_LIMIT);
  if (state.olderLoading || state.exhausted) return;
  state.olderLoading = true;
  state.olderError = '';
  render();
  // until is inclusive: posts sharing the oldest second are fetched again and dropped by id.
  const until = state.olderUntil ?? (Number.isFinite(state.oldest) ? state.oldest : now());
  let page;
  for (;;) {
    const { events, end } = await relay.fetch([{ kinds: [1], authors: [BOT], limit, until }]);
    await Promise.all(events.map((e) => ingest(e)));
    await feed.settled();
    // Only verified posts move the cursor: a relay's unverified created_at could skip real posts.
    const times = events.filter((e) => e && state.events.get(e.id)?.created_at === e.created_at).map((e) => e.created_at);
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
  state.shown = PAGE; saveUrl(); render();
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
    state.shown = PAGE; saveUrl(); render();
  });
});
const q = $('#q');
q.value = state.q;
let qTimer;
q.addEventListener('input', () => { clearTimeout(qTimer); qTimer = setTimeout(() => { state.q = q.value.trim(); state.shown = PAGE; saveUrl(); render(); }, 150); });
$('#cards').addEventListener('click', (ev) => { const c = ev.target.closest('.card'); if (c) openDetail(c.dataset.id); });
$('#cards').addEventListener('keydown', (ev) => {
  if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.classList.contains('card')) { ev.preventDefault(); openDetail(ev.target.dataset.id); }
});
$('#more').addEventListener('click', async () => {
  state.shown += PAGE;
  if (sorted().filter((r) => matches(r)).length < state.shown) await loadOlder();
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
  if (!status || status.sample || s.updated_at > status.updated_at) { status = s; render(); }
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
  if (params.get('status') === 'sample') {
    // Preview only (?status=sample): what the section looks like once the receiver publishes.
    const t = now() - 120;
    status = { state: 'ok', last_received_at: t - (t % 60), pending: 0, version: 'r8', updated_at: t, sample: true };
    images = { state: 'ok', checked: now() };
    return;
  }
  relay.sub([{ kinds: [STATUS_KIND], authors: [BOT], '#d': [STATUS_D], limit: 1 }], {
    onEvent: takeStatus,
    onClosed: () => setTimeout(startStatus, 60000),
  });
}

const STATE_LABEL = { ok: '正常', degraded: '一部に問題', down: '停止中', unknown: '不明' };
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
  $('#status-overall').innerHTML = `<span class="dot"></span><div><b>${STATE_LABEL[overall]}</b>
      <div class="muted note">${esc(note)}</div></div>
    <div class="sub">状態の更新: ${status ? ago(status.updated_at) : '—'}${status?.sample ? '（見本）' : ''}<br>版: ${esc(status?.version || '—')}</div>`;
  const items = [
    ['受信機', overall, fresh && status.last_received_at ? `最終受信 ${ago(status.last_received_at)}` : '—', 'みちびきの電文を最後に受信した時刻'],
    ['配信待ち', !fresh || status.pending === null ? 'unknown' : status.pending ? 'degraded' : 'ok', fresh && status.pending !== null ? status.pending : '—', '署名済みで未送信の投稿（件）'],
    ['画像サービス', images.state, STATE_LABEL[images.state], images.checked ? `確認 ${jstTime.format(images.checked * 1000)}・1分ごと` : 'shirasu-images.yabu.me'],
    ['最終投稿', last ? 'ok' : 'unknown', last ? ago(last.created_at) : '—', last ? `${label(last.type)}・リレーから取得` : 'リレーから取得'],
  ];
  $('#status-grid').innerHTML = items.map(([k, st, v, h]) =>
    `<div class="st-card st-${st}"><span class="k"><span class="dot"></span>${esc(k)}</span><span class="v">${esc(v)}</span><span class="h">${esc(h)}</span></div>`).join('');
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
      const r = parse({ ...event, created_at: t - age });
      state.events.set(r.id, r);
      state.oldest = Math.min(state.oldest, r.created_at);
      state.newest = Math.max(state.newest, r.created_at);
    }
  } catch {
    toast('見本データを読み込めませんでした');
  }
  state.history = 'done';
  state.exhausted = true;
  render();
}

loadLicenses();
startStatus();
if (params.get('status') !== 'sample') { checkImages(); setInterval(checkImages, 60000); }
if (SAMPLE_MAP) loadSampleMap(); else startPosts();
render();
