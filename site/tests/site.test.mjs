// Tests for the site's logic with fixed local data (no network).
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { Relay, bech32, nevent } from '../js/relay.js';
import { renderMarkdown, repoLinkResolver } from '../js/markdown.js';
import {
  BOT, CLOCK_SKEW_SECONDS, STALE_STATUS_SECONDS, STATUS_D, STATUS_KIND,
  buckets, overallState, parse, safeImage, statusFrom,
} from '../js/model.js';
import { eventId, verifyEvent, wellFormed } from '../js/verify.js';
import { schnorr } from '../vendor/noble-secp256k1-3.2.0/index.js';

const here = new URL('.', import.meta.url);
const events = JSON.parse(readFileSync(new URL('fixtures/events.json', here), 'utf8'));

// ---- vendored library ---------------------------------------------------------

test('the vendored @noble/secp256k1 is the recorded file', () => {
  const expected = {
    'index.js': 'ba5aadb469e9208f2da1c9878ab6bb93d2c894f84e6c7ebf9dbf9462741b9fb7',
    LICENSE: '394c2e6e5552e5dba202bee6390b9d6aa2754d657f5b9869e83b3d265a315501',
  };
  for (const [name, hash] of Object.entries(expected)) {
    const data = readFileSync(new URL(`../vendor/noble-secp256k1-3.2.0/${name}`, here));
    assert.equal(createHash('sha256').update(data).digest('hex'), hash, name);
  }
  const readme = readFileSync(new URL('../README.md', here), 'utf8');
  for (const hash of Object.values(expected)) assert.ok(readme.includes(hash), 'README records ' + hash);
});

// ---- event verification ---------------------------------------------------------

test('real bot posts verify', async () => {
  assert.ok(events.length >= 3);
  for (const e of events) {
    assert.equal(e.pubkey, BOT);
    assert.equal(await eventId(e), e.id);
    assert.equal(await verifyEvent(e), true, e.id);
  }
});

test('changed posts do not verify', async () => {
  const e = events[0];
  const flip = (hex) => (hex[0] === '0' ? '1' : '0') + hex.slice(1);
  const changed = [
    { ...e, content: e.content + ' ' },
    { ...e, created_at: e.created_at + 1 },
    { ...e, tags: [...e.tags, ['t', '地震']] },
    { ...e, kind: 0 },
    { ...e, id: flip(e.id) },
    { ...e, sig: flip(e.sig) },
    { ...e, pubkey: flip(e.pubkey) },
  ];
  for (const c of changed) assert.equal(await verifyEvent(c), false);
});

test('malformed events are rejected without throwing', async () => {
  const e = events[0];
  const bad = [
    null, 1, 'x', [], {},
    { ...e, id: e.id.toUpperCase() },
    { ...e, sig: e.sig.slice(2) },
    { ...e, created_at: '1' },
    { ...e, created_at: 1.5 },
    { ...e, kind: -1 },
    { ...e, content: null },
    { ...e, tags: 'x' },
    { ...e, tags: [['t', 1]] },
    { ...e, tags: [[]] },
    { ...e, content: 'x'.repeat(70000) },
  ];
  for (const b of bad) {
    assert.equal(wellFormed(b), false);
    assert.equal(await verifyEvent(b), false);
  }
});

// ---- image URLs ---------------------------------------------------------------------

test('only https image-service URLs are kept', () => {
  const ok = [
    'https://shirasu-images.yabu.me/v5/k1/a.b.w1.webp',
    'https://shirasu-images.vercel.app/v4/k1/a.b.png',
  ];
  for (const u of ok) assert.equal(safeImage(u), u);
  const bad = [
    'javascript:alert(1)', 'JAVASCRIPT:alert(1)', 'data:image/png;base64,AAAA', 'http://shirasu-images.yabu.me/x.png',
    'https://evil.example/x.png', 'https://shirasu-images.yabu.me.evil.example/x.png', 'https://user@shirasu-images.yabu.me/x.png',
    'https://shirasu-images.yabu.me:8443/x.png', '//shirasu-images.yabu.me/x.png', '/x.png', '', null, 42,
  ];
  for (const u of bad) assert.equal(safeImage(u), '', String(u));
});

