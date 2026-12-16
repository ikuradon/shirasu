// Tests for the site's logic with fixed local data (no network).
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { Relay, bech32, decodeNevent, decodeNote, nevent } from '../js/relay.js';
import { areaNames, loadPost, noteHash, parseTarget, permalinkSearch } from '../js/permalink.js';
import { renderMarkdown, repoLinkResolver } from '../js/markdown.js';
import {
  BOT, CHANNEL, CLOCK_SKEW_SECONDS, STALE_STATUS_SECONDS, STATUS_D, STATUS_KIND,
  buckets, copyKey, isChannelOnly, isPost, isRead, isTraining, overallState, parse, postFilter, postKinds, safeImage, statusFrom,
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

// ---- the NIP-28 channel -------------------------------------------------------------

const CHANNEL_ID = 'ab'.repeat(32);
const copy = (e, channel = CHANNEL_ID) => ({ ...e, kind: 42, tags: [['e', channel, 'wss://yabu.me', 'root'], ...e.tags] });

test('without a channel the page reads kind 1 only, as before', () => {
  assert.deepEqual(postKinds(null), [1]);
  assert.deepEqual(postKinds(), CHANNEL ? [1, 42] : [1]);   // whatever CHANNEL is set to
  assert.equal(isPost(events[1], null), true);
  assert.equal(isPost(copy(events[0]), null), false);
});

test('with a channel every kind 42 posted in it is a post', () => {
  const [drill, normal] = events;
  assert.deepEqual(postKinds(CHANNEL_ID), [1, 42]);
  assert.equal(isPost(normal, CHANNEL_ID), true);
  assert.equal(isPost(copy(drill), CHANNEL_ID), true);
  assert.equal(isPost(copy(normal), CHANNEL_ID), true);
  assert.equal(parse(copy(drill)).training, true);
  assert.equal(parse(copy(drill)).kind, 42);
  assert.deepEqual(parse(copy(drill)).map, parse(drill).map);
  assert.equal(isPost(copy(drill, 'cd'.repeat(32)), CHANNEL_ID), false);   // another channel
  const reply = { ...copy(drill), tags: copy(drill).tags.map((t) => (t[0] === 'e' ? [...t.slice(0, 3), 'reply'] : t)) };
  assert.equal(isPost(reply, CHANNEL_ID), false);
  // NIP-28 reply: the root and a second e tag marked reply. The bot never replies; not a post.
  const answer = { ...copy(drill), tags: [...copy(drill).tags, ['e', 'cd'.repeat(32), '', 'reply']] };
  assert.equal(isPost(answer, CHANNEL_ID), false);
  // The root found by its marker, wherever it is.
  const moved = { ...drill, kind: 42, tags: [...drill.tags, ['e', CHANNEL_ID, '', 'root']] };
  assert.equal(isPost(moved, CHANNEL_ID), true);
  assert.equal(isPost({ ...drill, kind: 42 }, CHANNEL_ID), false); // no channel tag
  assert.equal(isPost({ ...drill, kind: 40 }, CHANNEL_ID), false);
});

test('the page asks for and checks the kinds of its channel setting', () => {
  assert.deepEqual(postFilter({ since: 5 }, null), { kinds: [1], authors: [BOT], since: 5 });
  assert.deepEqual(postFilter({ limit: 3, until: 9 }, CHANNEL_ID), { kinds: [1, 42], authors: [BOT], limit: 3, until: 9 });
  const [drill] = events;
  assert.equal(isRead(drill, { channel: null }), true);
  assert.equal(isRead(copy(drill), { channel: null }), false);
  assert.equal(isRead(copy(drill), { channel: CHANNEL_ID }), true);
  assert.equal(isRead({ ...drill, kind: 40 }, { channel: CHANNEL_ID }), false);
  assert.equal(isRead({ ...drill, pubkey: 'ff'.repeat(32) }, { channel: CHANNEL_ID }), false);
  assert.equal(isRead(null), false);
});

test('the machine flag alone also marks a training post, as the receiver decides it', () => {
  const [, normal] = events;
  const flagged = { ...copy(normal), tags: [...copy(normal).tags.filter((t) => !(t[0] === 't' && t[1] === '訓練')),
    ['L', 'shirasu.flag'], ['l', 'training', 'shirasu.flag']] };
  assert.equal(isTraining(flagged.tags), true);
  assert.equal(isPost(flagged, CHANNEL_ID), true);
  assert.equal(parse(flagged).training, true);
  assert.equal(isTraining([['l', 'training', 'other'], ['l', 'test', 'shirasu.flag']]), false);
});

test('a channel-only repeat is shown, and not as training', () => {
  const [, normal] = events;
  const flagged = { ...normal, tags: [...normal.tags, ['L', 'shirasu.flag'], ['l', 'channel-only', 'shirasu.flag']] };
  const repeat = copy(flagged);
  assert.equal(isChannelOnly(repeat.tags), true);
  assert.equal(isPost(repeat, CHANNEL_ID), true);
  assert.equal(isPost(repeat, null), false);
  assert.equal(parse(repeat).training, false);
  assert.equal(isPost(copy(flagged, 'cd'.repeat(32)), CHANNEL_ID), false);
  assert.equal(isChannelOnly([['l', 'channel-only', 'other'], ['t', 'channel-only']]), false);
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

// ---- feed: only verified posts claim an id --------------------------------------------

import { Feed, nextPage } from '../js/feed.js';
import { createVerifier } from '../js/verifier.js';

/** A verifier whose answers the test releases one by one, in any order. */
function controlledVerifier() {
  const calls = [];
  const verify = (e) => new Promise((resolve) => calls.push({ e, resolve }));
  return { verify, calls };
}
const feedWith = (verify) => new Feed({ verify, accept: (e) => wellFormed(e) && e.pubkey === BOT && e.kind === 1, parse });

test('a mixed page of real signatures: a copy and its post are one, the rest is read', async () => {
  const at = 1_800_000_000;
  const note = (fields) => signed({ kind: 1, tags: [['t', 'qzss']], content: '通報', created_at: at, ...fields });
  const root = ['e', CHANNEL_ID, 'wss://yabu.me', 'root'];
  const normal = await note({});
  const normalCopy = await note({ kind: 42, tags: [root, ['t', 'qzss']] });
  const drill = await note({ kind: 42, tags: [root, ['t', 'qzss'], ['t', '訓練']], content: '訓練', created_at: at - 1 });
  const elsewhere = await note({ kind: 42, tags: [['e', 'cd'.repeat(32), '', 'root'], ['t', '訓練']], created_at: at - 2 });
  const strangerKeyed = await signed({ kind: 1, tags: [], content: '別人', created_at: at }, new Uint8Array(32).fill(9));
  const forged = { ...drill, content: '改ざん' };
  const feed = new Feed({
    verify: verifyEvent,
    accept: (e) => wellFormed(e) && isRead(e, { author: testPub, channel: CHANNEL_ID }),
    show: (e) => isPost(e, CHANNEL_ID),
    parse,
  });
  const shown = [];
  for (const e of [normal, normalCopy, forged, drill, elsewhere, strangerKeyed]) shown.push(await feed.add(e));
  assert.deepEqual(shown.map((r) => r?.id ?? null), [normal.id, null, null, drill.id, null, null]);
  assert.equal(feed.rejected, 1);                                    // the forged one
  assert.deepEqual([...feed.events.keys()], [normal.id, drill.id]);
  // Read but not listed: the copy and the other channel's post still tell how far the page reached.
  assert.equal(feed.verifiedAt(normalCopy.id), at);
  assert.equal(feed.verifiedAt(elsewhere.id), at - 2);
  assert.equal(feed.verifiedAt(strangerKeyed.id), undefined);
  assert.equal(await feed.add(normalCopy), null);                    // read once
});

test('a full page of posts that are not shown still moves the cursor on', async () => {
  const until = 1_800_000_000;
  const other = ['e', 'cd'.repeat(32), '', 'root'];
  const page = await Promise.all([0, 1, 2].map((i) => signed({ kind: 42, tags: [other, ['t', 'qzss']], content: `別の${i}`, created_at: until - i })));
  const feed = new Feed({
    verify: verifyEvent,
    accept: (e) => wellFormed(e) && isRead(e, { author: testPub, channel: CHANNEL_ID }),
    show: (e) => isPost(e, CHANNEL_ID),
    parse,
  });
  await Promise.all(page.map((e) => feed.add(e)));
  assert.equal(feed.events.size, 0);
  const times = page.filter((e) => feed.verifiedAt(e.id) === e.created_at).map((e) => e.created_at);
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', times, maxLimit: 500 }), {
    until: until - 2, done: false, error: false, skipped: null, retry: null,
  });
});

test('an invalid copy with other tags, checked first, does not hide the real post', async () => {
  const real = events[1];
  const forged = { ...real, tags: [...real.tags, ['t', '地震']] };    // same id, sig and content; other tags
  for (const order of [['forged', 'real'], ['real', 'forged']]) {
    const { verify, calls } = controlledVerifier();
    const feed = feedWith(verify);
    const pForged = feed.add(forged);
    const pReal = feed.add(real);
    assert.equal(calls.length, 2, 'both candidates are checked, nothing is dropped before verification');
    const answers = { forged: () => calls[0].resolve(false), real: () => calls[1].resolve(true) };
    for (const who of order) { answers[who](); await tick(0); }
    assert.equal(await pForged, null);
    assert.equal((await pReal).id, real.id);
    await feed.settled();
    assert.equal(feed.events.size, 1);
    assert.deepEqual(feed.events.get(real.id).type, parse(real).type);
    assert.equal(feed.rejected, 1);
  }
});

test('real verification: a forged copy first, then the real post, shows the real one once', async () => {
  const real = events[1];
  const feed = feedWith(verifyEvent);
  const results = await Promise.all([
    feed.add({ ...real, tags: [['t', 'qzss']] }),
    feed.add({ ...real, content: real.content.replace('発表', '偽の発表') }),
    feed.add(real),
    feed.add(structuredClone(real)),                                  // identical copy: checked once
  ]);
  assert.deepEqual(results.map((r) => r && r.id), [null, null, real.id, null]);
  assert.equal(feed.events.size, 1);
  assert.equal(feed.rejected, 2);
  assert.equal(await feed.add(real), null, 'already shown');
});

test('identical copies are verified once; a verifier error counts as a rejection', async () => {
  const { verify, calls } = controlledVerifier();
  const feed = feedWith(verify);
  const a = feed.add(events[0]);
  const b = feed.add(structuredClone(events[0]));
  assert.equal(calls.length, 1);
  calls[0].resolve(true);
  assert.deepEqual([(await a).id, await b], [events[0].id, null]);
  const failing = feedWith(() => Promise.reject(new Error('backend')));
  assert.equal(await failing.add(events[2]), null);
  assert.equal(failing.rejected, 1);
  assert.equal(await feedWith(verify).add({ junk: true }), null);
});

// ---- verifier: workers, deadline and fallback --------------------------------------------

class FakeWorker {
  static mode = 'answer';
  static made = 0;
  constructor() { FakeWorker.made += 1; this.terminated = false; }
  postMessage({ n, event }) {
    if (FakeWorker.mode === 'answer') setTimeout(() => this.onmessage({ data: { n, ok: event.ok } }), 1);
    if (FakeWorker.mode === 'error') setTimeout(() => this.onerror(new Event('error')), 1);
    // 'silent': never answers
  }
  terminate() { this.terminated = true; }
}

test('the verifier uses workers when they answer', async () => {
  FakeWorker.mode = 'answer';
  let fellBack = 0;
  const verify = createVerifier({ size: 2, WorkerImpl: FakeWorker, timeoutMs: 1000, fallback: async () => { fellBack += 1; return false; } });
  assert.deepEqual(await Promise.all([verify({ ok: true }), verify({ ok: false }), verify({ ok: true })]), [true, false, true]);
  assert.equal(fellBack, 0);
  assert.equal(verify.usingWorkers(), true);
});

test('a silent worker hands every waiting request to the fallback after the deadline', async () => {
  FakeWorker.mode = 'silent';
  const seen = [];
  const verify = createVerifier({ size: 2, WorkerImpl: FakeWorker, timeoutMs: 20, fallback: async (e) => { seen.push(e.n); return e.n % 2 === 0; } });
  const started = Date.now();
  const results = await Promise.all([1, 2, 3].map((n) => verify({ n })));
  assert.deepEqual(results, [false, true, false]);
  assert.deepEqual(seen.sort(), [1, 2, 3]);
  assert.ok(Date.now() - started < 1000);
  assert.equal(verify.usingWorkers(), false);
  assert.equal(await verify({ n: 4 }), true, 'later requests go straight to the fallback');
});

test('a worker error, a missing Worker or a throwing constructor fall back', async () => {
  FakeWorker.mode = 'error';
  const fallback = async () => true;
  let verify = createVerifier({ size: 1, WorkerImpl: FakeWorker, timeoutMs: 1000, fallback });
  assert.equal(await verify({}), true);
  assert.equal(verify.usingWorkers(), false);
  verify = createVerifier({ WorkerImpl: undefined, fallback });
  assert.equal(await verify({}), true);
  verify = createVerifier({ WorkerImpl: function Broken() { throw new Error('blocked'); }, fallback });
  assert.equal(await verify({}), true);
  verify = createVerifier({ WorkerImpl: undefined, fallback: () => Promise.reject(new Error('x')) });
  assert.equal(await verify({}), false);
});

test('each worker is watched on its own: a silent one is retired while the others go on', async () => {
  let made = 0;
  class Mixed extends FakeWorker {
    constructor() { super(); this.index = made++; }
    postMessage({ n, event }) {
      // The second worker never answers; the first keeps answering.
      if (this.index === 0) setTimeout(() => this.onmessage({ data: { n, ok: event.ok } }), 1);
    }
  }
  const fellBack = [];
  const verify = createVerifier({ size: 2, WorkerImpl: Mixed, timeoutMs: 30, fallback: async (e) => { fellBack.push(e.i); return e.ok; } });
  // Requests alternate between the workers; the answering worker's progress must not hide the silent one.
  const first = [0, 1, 2, 3].map((i) => verify({ i, ok: i !== 2 }));
  assert.deepEqual(await Promise.all(first), [true, true, false, true]);
  assert.deepEqual(fellBack.sort(), [1, 3], 'only the silent worker\'s requests were verified on the main thread');
  assert.equal(verify.workerCount(), 1);
  assert.equal(verify.usingWorkers(), true);
  // Later requests go to the worker that is left.
  assert.deepEqual(await Promise.all([verify({ i: 4, ok: true }), verify({ i: 5, ok: false })]), [true, false]);
  assert.deepEqual(fellBack.sort(), [1, 3]);
});

test('a slow but moving queue is not cut off by the deadline', async () => {
  class SlowWorker extends FakeWorker {
    postMessage({ n }) { setTimeout(() => this.onmessage({ data: { n, ok: true } }), 8 * n); }
  }
  let fellBack = 0;
  const verify = createVerifier({ size: 1, WorkerImpl: SlowWorker, timeoutMs: 40, fallback: async () => { fellBack += 1; return false; } });
  // 8 requests answered every ~8 ms: 64 ms in all, longer than the 40 ms deadline, but always moving.
  const results = await Promise.all(Array.from({ length: 8 }, () => verify({})));
  assert.ok(results.every(Boolean));
  assert.equal(fellBack, 0);
});

// ---- paging back -------------------------------------------------------------------------

test('older pages: only a short EOSE page is the end', () => {
  const until = 1000;
  const page = (fields) => ({ until, done: false, error: false, skipped: null, retry: null, ...fields });
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', times: [990, 980] }), page({ until: 980, done: true }));
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', times: [] }), page({ done: true }));
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', times: [1000, 995, 990] }), page({ until: 990 }));
  for (const end of ['timeout', 'closed', 'disconnected']) {
    assert.deepEqual(nextPage({ until, limit: 3, end, times: [] }), page({ error: true }));
  }
});

test('a full page of one second steps back and reports that second as not fully loaded', () => {
  const until = 1000;
  // More posts than the relay's limit in the second 1000: the rest of that second cannot be read.
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', times: [1000, 1000, 1000] }),
    { until: 999, done: false, error: false, skipped: 1000, retry: null });
  const bars = buckets([], 3 * 3600, { hours: 3, skipped: [3600 + 5] });
  assert.deepEqual(bars.map((b) => b.partial), [false, true, false]);
});

