// The page in a real browser (headless Chrome, tests/browser.mjs) with the local sample data
// (?map=sample&status=sample: no relay): opening a shared link, reading out the slider, and the
// time-lapse against late posts, changed filters and a hidden tab.
// Without Chrome these tests are skipped, except in CI (CI=true), where that is a failure.
// Run: node --test site/tests/
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, describe, test } from 'node:test';

import { findChrome, launch, serve } from './browser.mjs';
import { BOT, CHANNEL } from '../js/model.js';
import { bech32, nevent } from '../js/relay.js';

const chrome = findChrome();
if (!chrome && process.env.CI) throw new Error('Chrome is needed for the page tests in CI (set CHROME)');
const sample = JSON.parse(readFileSync(new URL('fixtures/map-sample.json', import.meta.url), 'utf8'));
const signed = JSON.parse(readFileSync(new URL('fixtures/events.json', import.meta.url), 'utf8'));
// A relay in the page's own WebSocket: answers every REQ with the events whose ids it asks for.
const fakeRelay = (stored) => `
  window.__asked = [];
  window.WebSocket = class {
    constructor() { this.readyState = 0; setTimeout(() => { this.readyState = 1; this.onopen?.(); }, 0); }
    send(data) {
      const [type, id, ...filters] = JSON.parse(data);
      if (type !== 'REQ') return;
      window.__asked.push(...filters);
      if (window.__refuse && filters.some((f) => f.ids)) {
        setTimeout(() => this.onmessage({ data: JSON.stringify(['CLOSED', id, 'blocked']) }), 0);
        return;
      }
      setTimeout(() => {
        for (const e of ${JSON.stringify(stored)}) {
          if (filters.some((f) => f.ids?.includes(e.id))) this.onmessage({ data: JSON.stringify(['EVENT', id, e]) });
        }
        this.onmessage({ data: JSON.stringify(['EOSE', id]) });
      }, 0);
    }
    close() {}
  };`;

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

  // Unsigned marine posts for the preview: `areas` as the receiver's `area` tags.
  const marinePost = (n, issued, areas, { title = '【海上警報】発表（通常）', training = false } = {}) => ({
    id: n.toString(16).padStart(64, 'c'), pubkey: sample[0].event.pubkey, kind: 1, created_at: 0, content: `${title}\n本文${n}`,
    tags: [['t', '海上警報'], ...(training ? [['t', '訓練']] : []), ['shirasu', '1'], ['l', 'marine', 'shirasu.type'],
      ...areas.map(([code, ...regions]) => ['area', 'marine', code, ...regions]), ['issued', String(issued)]],
  });
  const add = (page, event, age) => page.eval(`window.shirasuPreview.add(${JSON.stringify(event)}, { age: ${age} })`);
  const foldTitle = `document.querySelector('#cards [data-fold="real"] b')?.textContent`;

  test('the regular marine warnings fold into one row that opens by keyboard, each with its diff', async () => {
    const page = await open('&type=海上警報', { ready: `!!document.querySelector('#cards .fold')` });
    // The four of the sample, all of one stream.
    assert.equal(await page.eval(foldTitle), '定時の海上警報 4 件');
    assert.equal(await page.eval(cards), 0);
    assert.match(await page.eval(text('#result-count')), /の4件/);
    await add(page, marinePost(1, 1890000000, [['20', '1010', '1030']]), 40);
    await add(page, marinePost(2, 1890021600, [['20', '1010', '1050', '1110']]), 30);
    await add(page, marinePost(3, 1890021600, [['20', '1120']], { title: '【追加】【海上警報】発表（通常）' }), 20);
    // All three are drawn: the two regular ones in the fold, the 【追加】 one as a card.
    await page.until(`${foldTitle} === '定時の海上警報 6 件' && ${cards} === 1`);
    assert.match(await page.eval(text('#cards .fold-range')), /^（\d+\/\d+ \d{2}:\d{2}〜\d+\/\d+ \d{2}:\d{2}）$/);
    // Added: 1050, 1110 and the 【追加】 area 1120; gone: 1030.
    assert.equal(await page.eval(text('#cards .fold-btn .marine-diff')), '前回から +3 海域 / −1 海域');
    // The 【追加】 post stays a card of its own.
    assert.equal(await page.eval(cards), 1);
    assert.match(await page.eval(text('#cards .card h3')), /^【追加】/);

    assert.equal(await page.eval(attr('#cards [data-fold="real"]', 'aria-expanded')), 'false');
    await page.eval(`document.querySelector('#cards [data-fold="real"]').focus()`);
    for (const type of ['keyDown', 'keyUp']) {   // Enter with its character, as a keyboard sends it
      await page.call('Input.dispatchKeyEvent', { type, key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' });
    }
    await page.until(`document.querySelector('#cards [data-fold="real"]').getAttribute('aria-expanded') === 'true'`);
    assert.equal(await page.eval(`document.activeElement.dataset.fold`), 'real');
    assert.equal(await page.eval(`document.querySelectorAll('#cards .fold-cards .card').length`), 6);
    assert.equal(await page.eval(text('#cards .fold-cards .card .marine-diff')), '前回から +3 海域 / −1 海域');
    assert.match(await page.eval(attr('#cards .fold-cards .card', 'aria-label')), /前回から \+3 海域/);
    // A card inside opens like any other; a new arrival keeps the fold open.
    await page.eval(`document.querySelector('#cards .fold-cards .card').click()`);
    await page.until(`document.querySelector('#detail').open`);
    await page.eval(`document.querySelector('#detail').close()`);
    await add(page, marinePost(4, 1890043200, [['20', '1010']]), 10);
    await page.until(`${foldTitle} === '定時の海上警報 7 件'`);
    assert.equal(await page.eval(attr('#cards [data-fold="real"]', 'aria-expanded')), 'true');
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('a card folded away by a new warning leaves the focus on the fold', async () => {
    const page = await open('&type=海上警報&training=only', { ready: `!!document.querySelector('#cards .empty')` });
    assert.equal(await page.eval(cards), 0);
    await add(page, marinePost(1, 1890000000, [['20', '1010']], { training: true }), 40);
    await page.until(`${cards} === 1`);
    await page.eval(`document.querySelector('#cards .card').focus()`);
    await add(page, marinePost(2, 1890021600, [['20', '1010']], { training: true }), 30);
    await page.until(`!!document.querySelector('#cards [data-fold="training"]')`);
    assert.equal(await page.eval(`document.activeElement.dataset.fold`), 'training');
    await page.close();
  });

  test('the bars stack the marine warnings apart and say how many', async () => {
    const page = await open('');
    const labels = await page.eval(`[...document.querySelectorAll('#bars button')].filter((b) => b.querySelector('.sea')).map((b) => b.getAttribute('aria-label'))`);
    assert.ok(labels.length);
    for (const l of labels) assert.match(l, /件（うち海上警報 \d+件）/);
    assert.equal(labels.reduce((a, l) => a + Number(l.match(/うち海上警報 (\d+)件/)[1]), 0), 4);
    const colour = await page.eval(`getComputedStyle(document.querySelector('#bars .sea')).backgroundColor`);
    assert.notEqual(colour, await page.eval(`getComputedStyle(document.querySelector('#bars button.has span')).backgroundColor`));
    await page.close();
  });

  test('marine areas are muted on the map unless the marine warnings are the only type chosen', async () => {
    const page = await open('');
    await page.eval(`document.querySelector('#map-panel').scrollIntoView()`);
    await page.until(`!!document.querySelector('#map .area.sea')`);
    const look = `[document.querySelectorAll('#map .area.sea').length,
      document.querySelectorAll('#map .area.muted').length,
      document.querySelectorAll('#map .area.muted:not(.sea)').length,
      document.querySelector('#map .area.sea').style.getPropertyValue('--c'),
      document.querySelector('#map-legend [data-f="海上警報"]').style.getPropertyValue('--c')]`;
    let [sea, muted, other, colour, legend] = await page.eval(look);
    assert.deepEqual([muted, other, colour, legend], [sea, 0, 'var(--muted-marine)', 'var(--muted-marine)']);
    await page.eval(`document.querySelector('.chip[data-type="海上警報"]').click()`);
    await page.until(`!document.querySelector('#map .area.muted')`);
    [sea, muted, other, colour, legend] = await page.eval(look);
    assert.ok(sea > 0);
    assert.deepEqual([muted, colour, legend], [0, 'var(--t-海上警報)', 'var(--t-海上警報)']);
    await page.eval(`document.querySelector('.chip[data-type="地震"]').click()`);
    await page.until(`!!document.querySelector('#map .area.muted')`);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('the side list of a chosen sea area recolours with the only-marine filter', async () => {
    const page = await open('');
    await page.eval(`document.querySelector('#map-panel').scrollIntoView()`);
    await page.until(`!!document.querySelector('#map .area.sea')`);
    const key = await page.eval(`document.querySelector('#map .area.sea').dataset.key`);
    await page.eval(`document.querySelector('#map-side [data-key="${key}"]').click()`);
    const swatch = `document.querySelector('#map-side .map-items [data-f="海上警報"]')?.style.getPropertyValue('--c')`;
    await page.until(`${swatch} === 'var(--muted-marine)'`);
    await page.eval(`document.querySelector('.chip[data-type="海上警報"]').click()`);
    await page.until(`${swatch} === 'var(--t-海上警報)'`);
    await page.eval(`document.querySelector('.chip[data-type="海上警報"]').click()`);
    await page.until(`${swatch} === 'var(--muted-marine)'`);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('during a time-lapse the fold holds only the warnings played so far', async () => {
    // The sample's four marine posts: two early in the period, two near its end.
    const page = await open('&type=海上警報', { ready: `!!document.querySelector('#cards .fold')` });
    await page.eval(`document.querySelector('[data-rate="21600"]').click(); document.querySelector('#play').click()`);
    await page.until(`/（[23]\\/4件）/.test(document.querySelector('#period-label').textContent)`);
    await page.eval(`document.querySelector('#play').click()`);    // pause
    const shown = Number((await page.eval(text('#period-label'))).match(/（(\d)\/4件）/)[1]);
    await page.until(`${foldTitle} === '定時の海上警報 ${shown} 件'`);
    await page.eval(`document.querySelector('#cards [data-fold="real"]').click()`);
    assert.equal(await page.eval(cards), shown);
    await page.eval(`document.querySelector('#play-stop').click()`);
    await page.until(`${foldTitle} === '定時の海上警報 4 件'`);
    await page.close();
  });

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
    await page.eval(`document.querySelector('[data-rate="21600"]').click(); document.querySelector('#play').click()`);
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

  // ---- the permanent page (?e=) -----------------------------------------------------

  // The sample posts keep their ids; a report's `e` is the nevent of one of them.
  const sampled = sample.find((x) => x.event.tags.some((t) => t[0] === 'area'));
  const permaUrl = (value) => `&e=${value}`;
  const permaReady = `!!document.querySelector('#permalink-title')`;

  test('a sample report opens by its nevent: text, areas and links, and no list', async () => {
    const page = await open(permaUrl(nevent(sampled.event.id, 'wss://yabu.me', BOT)) + '&theme=dark&type=地震&period=6h', { ready: permaReady });
    assert.equal(await page.eval(`document.querySelector('#permalink').hidden`), false);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('[data-list]')].map((s) => s.hidden)`), [true, true, true, true]);
    const title = await page.eval(text('#permalink-title'));
    assert.equal(await page.eval('document.title'), `${title} | しらす`);
    assert.match(await page.eval(text('#permalink .perma-time')), /^投稿 \d{4}年/);
    await page.until(`!document.querySelector('#permalink-areas').hidden`);
    // The article takes the colour of its report type, not the default one.
    assert.notEqual(await page.eval(`document.querySelector('#permalink .perma').style.getPropertyValue('--c')`), '');
    assert.ok(await page.eval(`document.querySelectorAll('#permalink-areas li').length`) > 0);
    assert.doesNotMatch(await page.eval(text('#permalink-areas ul')), /コード/);
    const hrefs = await page.eval(`[...document.querySelectorAll('#permalink .detail-actions a')].map((a) => a.getAttribute('href'))`);
    assert.match(hrefs[0], /^https:\/\/yabu\.me\/nevent1/);
    assert.match(hrefs[1], /^nostr:nevent1/);
    assert.match(hrefs[2], /^https:\/\/njump\.me\/nevent1/);
    // No filters or period in the URL; the local settings stay.
    const url = new URL(await page.eval('location.href'));
    assert.deepEqual([...url.searchParams.keys()].sort(), ['e', 'map', 'status', 'theme']);
    // Back to the list, and the browser's back button returns to the report.
    await page.eval(`document.querySelector('#permalink-back').click()`);
    await page.until(`${cards} > 0 && document.querySelector('#permalink').hidden`);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('e'), null);
    await page.eval(`history.back()`);
    await page.until(`!document.querySelector('#permalink').hidden && ${permaReady}`);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('an old #note1 link opens the same page at ?e=', async () => {
    const page = await open('#' + bech32('note', sampled.event.id), { ready: permaReady });
    const url = new URL(await page.eval('location.href'));
    assert.equal(url.hash, '');
    assert.match(url.searchParams.get('e'), /^nevent1/);
    assert.equal(url.searchParams.get('map'), 'sample');
    await page.close();
  });

  test('the dialog makes the URL the report\'s page, copies that link, restores the list on close and opens the page', async () => {
    const page = await open('&period=6h');
    await page.eval(`document.querySelector('#cards .card').click()`);
    const url = new URL(await page.eval('location.href'));
    const e = url.searchParams.get('e');
    assert.match(e, /^nevent1/);
    assert.equal(url.searchParams.get('period'), null);
    assert.equal(await page.eval(`document.querySelector('#detail .detail-actions [data-copy^="http"]').dataset.copy`), `${url.origin}/?e=${e}`);
    await page.eval(`document.querySelector('#detail-page').click()`);
    await page.until(`!document.querySelector('#permalink').hidden && ${permaReady} && !document.querySelector('#detail').open`);
    await page.until(`document.activeElement?.id === 'permalink-title'`);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('e'), e);
    await page.eval(`history.back()`);
    await page.until(`document.querySelector('#permalink').hidden && ${cards} > 0`);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('period'), '6h');
    await page.eval(`document.querySelector('#cards .card').click()`);
    await page.eval(`document.querySelector('#detail').close()`);
    await page.until(`!new URL(location.href).searchParams.has('e')`);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('period'), '6h');
    await page.close();
  });

  const openRelay = async (stored, value) => {
    const page = await browser.page();
    await page.call('Page.addScriptToEvaluateOnNewDocument', { source: fakeRelay(stored) });
    await page.goto(`${server.origin}/?e=${value}`);
    await page.until(`document.querySelector('#permalink-body').textContent && !document.querySelector('[data-state="loading"]')`);
    return page;
  };

  test('a report not loaded is asked for by id, verified, and only then shown', async () => {
    const real = signed[1];
    const page = await openRelay([real], nevent(real.id, 'wss://yabu.me', BOT));
    assert.equal(await page.eval(permaReady), true);
    const asked = await page.eval(`window.__asked.filter((f) => f.ids)`);
    assert.deepEqual(asked, [{ ids: [real.id], kinds: [1, 42], authors: [BOT] }]);
    // The list's history is not read for a permanent page.
    assert.equal(await page.eval(`window.__asked.some((f) => f.since !== undefined)`), false);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('missing, unverifiable and unreadable links say so', async () => {
    const real = signed[1];
    const cases = [
      [[], real.id, 'missing'],
      [[{ ...real, content: real.content + '改' }], real.id, 'signature'],
      [[], 'abc', 'link'],
      [[], nevent(real.id, 'wss://yabu.me', 'ff'.repeat(32)), 'author'],
    ];
    for (const [stored, value, state] of cases) {
      const page = await openRelay(stored, value);
      assert.equal(await page.eval(attr('.perma-state', 'data-state')), state, state);
      assert.equal(await page.eval(permaReady), false, state);
      await page.close();
    }
  });

  test('a section link on a permanent page: #licenses stays, a list section leaves it', async () => {
    const page = await open(permaUrl(sampled.event.id), { ready: permaReady });
    await page.eval(`document.querySelector('.nav a[href="#licenses"]').click()`);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await page.eval(`document.querySelector('#permalink').hidden`), false);
    await page.eval(`document.querySelector('.nav a[href="#stats"]').click()`);
    await page.until(`document.querySelector('#permalink').hidden && ${cards} > 0`);
    const url = new URL(await page.eval('location.href'));
    assert.deepEqual([url.searchParams.get('e'), url.hash], [null, '#stats']);
    await page.close();
  });

  test('a refused request says so, with a retry', async () => {
    const page = await browser.page();
    await page.call('Page.addScriptToEvaluateOnNewDocument', { source: 'window.__refuse = true;' + fakeRelay([]) });
    await page.goto(`${server.origin}/?e=${signed[1].id}`);
    await page.until(`document.querySelector('.perma-state')?.dataset.state === 'closed'`);
    assert.match(await page.eval(text('.perma-state')), /断りました/);
    assert.equal(await page.eval(`!!document.querySelector('#permalink-retry')`), true);
    await page.close();
  });

  test('the channel is linked, and the hero says where posts go', async () => {
    const page = await open('');
    assert.equal(await page.eval(`document.querySelector('#channel-line').hidden`), false);
    assert.match(await page.eval(attr('#channel-web', 'href')), /^https:\/\/njump\.me\/nevent1/);
    assert.match(await page.eval(text('.flow')), /kind 1 とチャンネルに投稿（訓練・試験はチャンネルだけ）/);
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
    await page.eval(`document.querySelector('#detail [data-act="body"]').focus()`);
    await add(post);
    // The old card takes the new id at once and is rebuilt, without the mark, in the next frame.
    await page.until(`${has(post.id)} && !${has(only.id)} && !document.querySelector('#cards [data-id="${post.id}"] .tag-channel')`);
    assert.equal(await page.eval(cards), count);
    assert.equal(await page.eval(`document.querySelector('#now [data-id="${post.id}"]') !== null`), true);
    assert.equal(await page.eval(`document.querySelector('#detail').open`), true);
    assert.equal(await page.eval(`document.activeElement === document.querySelector('#detail [data-act="body"]')`), true);
    assert.equal(await page.eval(`document.querySelector('#detail .detail-actions [data-copy^="http"]').dataset.copy.endsWith('?e=${nevent(post.id, 'wss://yabu.me', BOT)}')`), true);
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('a shared area naming a copy chooses its post, when the post arrived first', async () => {
    const source = sample.find((x) => x.event.tags.some((t) => t[0] === 'point' && t[1] === 'hypocenter'));
    const post = { ...source.event, id: 'a'.repeat(64), content: '写しを指す共有リンク' };
    const only = copyOf(post, 'b'.repeat(64));
    const page = await open(`&area=post%3A${only.id}`);
    await page.eval(`document.querySelector('#map-panel').scrollIntoView()`);
    await page.until(`!!document.querySelector('.map-choices')`);
    const at = await page.eval(`Math.floor(Date.now() / 1000) - 1`);
    for (const e of [post, only]) {
      await page.eval(`window.shirasuPreview.add(${JSON.stringify(e)}, { age: Math.floor(Date.now() / 1000) - ${at} })`);
    }
    await page.until(`!!document.querySelector('.map-side-head') && !!document.querySelector('.map-items [data-id="${post.id}"]')`);
    assert.equal(new URL(await page.eval('location.href')).searchParams.get('area'), `post:${post.id}`);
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
    await page.eval(`document.querySelector('[data-rate="21600"]').click(); document.querySelector('#play').click()`);
    await page.until(`document.querySelector('#period-label').textContent.startsWith('再生終了')`, 15000);
    const label = await page.eval(text('#period-label'));
    await page.until(`!!document.querySelector('#cards [data-id="${only.id}"]')`);
    await add(post);
    await page.until(`!!document.querySelector('#cards [data-id="${post.id}"]')`);
    assert.equal(await page.eval(`!!document.querySelector('#cards [data-id="${only.id}"]')`), false);
    assert.equal(await page.eval(text('#period-label')), label);
    await page.close();
  });
  const play = `document.querySelector('#play').click()`;
  const clock = () => `document.querySelector('#clock-time').textContent`;
  const pressedRate = `document.querySelector('[data-rate][aria-pressed="true"]').dataset.rate`;
  // Posts about one sea area each, the newest last; ages in seconds.
  const stepPost = (n, areas) => marinePost(n, 1790000000 + n, [['20', ...areas]], { title: `【追加】見出し${n}` });

  test('the clock follows the play head, and the speed buttons switch the rate', async () => {
    const page = await open('&period=6h');
    assert.equal(await page.eval(`document.querySelector('#play-clock').hidden`), true);
    assert.equal(await page.eval(pressedRate), '3600');    // 6 hours: an hour a second
    await page.eval(`document.querySelector('[data-rate="600"]').click()`);
    assert.equal(await page.eval(pressedRate), '600');
    await page.eval(play);
    assert.equal(await page.eval(`document.querySelector('#play-clock').hidden`), false);
    assert.equal(await page.eval(attr('#play-clock', 'aria-hidden')), 'true');
    assert.match(await page.eval(clock()), /^\d{1,2}\/\d{1,2}\(.\) \d{1,2}:\d{2}$/);
    assert.match(await page.eval(text('#clock-sub')), /^\d+\/\d+件・1秒＝10分$/);
    const first = await page.eval(clock());
    await page.until(`${clock()} !== ${JSON.stringify(first)}`);
    await page.eval(`document.querySelector('[data-rate="21600"]').click()`);
    assert.equal(await page.eval(pressedRate), '21600');
    assert.equal(await page.eval(`document.querySelectorAll('[data-rate][aria-pressed="true"]').length`), 1);
    await page.eval(play);    // pause: the clock stays, at the play head
    assert.equal(await page.eval(`document.querySelector('#play-clock').hidden`), false);
    assert.match(await page.eval(text('#clock-sub')), /1秒＝6時間$/);
    const at = await page.eval(text('#period-label'));
    assert.ok(at.includes((await page.eval(clock())).split(' ')[1]), at);
    // The choice is kept for the next play.
    await page.eval(`document.querySelector('#play-stop').click()`);
    assert.equal(await page.eval(`document.querySelector('#play-clock').hidden`), true);
    assert.equal(await page.eval(pressedRate), '21600');
    assert.deepEqual(page.errors, []);
    await page.close();
  });

  test('the post that appeared last is marked on the map and in the list, until the next one', async () => {
    const page = await open('&q=見出し&period=1h', { ready: `!!window.shirasuPreview` });
    await add(page, stepPost(1, ['1030']), 2700);
    await add(page, stepPost(2, ['1050']), 900);
    await page.eval(`document.querySelector('#map-panel').scrollIntoView()`);
    await page.until(`!!document.querySelector('.m-areas [data-key="marine:1050"]')`);
    await page.eval(`document.querySelector('[data-rate="600"]').click(); ${play}`);
    const marked = `[[...document.querySelectorAll('#cards .card.playing h3')].map((h) => h.textContent),
      [...document.querySelectorAll('.m-latest path')].map((p) => p.dataset.latest)]`;
    const is = (n, code) => `JSON.stringify(${marked}) === '[["【追加】見出し${n}"],["marine:${code}"]]'`;
    await page.until(is(1, '1030'));
    assert.match(await page.eval(text('#clock-latest')), /海上警報 【追加】見出し1/);
    assert.equal(await page.eval(`document.querySelector('#cards .card.playing').getAttribute('aria-current')`), 'true');
    assert.notEqual(await page.eval(`getComputedStyle(document.querySelector('#cards .card.playing .tag-now')).display`), 'none');
    await page.until(is(2, '1050'));
    assert.match(await page.eval(text('#clock-latest')), /見出し2/);
    assert.equal(await page.eval(`document.querySelectorAll('#cards [aria-current]').length`), 1);
    // The end keeps it; stopping removes it.
    await page.until(`document.querySelector('#period-label').textContent.startsWith('再生終了')`, 15000);
    assert.equal(await page.eval(is(2, '1050')), true);
    await page.eval(`document.querySelector('#play-stop').click()`);
    await page.until(`!document.querySelector('.card.playing') && !document.querySelector('.m-latest path')`);
    await page.close();
  });

  test('posts appearing together are counted, and a closed fold carries the mark', async () => {
    const page = await open('&q=見出し&period=1h', { ready: `!!window.shirasuPreview` });
    for (const n of [1, 2, 3]) await add(page, marinePost(n, 1790000000 + n, [['20', '1030']], { title: `見出し${n}` }), 900);
    await page.until(`!!document.querySelector('#cards .fold')`);
    await page.eval(play);
    await page.until(`document.querySelector('#clock-more').textContent === '（ほか2件）'`);
    assert.equal(await page.eval(`document.querySelector('#cards .fold').classList.contains('playing')`), true);
    await page.close();
  });

  test('the hint shows on the first play only, and every time when nothing can be stored', async () => {
    const page = await open('');
    await page.eval(`localStorage.removeItem('shirasu-play-hint')`);
    const hidden = `document.querySelector('#play-hint').hidden`;
    await page.eval(play);
    assert.equal(await page.eval(hidden), false);
    await page.eval(`document.querySelector('#play-hint-close').click()`);
    assert.equal(await page.eval(hidden), true);
    await page.eval(`document.querySelector('#play-stop').click(); ${play}`);
    assert.equal(await page.eval(hidden), true);
    await page.close();
    const again = await open('');
    await again.eval(play);
    assert.equal(await again.eval(hidden), true);
    await again.eval(`document.querySelector('#play-stop').click();
      Storage.prototype.getItem = () => { throw new Error('blocked'); }`);
    for (let i = 0; i < 2; i += 1) {
      await again.eval(play);
      assert.equal(await again.eval(hidden), false);
      await again.eval(`document.querySelector('#play-stop').click()`);
    }
    assert.deepEqual(again.errors, []);
    await again.close();
  });

  test('with reduced motion nothing slides or glows, and the clock moves a second at a time', async () => {
    const page = await open('&period=6h', { reducedMotion: true });
    // Every class put on an element from here on, and every time the clock is rewritten.
    await page.eval(`
      window.__moving = [];
      window.__ticks = [];
      new MutationObserver((list) => {
        for (const m of list) {
          for (const n of m.type === 'attributes' ? [m.target] : m.addedNodes) {
            if (n.matches?.('.card.new, .fold.new, .glow')) window.__moving.push(n.getAttribute('class'));
          }
          if (m.target.id === 'clock-time') window.__ticks.push(performance.now());
        }
      }).observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['class'] });
      document.querySelector('[data-rate="600"]').click(); ${play}`);
    await page.until(`window.__ticks.length >= 4`, 15000);
    const ticks = await page.eval('window.__ticks');
    for (let i = 2; i < ticks.length; i += 1) assert.ok(ticks[i] - ticks[i - 1] >= 900, `${ticks}`);
    await page.eval(`document.querySelector('[data-rate="21600"]').click()`);
    await page.until(`!!document.querySelector('.card.playing')`, 15000);
    assert.deepEqual(await page.eval('window.__moving'), []);
    assert.equal(await page.eval(`getComputedStyle(document.querySelector('.card.playing')).animationName`), 'none');
    await page.close();
  });
});
