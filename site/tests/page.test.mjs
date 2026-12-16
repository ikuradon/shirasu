// The page in a real browser (headless Chrome, tests/browser.mjs) with the local sample data
// (?map=sample&status=sample: no relay): opening a shared link, reading out the slider, and the
// time-lapse against late posts, changed filters and a hidden tab.
// Without Chrome these tests are skipped, except in CI (CI=true), where that is a failure.
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, describe, test } from 'node:test';

import { findChrome, launch, serve } from './browser.mjs';
import { CHANNEL } from '../js/model.js';

const chrome = findChrome();
if (!chrome && process.env.CI) throw new Error('Chrome is needed for the page tests in CI (set CHROME)');
const sample = JSON.parse(readFileSync(new URL('fixtures/map-sample.json', import.meta.url), 'utf8'));

describe('the page', { skip: chrome ? false : 'no Chrome (set CHROME to run the page tests)' }, () => {
  let server;
  let browser;
  before(async () => { server = await serve(); browser = await launch(chrome); });
  after(async () => { await browser?.close(); await server?.close(); });

  const open = async (query, { ready = `document.querySelectorAll('#cards .card').length > 0`, ...options } = {}) => {
    const page = await browser.page(options);
    await page.goto(`${server.origin}/?map=sample&status=sample${query}`);
    await page.until(ready);
    return page;
  };
  const text = (sel) => `document.querySelector(${JSON.stringify(sel)})?.textContent ?? null`;
  const attr = (sel, name) => `document.querySelector(${JSON.stringify(sel)})?.getAttribute(${JSON.stringify(name)}) ?? null`;
  const cards = `document.querySelectorAll('#cards .card').length`;

  test('a shared link opens the same view and drops what does not parse', async () => {
    const page = await open('&period=6h&type=地震,津波,bogus&training=maybe&area=eew%3A46');
    assert.equal(await page.eval(attr('[data-preset="6"]', 'aria-pressed')), 'true');
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.chip[aria-pressed="true"]')].map((b) => b.dataset.type)`), ['地震', '津波']);
    assert.equal(await page.eval(attr('[data-training="all"]', 'aria-pressed')), 'true');
    // The area is chosen once the posts and the map data (read when the map comes into view) have arrived.
    await page.eval(`document.querySelector('#map-panel').scrollIntoView()`);
    await page.until(`document.querySelector('.map-side-head')?.textContent.includes('佐賀')`);
    const url = new URL(await page.eval('location.href'));
    assert.equal(url.searchParams.get('type'), '地震,津波');
    assert.equal(url.searchParams.get('training'), null);
    assert.equal(url.searchParams.get('period'), '6h');
    assert.equal(url.searchParams.get('area'), 'eew:46');
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('each thumb reads out its time, and both how far they move', async () => {
    const page = await open('&period=6h');
    assert.match(await page.eval(attr('#period-from', 'aria-valuetext')), /^\d{4}年\d{1,2}月\d{1,2}日 \d{1,2}:\d{2}から$/);
    assert.equal(await page.eval(attr('#period-to', 'aria-valuetext')), 'いままで');
    assert.equal(await page.eval(attr('#period-from', 'aria-describedby')), 'period-range');
    assert.match(await page.eval(text('#period-range')), /^つまみは\d{4}年.+からいままで、10分ごとに動きます/);
    // Page Down on the end thumb: an hour back, a fixed window, read out as a time.
    await page.eval(`document.querySelector('#period-to').focus()`);
    await page.key('PageDown', 'PageDown', 34);
    await page.until(`document.querySelector('#period-to').getAttribute('aria-valuetext').endsWith('まで')
      && document.querySelector('#period-to').getAttribute('aria-valuetext') !== 'いままで'`);
    assert.match(new URL(await page.eval('location.href')).searchParams.get('period'), /^\d+-\d+$/);
    await page.close();
  });

  test('a fixed window ending at the last ten minutes is not read out as "now"', async () => {
    const t = Math.floor(Date.now() / 1000 / 600) * 600;
    const page = await open(`&period=${t - 7200}-${t}`);
    assert.equal(await page.eval(`document.querySelector('#period-to').value`), '-600');
    assert.notEqual(await page.eval(attr('#period-to', 'aria-valuetext')), 'いままで');
    assert.doesNotMatch(await page.eval(text('#period-label')), /いま/);
    await page.close();
  });

  test('a time-lapse shows only the posts it has reached, whatever arrives meanwhile', async () => {
    const page = await open('');
    await page.eval(`document.querySelector('[data-speed="4"]').click(); document.querySelector('#play').click()`);
    await page.until(`/（[1-9]\\d*\\/\\d+件）/.test(document.querySelector('#period-label').textContent)`);
    await page.eval(`document.querySelector('#play').click()`);    // pause
    const label = await page.eval(text('#period-label'));
    const [, shown, total] = label.match(/（(\d+)\/(\d+)件）/).map(Number);
    await page.until(`${cards} === ${Math.min(shown, 30)}`);
    // A late post (verified after the play began) inside the period: neither listed nor counted.
    const late = { ...sample[0].event, id: 'f'.repeat(64) };
    await page.eval(`window.shirasuPreview.add(${JSON.stringify(late)}, { age: 5 })`);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await page.eval(text('#period-label')), label);
    assert.equal(await page.eval(cards), Math.min(shown, 30));
    assert.equal(await page.eval(`!!document.querySelector('#cards [data-id="${'f'.repeat(64)}"]')`), false);
    assert.ok(shown <= total);
    // Stopping shows the whole period again, the late post included.
    await page.eval(`document.querySelector('#play-stop').click()`);
    await page.until(`!!document.querySelector('#cards [data-id="${'f'.repeat(64)}"]')`);
    assert.equal(await page.eval(`document.querySelector('#play-stop').disabled`), true);
    await page.close();
  });

  test('changing a filter ends the time-lapse', async () => {
    const page = await open('');
    await page.eval(`document.querySelector('#play').click()`);
    await page.until(`!document.querySelector('#play-stop').disabled`);
    await page.eval(`document.querySelector('.chip[data-type="地震"]').click()`);
    await page.until(`document.querySelector('#play-stop').disabled`);
    assert.match(await page.eval(text('#play-status')), /絞り込みが変わった/);
    assert.equal(await page.eval(text('#play')), '▶ 再生');
    await page.close();
  });

  test('a hidden tab pauses the time-lapse, and it stays paused until asked', async () => {
    const page = await open('');
    await page.eval(`document.querySelector('#play').click()`);
    await page.until(`document.querySelector('#period-label').textContent.startsWith('再生中')`);
    const setHidden = (hidden) => page.eval(`Object.defineProperty(document, 'hidden', { value: ${hidden}, configurable: true });
      document.dispatchEvent(new Event('visibilitychange'))`);
    await setHidden(true);
    await page.until(`document.querySelector('#period-label').textContent.startsWith('一時停止')`);
    const paused = await page.eval(text('#period-label'));
    await setHidden(false);
    await new Promise((r) => setTimeout(r, 400));
    assert.equal(await page.eval(text('#period-label')), paused);
    await page.eval(`document.querySelector('#play').click()`);
    await page.until(`document.querySelector('#period-label').textContent.startsWith('再生中')`);
    await page.close();
  });

  test('the newest post says where it comes from, that the sample is one, and keeps the focus when replaced', async () => {
    const page = await open('');
    assert.match(await page.eval(text('#now .now-head')), /最新の受信通報.*しらす（非公式）.*見本・署名なし/s);
    assert.match(await page.eval(attr('#now button', 'aria-label')), /^見本（署名なしの手元のデータ）・しらすが受信した最新の通報（非公式）/);
    await page.eval(`document.querySelector('#now button').focus()`);
    const id = await page.eval(`window.shirasuPreview.add(${JSON.stringify({ ...sample[0].event, id: 'e'.repeat(64) })})`);
    await page.until(`document.querySelector('#now button').dataset.id === '${id}'`);
    assert.equal(await page.eval(`document.activeElement === document.querySelector('#now button')`), true);
    await page.close();
  });

  test('a post dated ahead of the clock is counted today once its time comes', async () => {
    const page = await open('');
    const today = `Number(document.querySelector('#stats-today .stats-title .muted').textContent.match(/^(\\d+)件/)[1])`;
    const before = await page.eval(today);
    await page.eval(`window.shirasuPreview.add(${JSON.stringify({ ...sample[0].event, id: 'd'.repeat(64) })}, { age: -2 })`);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await page.eval(today), before);
    await new Promise((r) => setTimeout(r, 2500));
    await page.eval(`document.querySelector('[data-preset="72"]').click()`);   // any redraw
    await page.until(`${today} === ${before + 1}`);
    await page.close();
  });

  test('the sample status beats on this machine', async () => {
    const local = await open('');
    await local.until(`document.querySelector('#beat').classList.contains('pulse')`, 4000);
    await local.close();
  });

  test('the samples work only on this machine: elsewhere the page ignores them and reads the relay', async () => {
    const page = await browser.page();
    await page.goto(`${server.origin.replace('127.0.0.1', 'shirasu.test')}/?map=sample&status=sample`);
    await new Promise((r) => setTimeout(r, 1000));
    assert.equal(await page.eval(`typeof window.shirasuPreview`), 'undefined');
    assert.equal(await page.eval(`document.querySelector('#map-sample').hidden`), true);
    assert.equal(await page.eval(`document.querySelector('#status-badge').hidden`), true);
    assert.doesNotMatch(await page.eval(text('#status-overall')), /見本/);
    assert.equal(await page.eval(`document.querySelector('#beat').dataset.state`), 'unknown');
    // The relay is being read (connecting or live), not the sample file.
    assert.notEqual(await page.eval(`document.querySelector('#live').dataset.state`), undefined);
    await page.close();
  });

  test('the URL is not rewritten when nothing changed, and the search keeps to 200 characters', async () => {
    const page = await open('&q=' + 'あ'.repeat(300), { ready: `/^0件|^$/.test(document.querySelector('#result-count').textContent) || document.querySelector('#result-count').textContent.includes('の0件')` });
    assert.equal(await page.eval(`document.querySelector('#q').maxLength`), 200);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('q'), 'あ'.repeat(200));
    await page.eval(`window.__calls = 0; const o = history.replaceState.bind(history);
      history.replaceState = (...a) => { window.__calls += 1; return o(...a); }`);
    await page.eval(`document.querySelector('[data-preset="all"]').click()`);
    await page.eval(`document.querySelector('[data-preset="all"]').click()`);
    assert.equal(await page.eval('window.__calls'), 0);
    await page.close();
  });

  // ---- the channel copy and its post ------------------------------------------------

  const copyOf = (event, id) => ({ ...event, id, kind: 42, tags: [['e', CHANNEL, 'wss://yabu.me', 'root'], ...event.tags] });

  test('a channel-only post is marked; its kind 1 takes its place, without the mark and only once', async () => {
    const page = await open('');
    const post = { ...sample[0].event, id: 'a'.repeat(64), content: 'チャンネルだけの通報' };
    const only = copyOf(post, 'b'.repeat(64));
    const has = (id) => `!!document.querySelector('#cards [data-id="${id}"]')`;
    // add() counts the age from the clock: both get the same second.
    const at = await page.eval(`Math.floor(Date.now() / 1000) - 1`);
    const add = (e) => page.eval(`window.shirasuPreview.add(${JSON.stringify(e)}, { age: Math.floor(Date.now() / 1000) - ${at} })`);
    await add(only);
    await page.until(`${has(only.id)} && document.querySelector('#cards [data-id="${only.id}"] .tag-channel')`);
    const count = await page.eval(cards);
    await page.eval(`document.querySelector('#cards [data-id="${only.id}"]').click()`);
    await add(post);
    await page.until(`${has(post.id)} && !${has(only.id)}`);
    assert.equal(await page.eval(cards), count);
    assert.equal(await page.eval(`!!document.querySelector('#cards [data-id="${post.id}"] .tag-channel')`), false);
    assert.equal(await page.eval(`document.querySelector('#now [data-id="${post.id}"]') !== null`), true);
    assert.equal(await page.eval(`document.querySelector('#detail').open`), true);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('a replacement while a time-lapse plays swaps the post in what is played', async () => {
    const page = await open('');
    const post = { ...sample[0].event, id: 'a'.repeat(64), content: '再生中に差し替える通報' };
    const only = copyOf(post, 'b'.repeat(64));
    const at = await page.eval(`Math.floor(Date.now() / 1000) - 120`);
    const add = (e) => page.eval(`window.shirasuPreview.add(${JSON.stringify(e)}, { age: Math.floor(Date.now() / 1000) - ${at} })`);
    await add(only);
    await page.eval(`document.querySelector('[data-speed="4"]').click(); document.querySelector('#play').click()`);
    await page.until(`document.querySelector('#period-label').textContent.startsWith('再生終了')`, 15000);
    const label = await page.eval(text('#period-label'));
    await page.until(`!!document.querySelector('#cards [data-id="${only.id}"]')`);
    await add(post);
    await page.until(`!!document.querySelector('#cards [data-id="${post.id}"]')`);
    assert.equal(await page.eval(`!!document.querySelector('#cards [data-id="${only.id}"]')`), false);
    assert.equal(await page.eval(text('#period-label')), label);
    await page.close();
  });
});