test('a small page filled by one second asks again with the full page before reporting it', () => {
  // 120 posts in the second 1000, then older ones: "さらに読み込む" asks for 100 at a time.
  const posts = [...Array.from({ length: 120 }, () => 1000), ...Array.from({ length: 50 }, (_, i) => 999 - i)];
  const relay = (until, limit) => posts.filter((t) => t <= until).slice(0, limit);
  let until = 1000;
  let limit = 100;
  const seen = [];
  const skipped = [];
  for (let pages = 0; pages < 10; pages++) {
    const got = relay(until, limit);
    seen.push(...got);
    const page = nextPage({ until, limit, end: 'eose', times: got, maxLimit: 500 });
    if (page.retry !== null) { limit = page.retry; continue; }
    if (page.skipped !== null) skipped.push(page.skipped);
    if (page.done) break;
    until = page.until;
    limit = 100;
  }
  // Every post of the crowded second was read with the 500 page: nothing is reported as missing.
  assert.equal(seen.filter((t) => t === 1000).length >= 120, true);
  assert.deepEqual(skipped, []);
  assert.equal(new Set(seen.filter((t) => t < 1000)).size, 50);
  // At the relay's cap, the second is reported.
  assert.deepEqual(nextPage({ until: 1000, limit: 100, end: 'eose', times: Array(100).fill(1000), maxLimit: 500 }).retry, 500);
  assert.equal(nextPage({ until: 1000, limit: 500, end: 'eose', times: Array(500).fill(1000), maxLimit: 500 }).skipped, 1000);
});

