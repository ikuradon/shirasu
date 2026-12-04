// Verify events in a small pool of module workers (js/verify-worker.js).
// Each worker is watched on its own: if it holds requests and has not answered any of them
// for timeoutMs (stuck or silent), or it fails to load or errors, that worker is retired and
// its waiting requests are verified on the main thread. The other workers keep going; once
// none is left, every later request is verified on the main thread. Nothing waits forever
// on a worker, and a long but moving queue (a slow phone) is not cut off.
import { verifyEvent } from './verify.js';

const defaultSize = () => Math.min(4, Math.max(1, (globalThis.navigator?.hardwareConcurrency || 2) - 1));

/**
 * @param {{size?: number, timeoutMs?: number, WorkerImpl?: typeof Worker, fallback?: (e: object) => Promise<boolean>}} [opts]
 * @returns {((event: object) => Promise<boolean>) & {usingWorkers: () => boolean, workerCount: () => number}}
 */
export function createVerifier({ size = defaultSize(), timeoutMs = 5000, WorkerImpl = globalThis.Worker, fallback = verifyEvent } = {}) {
  const pending = new Map();   // n -> {resolve, event, slot}
  let slots = [];              // {worker, waiting: Set<n>, watchdog}
  let next = 0;
  let seq = 0;

  const runFallback = (p) => fallback(p.event).then(p.resolve, () => p.resolve(false));

  /** (Re)start a worker's deadline while it holds requests; progress restarts it. */
  function arm(slot) {
    clearTimeout(slot.watchdog);
    slot.watchdog = slot.waiting.size ? setTimeout(() => retire(slot), timeoutMs) : null;
  }

  function retire(slot) {
    if (!slots.includes(slot)) return;
    clearTimeout(slot.watchdog);
    slots = slots.filter((s) => s !== slot);
    try { slot.worker.terminate(); } catch { /* already gone */ }
    for (const n of slot.waiting) {
      const p = pending.get(n);
      pending.delete(n);
      if (p) runFallback(p);
    }
    slot.waiting.clear();
  }

  function settle(slot, n, ok) {
    const p = pending.get(n);
    if (!p || p.slot !== slot) return;   // already answered, retired, or not this worker's
    pending.delete(n);
    slot.waiting.delete(n);
    p.resolve(ok === true);
    arm(slot);
  }

  if (typeof WorkerImpl === 'function') {
    try {
      for (let i = 0; i < size; i++) {
        const worker = new WorkerImpl(new URL('./verify-worker.js', import.meta.url), { type: 'module' });
        const slot = { worker, waiting: new Set(), watchdog: null };
        worker.onmessage = (m) => settle(slot, m.data?.n, m.data?.ok);
        worker.onerror = () => retire(slot);
        worker.onmessageerror = () => retire(slot);
        slots.push(slot);
      }
    } catch {
      for (const slot of slots) retire(slot);
      slots = [];
    }
  }

  const verify = (event) => {
    if (!slots.length) return fallback(event).catch(() => false);
    return new Promise((resolve) => {
      const n = ++seq;
      const slot = slots[next++ % slots.length];
      pending.set(n, { resolve, event, slot });
      slot.waiting.add(n);
      if (slot.waiting.size === 1) arm(slot);
      try {
        slot.worker.postMessage({ n, event });
      } catch {
        retire(slot);
      }
    });
  };
  verify.usingWorkers = () => slots.length > 0;
  verify.workerCount = () => slots.length;
  return verify;
}