test('a post with a hostile imeta URL shows no image', () => {
  const e = structuredClone(events[1]);
  const imeta = e.tags.find((t) => t[0] === 'imeta');
  imeta[1] = 'url javascript:alert(1)';
  assert.equal(parse(e).image, '');
  assert.equal(parse(events[1]).image.startsWith('https://shirasu-images.yabu.me/'), true);
  assert.equal(parse(events[2]).image.startsWith('https://shirasu-images.vercel.app/'), true);
});

test('posts parse into title, body, type and NMEA', () => {
  for (const e of events) {
    const r = parse(e);
    assert.ok(r.title && r.title !== '(本文なし)');
    assert.ok(!r.body.includes('#QZSS'));
    assert.ok(!r.body.startsWith('https://'));
    assert.ok(r.nmea.every((s) => s.startsWith('$QZQSM,')));
    assert.ok(r.type);
  }
  assert.equal(parse(events[0]).training, true);
  assert.equal(parse(events[1]).training, false);
});

// ---- status -----------------------------------------------------------------------

const testKey = new Uint8Array(32).fill(7);
const testPub = Buffer.from(schnorr.getPublicKey(testKey)).toString('hex');
async function signed(fields, key = testKey) {
  const e = { pubkey: Buffer.from(schnorr.getPublicKey(key)).toString('hex'), kind: STATUS_KIND, tags: [['d', STATUS_D]], content: '', created_at: 0, ...fields };
  e.id = await eventId(e);
  e.sig = Buffer.from(await schnorr.signAsync(Buffer.from(e.id, 'hex'), key)).toString('hex');
  return e;
}
const NOW = 1_800_000_000;
const content = (o) => JSON.stringify({ state: 'ok', last_received_at: NOW - 120, pending: 0, version: 'r8', ...o });

test('a signed status event is read', async () => {
  const e = await signed({ created_at: NOW - 60, content: content({}) });
  assert.equal(await verifyEvent(e), true);
  assert.deepEqual(statusFrom(e, NOW, testPub), { state: 'ok', last_received_at: NOW - 120, pending: 0, version: 'r8', updated_at: NOW - 60 });
  assert.equal(statusFrom(e, NOW), null, 'another key than the bot');
  const forged = { ...e, content: content({ state: 'down' }) };
  assert.equal(await verifyEvent(forged), false);
});

test('status events with the wrong kind, d, content or state are ignored', async () => {
  const cases = [
    { kind: 1, created_at: NOW, content: content({}) },
    { tags: [['d', 'other']], created_at: NOW, content: content({}) },
    { tags: [], created_at: NOW, content: content({}) },
    { created_at: NOW, content: 'not json' },
    { created_at: NOW, content: 'null' },
    { created_at: NOW, content: content({ state: 'fine' }) },
  ];
  for (const c of cases) assert.equal(statusFrom(await signed(c), NOW, testPub), null, JSON.stringify(c));
  const odd = statusFrom(await signed({ created_at: NOW, content: content({ pending: -1, last_received_at: 'x', version: 5 }) }), NOW, testPub);
  assert.deepEqual([odd.pending, odd.last_received_at, odd.version], [null, null, '']);
});

test('the clock skew allowance bounds future status times', async () => {
  const within = await signed({ created_at: NOW + CLOCK_SKEW_SECONDS, content: content({}) });
  const beyond = await signed({ created_at: NOW + CLOCK_SKEW_SECONDS + 1, content: content({}) });
  assert.ok(statusFrom(within, NOW, testPub));
  assert.equal(statusFrom(beyond, NOW, testPub), null);
  const future = await signed({ created_at: NOW, content: content({ last_received_at: NOW + CLOCK_SKEW_SECONDS + 60 }) });
  assert.equal(statusFrom(future, NOW, testPub).last_received_at, null);
});