test('unverified times never move the paging cursor', () => {
  const until = 1000;
  // The relay sent a full page, but only one post verified: continue from it, not from the others.
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', count: 3, times: [995] }),
    { until: 995, done: false, error: false, skipped: null, retry: null });
  // A full page of which nothing verified cannot move on: an error to try again, not the end.
  assert.deepEqual(nextPage({ until, limit: 3, end: 'eose', count: 3, times: [] }),
    { until, done: false, error: true, skipped: null, retry: null });
  // A short page is the end even when some of it failed verification.
  assert.equal(nextPage({ until, limit: 3, end: 'eose', count: 2, times: [990] }).done, true);
});

test('paging back through a relay that caps limit at 500 (strfry) reads every post', () => {
  // 1700 posts, newest first; 300 of them share one second across a page boundary.
  const posts = [];
  let t = 2_000_000;
  for (let i = 0; i < 1700; i++) {
    if (i < 400 || i >= 700) t -= 7;
    posts.push({ id: `p${i}`, created_at: t });
  }
  const strfry = ({ until, limit }) => posts.filter((p) => p.created_at <= until).slice(0, Math.min(limit, 500));
  const seen = new Set();
  let until = posts[0].created_at;
  let pages = 0;
  for (;;) {
    const got = strfry({ until, limit: 500 });
    got.forEach((p) => seen.add(p.id));
    const page = nextPage({ until, limit: 500, end: 'eose', times: got.map((p) => p.created_at) });
    pages += 1;
    if (page.done) break;
    until = page.until;
    assert.ok(pages < 20, 'paging makes progress');
  }
  assert.equal(seen.size, posts.length);
  // Why the page asks for at most 500: asking 1500 and getting the capped 500 would look like the end.
  const capped = strfry({ until: posts[0].created_at, limit: 1500 });
  assert.equal(capped.length, 500);
  assert.equal(nextPage({ until: posts[0].created_at, limit: 1500, end: 'eose', times: capped.map((p) => p.created_at) }).done, true);
});

