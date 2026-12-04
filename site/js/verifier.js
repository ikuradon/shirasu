// Verify events in a small pool of module workers (js/verify-worker.js).
// A watchdog bounds the wait: if requests are pending and no worker has answered for
// timeoutMs (a stuck or silent worker), or a worker fails to load or errors, everything
// waiting and every later request is verified on the main thread instead. Nothing waits
// forever on a worker, and a long but moving queue (a slow phone) is not cut off.
import { verifyEvent } from './verify.js';

const defaultSize = () => Math.min(4, Math.max(1, (globalThis.navigator?.hardwareConcurrency || 2) - 1));

/**
 * @param {{size?: number, timeoutMs?: number, WorkerImpl?: typeof Worker, fallback?: (e: object) => Promise<boolean>}} [opts]
 * @returns {((event: object) => Promise<boolean>) & {usingWorkers: () => boolean}}
 */
export function createVerifier({ size = defaultSize(), timeoutMs = 5000, WorkerImpl = globalThis.Worker, fallback = verifyEvent } = {}) {
  const pending = new Map();   // n -> {resolve, event}
  let workers = [];
  let watchdog = null;
  const arm = () => {
    clearTimeout(watchdog);
    watchdog = pending.size ? setTimeout(giveUp, timeoutMs) : null;
  };
  let next = 0;
  let seq = 0;

  function settle(n, ok) {
    const p = pending.get(n);
    if (!p) return;              // already answered, or handed to the fallback
    pending.delete(n);
    p.resolve(ok === true);
    arm();                       // progress: restart the wait
  }
  function giveUp() {
    // Stop using workers and verify everything still waiting on the main thread.
    clearTimeout(watchdog);
    for (const w of workers) w.terminate();
    workers = [];
    for (const [n, p] of [...pending]) {
      pending.delete(n);
      fallback(p.event).then(p.resolve, () => p.resolve(false));
    }
  }

  if (typeof WorkerImpl === 'function') {
    try {
      workers = Array.from({ length: size }, () => {
        const w = new WorkerImpl(new URL('./verify-worker.js', import.meta.url), { type: 'module' });
        w.onmessage = (m) => settle(m.data?.n, m.data?.ok);
        w.onerror = giveUp;
        w.onmessageerror = giveUp;
        return w;
      });
    } catch {
      workers = [];
    }
  }

  const verify = (event) => {
    if (!workers.length) return fallback(event).catch(() => false);
    return new Promise((resolve) => {
      const n = ++seq;
      pending.set(n, { resolve, event });
      if (pending.size === 1) arm();
      try {
        workers[next++ % workers.length].postMessage({ n, event });
      } catch {
        giveUp();
      }
    });
  };
  verify.usingWorkers = () => workers.length > 0;
  return verify;
}