test('status older than 15 minutes is unknown', () => {
  const s = { state: 'degraded', updated_at: NOW - STALE_STATUS_SECONDS };
  assert.equal(overallState(s, NOW), 'degraded');
  assert.equal(overallState({ ...s, updated_at: NOW - STALE_STATUS_SECONDS - 1 }, NOW), 'unknown');
  assert.equal(overallState(null, NOW), 'unknown');
});

// ---- activity buckets ---------------------------------------------------------------

test('buckets end on whole hours and include their start only', () => {
  const now = 1_800_003_000;                       // 50 minutes into an hour
  const end = Math.ceil(now / 3600) * 3600;
  const b = buckets([end - 3600, end - 1, end - 3601, end], now);
  assert.equal(b.length, 72);
  assert.equal(b[71].from, end - 3600);
  assert.equal(b[71].count, 2);
  assert.equal(b[70].count, 1);
  assert.equal(b.reduce((a, x) => a + x.count, 0), 3, 'a time at the end is outside');
  assert.equal(buckets([], now, { size: 3 }).length, 24);
});

test('buckets before the loaded history are gaps', () => {
  const now = 1_800_000_000;
  const covered = now - 10 * 3600;
  const b = buckets([covered], now, { coveredSince: covered });
  const firstFull = b.findIndex((x) => x.from >= covered);
  assert.ok(b.slice(0, firstFull).every((x) => x.gap));
  assert.ok(b.slice(firstFull).every((x) => !x.gap));
  assert.ok(buckets([], now).every((x) => !x.gap));
});

// ---- relay client -----------------------------------------------------------------------

class FakeSocket {
  static all = [];
  constructor(url) { this.url = url; this.readyState = 0; this.sent = []; FakeSocket.all.push(this); }
  send(data) { this.sent.push(JSON.parse(data)); }
  open() { this.readyState = 1; this.onopen(); }
  message(data) { this.onmessage({ data: typeof data === 'string' ? data : JSON.stringify(data) }); }
  drop() { this.readyState = 3; this.onclose(); }
}
const latest = () => FakeSocket.all.at(-1);
const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));
const relay = (opts = {}) => new Relay('wss://relay.test', { WebSocketImpl: FakeSocket, baseDelay: 1, random: () => 0, ...opts });

test('reconnects re-send subscriptions with their current filters', async () => {
  const r = relay();
  latest().open();
  let since = 100;
  const id = r.sub(() => [{ kinds: [1], since }]);
  assert.deepEqual(latest().sent.at(-1), ['REQ', id, { kinds: [1], since: 100 }]);
  since = 500;                                     // cursor moved forward
  latest().drop();
  await tick();
  latest().open();
  assert.deepEqual(latest().sent.at(-1), ['REQ', id, { kinds: [1], since: 500 }]);
});

test('CLOSED reaches the caller and the subscription is not re-sent', async () => {
  const r = relay();
  latest().open();
  const closed = [];
  const id = r.sub([{ kinds: [1] }], { onClosed: (reason) => closed.push(reason) });
  latest().message(['CLOSED', id, 'rate-limited: slow down']);
  assert.deepEqual(closed, ['rate-limited: slow down']);
  latest().drop();
  await tick();
  latest().open();
  assert.equal(latest().sent.length, 0);
});

test('bad messages and failing handlers do not stop other subscriptions', () => {
  const r = relay();
  latest().open();
  const got = [];
  const bad = r.sub([{}], { onEvent: () => { throw new Error('boom'); } });
  const good = r.sub([{}], { onEvent: (e) => got.push(e) });
  const quiet = console.error;
  console.error = () => {};
  try {
    for (const m of ['not json', '{}', '[]', '[1,2]', JSON.stringify(['EVENT', 'nope', {}]), JSON.stringify(['EVENT', bad, { a: 1 }])]) latest().message(m);
  } finally {
    console.error = quiet;
  }
  latest().message(['EVENT', good, { a: 2 }]);
  assert.deepEqual(got, [{ a: 2 }]);
});