test('events may carry up to 256 tags', async () => {
  const withTags = (n) => ({ ...events[0], tags: Array.from({ length: n }, (_, i) => ['m', String(i)]) });
  assert.equal(wellFormed(withTags(256)), true);
  assert.equal(wellFormed(withTags(257)), false);
  // A signed event with 256 tags verifies; with 257 it is rejected before any crypto.
  const ok = await signed({ kind: 1, created_at: NOW, content: 'x', tags: withTags(256).tags });
  assert.equal(await verifyEvent(ok), true);
  const over = await signed({ kind: 1, created_at: NOW, content: 'x', tags: withTags(257).tags });
  assert.equal(await verifyEvent(over), false);
});

test('area hashtags after the type do not change the type', () => {
  const e = structuredClone(events[0]);
  const type = parse(e).type;
  e.tags = e.tags.filter((t) => t[0] !== 't');
  for (const value of ['qzss', '東京都', '神奈川県', type, '訓練']) e.tags.push(['t', value]);
  assert.equal(parse(e).type, type);
  assert.equal(parse(e).training, true);
  e.tags = e.tags.filter((t) => t[0] !== 't');
  for (const value of ['qzss', '全国', 'jアラート']) e.tags.push(['t', value]);
  assert.equal(parse(e).type, 'jアラート');
});

