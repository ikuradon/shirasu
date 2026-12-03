import { Relay, bech32, nevent } from './js/relay.js';
import { renderMarkdown } from './js/markdown.js';

// ---- settings -------------------------------------------------------------
const RELAY = 'wss://yabu.me';
// shirasu@yabu.me (public key only; npub1qzqsm64…)
const BOT = '00810deaa0cbe5c3aacdf9adae77f44d3c3c3526596c82e7467acf69090bf8b5';
const REPO = 'https://github.com/ikuradon/shirasu';
const WEB = 'https://yabu.me';                  // web viewer for "Nostr で開く"
const STATUS_KIND = 30078;                       // receiver status, see site/README.md
const STATUS_D = 'shirasu/status';
const IMAGES_HEALTH_URL = '/healthz/images';     // same-origin route to the image service's /healthz
const PAGE = 30;
const HOURS = 72;
const STALE_STATUS_SECONDS = 15 * 60;

// Report families, in the order shown. Keys are the lowercase `t` tag values.
const TYPES = ['地震', '津波', '南海トラフ', '気象情報', '洪水', '台風', '火山', '降灰', '海上警報',
  'jアラート', 'lアラート', '自治体情報', '海外災害情報'];
const TYPE_LABEL = { 'jアラート': 'Jアラート', 'lアラート': 'Lアラート' };
const label = (t) => TYPE_LABEL[t] || t || 'その他';

