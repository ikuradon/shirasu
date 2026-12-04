// A small pool of module workers that verify events (js/verify.js).
// If workers are unavailable, verification runs on the main thread instead.
import { verifyEvent } from './verify.js';

export function createVerifier(size = Math.min(4, Math.max(1, (navigator.hardwareConcurrency || 2) - 1))) {
  const pending = new Map();
  let workers = [];
  let next = 0;
  let seq = 0;
  try {
    workers = Array.from({ length: size }, () => {
      const w = new Worker(new URL('./verify-worker.js', import.meta.url), { type: 'module' });
      w.onmessage = (m) => {
        const p = pending.get(m.data.n);
        if (p) { pending.delete(m.data.n); p(m.data.ok === true); }
      };
      w.onerror = () => fallBack();
      return w;
    });
  } catch {
    workers = [];
  }
  function fallBack() {
    // A worker failed to load (e.g. blocked): verify everything still waiting here.
    for (const w of workers) w.terminate();
    workers = [];
    const waiting = [...pending.entries()];
    pending.clear();
    for (const [, entry] of waiting) entry.retry();
  }
  return function verify(event) {
    if (!workers.length) return verifyEvent(event);
    return new Promise((resolve) => {
      const n = ++seq;
      const done = (ok) => resolve(ok);
      done.retry = () => verifyEvent(event).then(resolve);
      pending.set(n, done);
      workers[next++ % workers.length].postMessage({ n, event });
    });
  };
}