// ---- a post and its channel copy are one -----------------------------------------

const root = ['e', CHANNEL_ID, 'wss://yabu.me', 'root'];
const channelFeed = () => new Feed({
  verify: async () => true,
  accept: (e) => wellFormed(e) && isRead(e, { channel: CHANNEL_ID }),
  show: (e) => isPost(e, CHANNEL_ID),
  parse,
});

test('a kind 1 post and its channel copy are one post, the kind 1, in either order', async () => {
  const [drill] = events;
  const twin = { ...drill, id: 'ab'.repeat(32), kind: 42, tags: [root, ...drill.tags, ['t', '訓練']] };
  assert.equal(copyKey(twin), copyKey(drill));
  for (const order of [[drill, twin], [twin, drill]]) {
    const feed = channelFeed();
    const results = [];
    for (const e of order) results.push(await feed.add(e));
    assert.deepEqual([...feed.events.keys()], [drill.id]);
    assert.deepEqual([...feed.posts.keys()].sort(), [drill.id, twin.id].sort(), 'both stay reachable by id');
    if (order[0] === twin) {
      assert.equal(results[1].replaced, twin.id, 'the replaced id is returned');
      assert.equal(feed.version, 2, 'a replacement is a change although the count is the same');
    } else {
      assert.equal(results[1], null);
      assert.equal(feed.version, 1);
    }
    assert.equal(feed.verifiedAt(twin.id), twin.created_at, 'the copy was read, for paging');
    assert.equal(feed.shownFor(twin.id), drill.id, 'the copy leads to the post shown');
    assert.equal(feed.shownFor('00'.repeat(32)), undefined);
  }
});