test('fetch tells a complete answer from a refusal, a timeout and a drop', async () => {
  const r = relay();
  latest().open();
  let p = r.fetch([{}]);
  let id = latest().sent.at(-1)[1];
  latest().message(['EVENT', id, { n: 1 }]);
  latest().message(['EOSE', id]);
  assert.deepEqual(await p, { events: [{ n: 1 }], end: 'eose', reason: '' });
  assert.deepEqual(latest().sent.at(-1), ['CLOSE', id]);

  p = r.fetch([{}]);
  id = latest().sent.at(-1)[1];
  latest().message(['CLOSED', id, 'blocked']);
  assert.deepEqual(await p, { events: [], end: 'closed', reason: 'blocked' });

  assert.equal((await r.fetch([{}], 10)).end, 'timeout');

  p = r.fetch([{}]);
  latest().drop();
  assert.equal((await p).end, 'disconnected');
});

test('reconnect delays grow, are capped and jittered', () => {
  const lo = relay({ random: () => 0, baseDelay: 1000 });
  const hi = relay({ random: () => 0.999, baseDelay: 1000 });
  assert.equal(lo.retryDelay(), 500);
  assert.equal(hi.retryDelay(), 1499);
  lo.attempt = hi.attempt = 10;
  assert.equal(lo.retryDelay(), 15000);
  assert.equal(hi.retryDelay(), 44970);            // 30 s base × jitter
});

test('nevent and npub match known values', () => {
  assert.equal(bech32('npub', BOT), 'npub1qzqsm64qe0ju82kdlxk6ual5f57rcdfxt9kg9e6x0t8kjzgtlz6s3ufm9a');
  assert.equal(
    nevent('7f3bbfe5ab3f1bf07d22600e2f7286f39489c1cce1957452d5f914816df6bbbf', 'wss://yabu.me', BOT),
    'nevent1qqs87waluk4n7xls053xqr30w2r089yfc8xwr9t52t2lj9ypdhmth0cpp4mhxue69uhhjctzw5hx6egzyqqgzr025r97tsa2ehu6mtnh73xnc0p4yevkeqh8geav76gfp0ut2c8wkex',
  );
});

// ---- licenses page ---------------------------------------------------------------------

test('licenses/README.md renders fully, with every link absolute', () => {
  const src = readFileSync(new URL('../../licenses/README.md', here), 'utf8');
  const { html, headings } = renderMarkdown(src, { resolveLink: repoLinkResolver('https://github.com/ikuradon/shirasu') });
  assert.ok(headings.some((h) => h.level === 2));
  assert.ok(!/<p>\|/.test(html), 'a table row left as text');
  assert.ok(!/\]\(/.test(html), 'a link left as text');
  const hrefs = [...html.matchAll(/href="([^"]+)"/g)].map((m) => m[1]);
  assert.ok(hrefs.length > 10);
  for (const h of hrefs) assert.match(h, /^https:\/\//);
  assert.ok(hrefs.includes('https://github.com/ikuradon/shirasu/blob/main/LICENSE'));
  assert.ok(hrefs.includes('https://github.com/ikuradon/shirasu/blob/main/licenses/pyserial-3.5-LICENSE.txt'));
});

test('markdown escapes HTML and keeps links on the repository', () => {
  const { html } = renderMarkdown('<script>x</script> [a](javascript:alert(1)) `<b>`', { resolveLink: repoLinkResolver('https://github.com/o/r') });
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('href="javascript:'));
  assert.ok(html.includes('&lt;b&gt;'));
});
