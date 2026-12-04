// Verifies events off the main thread: receives {n, event}, answers {n, ok}.
import { verifyEvent } from './verify.js';

self.onmessage = async (m) => {
  const { n, event } = m.data || {};
  self.postMessage({ n, ok: await verifyEvent(event) });
};