test('a kind 42 without a kind 1 is shown; other authors, times or texts are not its copies', async () => {
  const [drill] = events;
  const only = { ...drill, id: 'cd'.repeat(32), kind: 42, tags: [root, ...drill.tags] };
  const feed = channelFeed();
  assert.equal((await feed.add(only)).id, only.id);
  assert.deepEqual([...feed.events.values()].map((r) => r.kind), [42]);
  const later = { ...only, id: 'ee'.repeat(32), created_at: only.created_at + 1 };
  const other = { ...only, id: 'ef'.repeat(32), content: only.content + ' ' };
  await feed.add(later);
  await feed.add(other);
  assert.equal(feed.events.size, 3);
  assert.equal(copyKey({ ...only, pubkey: 'ff'.repeat(32) }) === copyKey(only), false);
});

// ---- the permanent page -----------------------------------------------------------

test('nevent and note: the kind goes in TLV 3, and the parts are read back', () => {
  const id = events[0].id;
  const plain = nevent(id, 'wss://yabu.me', BOT);
  assert.deepEqual(decodeNevent(plain), { id, author: BOT, kind: null });
  const channel = nevent(id, 'wss://yabu.me', BOT, 42);
  assert.deepEqual(decodeNevent(channel), { id, author: BOT, kind: 42 });
  assert.notEqual(channel, plain);
  assert.equal(decodeNote(bech32('note', id)), id);
  assert.equal(decodeNevent(plain.slice(0, -1) + (plain.endsWith('q') ? 'p' : 'q')), null, 'a broken checksum');
  assert.equal(decodeNevent(bech32('note', id)), null, 'another prefix');
  assert.equal(decodeNevent('nevent1'), null);
});

