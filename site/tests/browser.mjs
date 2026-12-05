// A small headless-Chrome driver for the page tests, without dependencies: the site is served
// by node:http from this checkout, and Chrome is driven over --remote-debugging-pipe (the
// DevTools protocol as NUL-separated JSON on fds 3 and 4), so no WebSocket client is needed.
// Chrome comes from $CHROME, or the first of google-chrome / chromium on PATH.
import { spawn, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { extname, join, normalize, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const SITE = fileURLToPath(new URL('..', import.meta.url));
const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json', '.svg': 'image/svg+xml', '.md': 'text/markdown; charset=utf-8',
  '.png': 'image/png', '.ico': 'image/x-icon',
};

export function findChrome() {
  if (process.env.CHROME) return process.env.CHROME;
  for (const name of ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser']) {
    const r = spawnSync('which', [name], { encoding: 'utf8' });
    if (r.status === 0 && r.stdout.trim()) return r.stdout.trim();
  }
  return null;
}

/** Serve site/ on 127.0.0.1 (a free port). The CSP is not sent: the page tests check behaviour, CI checks the headers. */
export function serve() {
  const server = createServer((req, res) => {
    const path = decodeURIComponent(new URL(req.url, 'http://x').pathname);
    let file = normalize(join(SITE, path.endsWith('/') ? path + 'index.html' : path));
    if (!file.startsWith(SITE.endsWith(sep) ? SITE : SITE + sep)) { res.writeHead(403).end(); return; }
    try {
      if (statSync(file).isDirectory()) file = join(file, 'index.html');
      const body = readFileSync(file);
      res.writeHead(200, { 'content-type': TYPES[extname(file)] || 'application/octet-stream' }).end(body);
    } catch {
      res.writeHead(404).end();
    }
  });
  return new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve({
    origin: `http://127.0.0.1:${server.address().port}`,
    close: () => new Promise((r) => server.close(r)),
  })));
}

export async function launch(chrome) {
  const profile = mkdtempSync(join(tmpdir(), 'shirasu-page-'));
  const proc = spawn(chrome, [
    '--headless=new', '--remote-debugging-pipe', `--user-data-dir=${profile}`, '--no-first-run', '--no-default-browser-check',
    '--disable-gpu', '--no-sandbox', '--window-size=1280,900',
    // shirasu.test reaches the local server too, as a host that is not this machine's name (app.js LOCAL).
    '--host-resolver-rules=MAP shirasu.test 127.0.0.1', 'about:blank',
  ], { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'] });
  const toChrome = proc.stdio[3];
  const fromChrome = proc.stdio[4];
  let id = 0;
  const waiting = new Map();
  const listeners = new Set();
  let buffer = Buffer.alloc(0);
  fromChrome.on('data', (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    let end;
    while ((end = buffer.indexOf(0)) >= 0) {
      const msg = JSON.parse(buffer.subarray(0, end).toString('utf8'));
      buffer = buffer.subarray(end + 1);
      if (msg.id && waiting.has(msg.id)) {
        const { resolve, reject } = waiting.get(msg.id);
        waiting.delete(msg.id);
        msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
      } else {
        for (const l of listeners) l(msg);
      }
    }
  });
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    id += 1;
    waiting.set(id, { resolve, reject });
    toChrome.write(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }) + '\0');
  });
  return {
    async page(options = {}) {
      const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
      const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
      const call = (method, params) => send(method, params, sessionId);
      await call('Page.enable');
      await call('Runtime.enable');
      const errors = [];
      listeners.add((m) => {
        if (m.sessionId !== sessionId) return;
        if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text);
      });
      if (options.reducedMotion) {
        await call('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
      }
      const page = {
        errors,
        call,
        async goto(url) {
          const loaded = new Promise((resolve) => {
            const l = (m) => { if (m.sessionId === sessionId && m.method === 'Page.loadEventFired') { listeners.delete(l); resolve(); } };
            listeners.add(l);
          });
          await call('Page.navigate', { url });
          await loaded;
        },
        /** Run an expression (or an async function body as a string) in the page and return its JSON value. */
        async eval(expression) {
          const r = await call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
          if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
          return r.result.value;
        },
        /** Wait until the expression is truthy (polling), or fail after `ms`. */
        async until(expression, ms = 8000) {
          const end = Date.now() + ms;
          for (;;) {
            const v = await page.eval(expression);
            if (v) return v;
            if (Date.now() > end) throw new Error(`timed out waiting for: ${expression}`);
            await new Promise((r) => setTimeout(r, 50));
          }
        },
        async key(key, code = key, keyCode = 0) {
          for (const type of ['rawKeyDown', 'keyUp']) {
            await call('Input.dispatchKeyEvent', { type, key, code, windowsVirtualKeyCode: keyCode });
          }
        },
        close: () => send('Target.closeTarget', { targetId }),
      };
      return page;
    },
    async close() {
      try { await send('Browser.close'); } catch { /* already gone */ }
      await new Promise((r) => { if (proc.exitCode !== null) r(); else proc.once('exit', r); });
      rmSync(profile, { recursive: true, force: true });
    },
  };
}