// ---- helpers --------------------------------------------------------------
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const now = () => Math.floor(Date.now() / 1000);
const jst = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const jstFull = new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', dateStyle: 'long', timeStyle: 'medium' });
function ago(sec) {
  const d = Math.max(0, now() - sec);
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

// ---- parsing a bot post ---------------------------------------------------
const LEGACY_ATTRIBUTION = /^出典・利用条件：/;
function parse(e) {
  const ts = e.tags.filter((t) => t[0] === 't').map((t) => t[1]);
  const type = ts.find((t) => t !== 'qzss' && t !== '訓練') || '';
  const imeta = e.tags.find((t) => t[0] === 'imeta');
  const im = {};
  if (imeta) for (const part of imeta.slice(1)) { const i = part.indexOf(' '); im[part.slice(0, i)] = part.slice(i + 1); }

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
  return {
    id: e.id, created_at: e.created_at, type, training: ts.includes('訓練'),
    image: im.url || '', alt: im.alt || '', body,
    title: bodyLines[0] || '(本文なし)',
    rest: body.slice(body.indexOf(bodyLines[0] || '') + (bodyLines[0] || '').length).trim(),
    snippet: bodyLines.slice(1).join(' ').replace(/\s+/g, ' ').slice(0, 160),
    nmea, search: (body + ' ' + label(type)).toLowerCase(),
  };
}

// ---- state ----------------------------------------------------------------
const params = new URLSearchParams(location.search);
const state = {
  events: new Map(),
  types: new Set((params.get('type') || '').split(',').filter(Boolean)),
  training: params.get('training') || 'all',
  q: params.get('q') || '',
  hour: null,         // index into the activity bars, or null
  shown: PAGE,
  oldest: Infinity,
  loading: false,
  exhausted: false,
};

function saveUrl() {
  const p = new URLSearchParams(location.search);
  state.types.size ? p.set('type', [...state.types].join(',')) : p.delete('type');
  state.training !== 'all' ? p.set('training', state.training) : p.delete('training');
  state.q ? p.set('q', state.q) : p.delete('q');
  const s = p.toString();
  history.replaceState(null, '', location.pathname + (s ? '?' + s : '') + location.hash);
}

const sorted = () => [...state.events.values()].sort((a, b) => b.created_at - a.created_at);
function hourWindow(i) {
  const end = Math.ceil(now() / 3600) * 3600 - (HOURS - 1 - i) * 3600;
  return [end - 3600, end];
}
function matches(r, { ignoreType = false, ignoreHour = false } = {}) {
  if (!ignoreType && state.types.size && !state.types.has(r.type)) return false;
  if (state.training === 'real' && r.training) return false;
  if (state.training === 'only' && !r.training) return false;
  if (state.q && !state.q.toLowerCase().split(/\s+/).every((w) => r.search.includes(w))) return false;
  if (!ignoreHour && state.hour !== null) { const [a, b] = hourWindow(state.hour); if (r.created_at < a || r.created_at >= b) return false; }
  return true;
}

// ---- rendering ------------------------------------------------------------
function renderChips() {
  const counts = {};
  for (const r of state.events.values()) if (matches(r, { ignoreType: true })) counts[r.type] = (counts[r.type] || 0) + 1;
  const present = TYPES.filter((t) => counts[t] || state.types.has(t));
  const extra = Object.keys(counts).filter((t) => !TYPES.includes(t));
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  $('#chips').innerHTML =
    `<button type="button" class="chip all" data-type="" aria-pressed="${!state.types.size}">すべて <span class="n">${total}</span></button>` +
    [...present, ...extra].map((t) => `<button type="button" class="chip" data-type="${esc(t)}" aria-pressed="${state.types.has(t)}">${esc(label(t))} <span class="n">${counts[t] || 0}</span></button>`).join('');
  // Colors go through CSSOM: the CSP has no 'unsafe-inline' for style attributes.
  for (const b of $('#chips').querySelectorAll('.chip[data-type]:not(.all)')) b.style.setProperty('--c', typeColor(b.dataset.type));
}

function card(r, isNew) {
  const li = document.createElement('li');
  li.className = 'card' + (isNew ? ' new' : '');
  li.style.setProperty('--c', typeColor(r.type));
  li.tabIndex = 0;
  li.dataset.id = r.id;
  li.innerHTML = `
    <div class="thumb">${r.image ? `<img loading="lazy" decoding="async" alt="${esc(r.alt)}" src="${esc(r.image)}">` : '<span class="noimg">画像なし</span>'}</div>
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

let freshIds = new Set();
function renderList() {
  const all = sorted().filter((r) => matches(r));
  const list = $('#cards');
  list.replaceChildren(...all.slice(0, state.shown).map((r) => card(r, freshIds.has(r.id))));
  freshIds = new Set();
  if (!all.length) list.innerHTML = state.loading ? skeletons() : '<li class="empty">条件に合う通報はありません</li>';
  const hourNote = state.hour !== null ? `（${jst.format(hourWindow(state.hour)[0] * 1000)}台）` : '';
  $('#result-count').textContent = state.events.size
    ? `${all.length}件${hourNote}を表示中 ・ 読み込み済み ${state.events.size}件（${jst.format(state.oldest * 1000)}以降）` : '';
  $('#more').hidden = state.exhausted && all.length <= state.shown;
  renderChips();
}
const skeletons = () => Array.from({ length: 6 }, () => '<li class="skeleton"></li>').join('');

function renderActivity() {
  const buckets = new Array(HOURS).fill(0);
  const [start] = hourWindow(0);
  for (const r of state.events.values()) {
    const i = Math.floor((r.created_at - start) / 3600);
    if (i >= 0 && i < HOURS && matches(r, { ignoreHour: true })) buckets[i] += 1;
  }
  const max = Math.max(1, ...buckets);
  $('#bars').innerHTML = buckets.map((n, i) => {
    const [a] = hourWindow(i);
    const h = n ? Math.max(8, Math.round((n / max) * 100)) : 4;
    return `<button type="button" class="${n ? 'has' : ''}" data-h="${h}" data-hour="${i}" aria-pressed="${state.hour === i}" title="${jst.format(a * 1000)}台: ${n}件" aria-label="${jst.format(a * 1000)}台 ${n}件"></button>`;
  }).join('');
  for (const b of $('#bars').children) b.style.height = `${b.dataset.h}%`;
  $('#activity-total').textContent = `${buckets.reduce((a, b) => a + b, 0)}件・棒を押すとその時間だけ表示`;
}

const render = () => { renderList(); renderActivity(); };

// ---- detail dialog ---------------------------------------------------------
function openDetail(id) {
  const r = state.events.get(id);
  if (!r) return;
  const note = bech32('note', r.id);
  const ne = nevent(r.id, RELAY, BOT);
  const d = $('#detail');
  d.style.setProperty('--c', typeColor(r.type));
  $('#detail-body').innerHTML = `
    ${r.image ? `<a class="detail-img" href="${esc(r.image)}" target="_blank" rel="noopener"><img src="${esc(r.image)}" alt="${esc(r.alt)}"></a>` : ''}
    <div class="detail-main">
      <div class="meta"><span class="type">${esc(label(r.type))}</span>${r.training ? '<span class="tag-train">訓練・試験</span>' : ''}
        <span class="time at">投稿 ${esc(jstFull.format(r.created_at * 1000))}（${ago(r.created_at)}）</span></div>
      <h3>${esc(r.title)}</h3>
      ${r.rest ? `<pre>${esc(r.rest)}</pre>` : ''}
      ${r.nmea.length ? `<details class="nmea"><summary>受信した電文（NMEA ${r.nmea.length}件）</summary>${r.nmea.map(esc).join('<br>')}</details>` : ''}
      <div class="detail-actions">
        <a class="btn" href="${WEB}/${ne}" target="_blank" rel="noopener">Nostr で開く</a>
        <a class="btn" href="nostr:${ne}">アプリで開く</a>
        <button class="btn" type="button" data-copy="${esc(r.body)}">本文をコピー</button>
        ${r.nmea.length ? `<button class="btn" type="button" data-copy="${esc(r.nmea.join('\n'))}">NMEA をコピー</button>` : ''}
        <button class="btn ghost" type="button" data-copy="${location.origin + location.pathname}#${note}">リンクをコピー</button>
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

// ---- loading from the relay -------------------------------------------------
const relay = new Relay(RELAY, {
  onState(s) {
    const el = $('#live');
    el.dataset.state = s;
    el.lastElementChild.textContent = { connecting: '接続中…', live: `${RELAY.replace('wss://', '')} からライブ受信中`, error: '再接続しています…' }[s];
  },
});

function add(events, { fresh = false } = {}) {
  let added = 0;
  for (const e of events) {
    if (e.pubkey !== BOT || e.kind !== 1 || state.events.has(e.id)) continue;
    const r = parse(e);
    state.events.set(e.id, r);
    state.oldest = Math.min(state.oldest, e.created_at);
    if (fresh) freshIds.add(e.id);
    added += 1;
  }
  return added;
}

async function loadOlder(limit = 100) {
  if (state.loading || state.exhausted) return;
  state.loading = true;
  const until = Number.isFinite(state.oldest) ? state.oldest - 1 : undefined;
  const got = await relay.fetch([{ kinds: [1], authors: [BOT], limit, ...(until ? { until } : {}) }]);
  if (!add(got)) state.exhausted = true;
  state.loading = false;
}

async function start() {
  state.loading = true;
  renderList();
  const since = now() - HOURS * 3600;
  const got = await relay.fetch([{ kinds: [1], authors: [BOT], since, limit: 1500 }], 12000);
  add(got);
  state.loading = false;
  if (state.events.size < PAGE) await loadOlder(PAGE);
  render();
  renderStatus();
  if (location.hash.startsWith('#note1')) {
    const r = [...state.events.values()].find((x) => bech32('note', x.id) === location.hash.slice(1));
    if (r) openDetail(r.id);
  }
  relay.sub([{ kinds: [1], authors: [BOT], since: now() }], {
    onEvent(e) { if (add([e], { fresh: true })) { render(); renderStatus(); toast(`新しい通報: ${label(parse(e).type)}`); } },
  });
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
  if (!b) return;
  const i = Number(b.dataset.hour);
  state.hour = state.hour === i ? null : i;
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
  if (sorted().filter((r) => matches(r)).length < state.shown) {
    $('#more').textContent = '読み込み中…';
    await loadOlder();
    $('#more').textContent = 'さらに読み込む';
  }
  render();
});
$('#copy-npub').addEventListener('click', () => copy(bech32('npub', BOT), '公開鍵（npub）をコピーしました'));
setInterval(() => { renderActivity(); renderStatus(); }, 60000);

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
// The receiver publishes a replaceable event every 5 minutes (kind 30078,
// d=shirasu/status). Its content is only: state, the last receipt (unix seconds,
// whole minutes), the number of signed posts waiting, and the version.
let status = null;        // { state, last_received_at, pending, version, updated_at, sample }
let imagesOk = null;
const STATES = ['ok', 'degraded', 'down'];

function takeStatus(e) {
  if (e.pubkey !== BOT || e.kind !== STATUS_KIND) return;
  if (!e.tags.some((t) => t[0] === 'd' && t[1] === STATUS_D)) return;
  if (status && !status.sample && status.updated_at >= e.created_at) return;
  let c;
  try { c = JSON.parse(e.content); } catch { return; }
  if (!c || !STATES.includes(c.state)) return;
  status = {
    state: c.state,
    last_received_at: Number.isFinite(c.last_received_at) ? c.last_received_at : null,
    pending: Number.isInteger(c.pending) ? c.pending : null,
    version: typeof c.version === 'string' ? c.version.slice(0, 32) : '',
    updated_at: e.created_at,
  };
  renderStatus();
}

function loadStatus() {
  if (params.get('status') === 'sample') {
    // Preview only (?status=sample): what the section looks like once the receiver publishes.
    const t = now() - 120;
    status = { state: 'ok', last_received_at: t - (t % 60), pending: 0, version: 'r8', updated_at: t, sample: true };
  } else {
    relay.sub([{ kinds: [STATUS_KIND], authors: [BOT], '#d': [STATUS_D], limit: 1 }], { onEvent: takeStatus });
  }
  // 200 ok, 503 down (the image service's own answer); anything else means the route is missing: unknown.
  if (status?.sample) imagesOk = true;
  else fetch(IMAGES_HEALTH_URL, { cache: 'no-store' })
    .then((res) => { imagesOk = res.ok ? true : res.status === 503 ? false : null; }, () => { imagesOk = null; })
    .finally(renderStatus);
  renderStatus();
}

const STATE_LABEL = { ok: '正常', degraded: '一部に問題', down: '停止中', unknown: '不明' };
function renderStatus() {
  const stale = !status || now() - status.updated_at > STALE_STATUS_SECONDS;
  const overall = stale ? 'unknown' : status.state;
  const last = sorted()[0];
  const badge = $('#status-badge');
  badge.hidden = !status?.sample;
  badge.textContent = '見本データ';
  const note = !status ? '受信機からの状態はまだ届いていません'
    : stale ? '受信機からの状態が15分以上届いていません'
    : { ok: 'みちびきの電文を受信し、Nostr へ配信しています', degraded: '受信または配信に遅れが出ています', down: '受信または配信が止まっています' }[overall];
  $('#status-overall').className = `status-overall st-${overall}`;
  $('#status-overall').innerHTML = `<span class="dot"></span><div><b>${STATE_LABEL[overall]}</b>
      <div class="muted note">${esc(note)}</div></div>
    <div class="sub">状態の更新: ${status ? ago(status.updated_at) : '—'}${status?.sample ? '（見本）' : ''}<br>版: ${esc(status?.version || '—')}</div>`;
  const images = imagesOk === null ? 'unknown' : imagesOk ? 'ok' : 'down';
  const s = stale ? 'unknown' : status.state;
  const items = [
    ['受信機', s, status?.last_received_at ? `最終受信 ${ago(status.last_received_at)}` : '—', 'みちびきの電文を最後に受信した時刻'],
    ['配信待ち', stale ? 'unknown' : status.pending ? 'degraded' : 'ok', status?.pending ?? '—', '署名済みで未送信の投稿（件）'],
    ['画像サービス', images, STATE_LABEL[images], 'shirasu-images.yabu.me'],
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
      // Relative links in licenses/README.md point inside the repository.
      resolveLink: (u) => /^(https?:|#|mailto:)/.test(u) ? u : `${REPO}/blob/main/${new URL(u, 'https://x/licenses/').pathname.slice(1)}`,
    });
    $('#lic-body').innerHTML = html;
    $('#lic-toc').innerHTML = headings.filter((h) => h.level === 2).map((h) => `<a href="#${h.id}">${esc(h.text)}</a>`).join('');
  } catch {
    $('#lic-body').innerHTML = `<p>読み込めませんでした。<a href="${REPO}/blob/main/licenses/README.md">GitHub の licenses/README.md</a> を参照してください。</p>`;
  }
}

loadLicenses();
loadStatus();
start();