test('the e of a link names a post by nevent, note or hex, and an nevent must name the bot', () => {
  const id = events[0].id;
  assert.deepEqual(parseTarget(id), { id });
  assert.deepEqual(parseTarget(bech32('note', id)), { id });
  assert.deepEqual(parseTarget(`nostr:${nevent(id, 'wss://yabu.me', BOT)}`), { id });
  assert.deepEqual(parseTarget(nevent(id, 'wss://yabu.me', BOT, 42)), { id });
  assert.deepEqual(parseTarget(nevent(id, 'wss://yabu.me', 'ff'.repeat(32))), { error: 'author' });
  for (const bad of ['', 'abc', id.toUpperCase(), 'note1zzz', 'npub1' + 'q'.repeat(50)]) assert.deepEqual(parseTarget(bad), { error: 'link' }, bad);
});

test('an old #note1 link names the permanent page; a permanent page keeps only e and local settings', () => {
  const note = bech32('note', events[0].id);
  assert.equal(noteHash('#' + note), note);
  assert.equal(noteHash('#reports'), null);
  assert.equal(noteHash('#note1broken'), null);
  const s = new URLSearchParams(permalinkSearch('?type=地震&q=a&period=6h&area=x&theme=dark&map=sample', note));
  assert.deepEqual([...s.keys()].sort(), ['e', 'map', 'theme']);
  assert.equal(s.get('e'), note);
});

test('a permanent page: loaded, fetched and verified, missing, bad signature, no answer', async () => {
  const post = events[1];
  const asked = [];
  const answer = (found, end = 'eose') => async (filters) => { asked.push(filters); return { events: found, end }; };
  const load = (options) => loadPost(post.id, { fetch: answer([]), verify: verifyEvent, parse, ...options });
  const known = parse(post);
  assert.deepEqual(await load({ known, fetch: () => assert.fail('a loaded post is not asked for') }), { state: 'ok', record: known });
  const ok = await load({ fetch: answer([post]) });
  assert.deepEqual([ok.state, ok.record.id], ['ok', post.id]);
  assert.deepEqual(asked.at(-1), [{ ids: [post.id], kinds: [1, 42], authors: [BOT] }]);
  assert.equal((await load({ fetch: answer([]) })).state, 'missing');
  // A post of another id, or of another author, is not the one asked for.
  assert.equal((await load({ fetch: answer([events[0], { ...post, pubkey: 'ff'.repeat(32) }]) })).state, 'missing');
  assert.equal((await load({ fetch: answer([{ ...post, content: post.content + '改' }]) })).state, 'signature');
  for (const end of ['timeout', 'disconnected']) assert.equal((await load({ fetch: answer([], end) })).state, 'timeout', end);
  assert.equal((await load({ fetch: answer([], 'closed') })).state, 'closed');
  assert.equal((await load({ fetch: answer([post], 'timeout') })).state, 'ok', 'what arrived and verifies is enough');
});

test('a permanent page takes a channel post only when it is in the bot\'s channel', async () => {
  const [drill] = events;
  const e = await signed({ kind: 42, tags: [root, ...drill.tags], content: 'チャンネル', created_at: 1_800_000_000 });
  const options = { fetch: async () => ({ events: [e], end: 'eose' }), verify: verifyEvent, parse, author: testPub, channel: CHANNEL_ID };
  assert.equal((await loadPost(e.id, options)).record.kind, 42);
  assert.equal((await loadPost(e.id, { ...options, channel: 'cd'.repeat(32) })).state, 'missing');
});

test('area names come from the map data, wide areas as their members, unknown codes as codes', () => {
  const map = { areas: [{ system: 'marine', code: '1', level: null }, { system: 'pref', code: '13', level: null }, { system: 'nwpt', code: '7', level: null }],
    volcanoes: [{ code: '506' }] };
  const names = { 'marine:2': '沖合A', 'marine:3': '沖合B', 'pref:13': '東京都', 'volcano:506': '桜島' };
  assert.deepEqual(areaNames(map, { marine: { 1: ['2', '3'] } }, (s, c) => names[`${s}:${c}`] || null),
    ['沖合A', '沖合B', '東京都', 'コード 7', '桜島']);
  assert.deepEqual(areaNames(null, {}, () => null), []);
});
