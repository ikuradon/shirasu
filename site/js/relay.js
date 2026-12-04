// Minimal read-only Nostr relay client (NIP-01). No keys, no publishing.
// Subscriptions survive reconnects: their filters are a function, called again on each
// (re)send, so a caller can move its cursor forward instead of re-reading everything.
// Messages are checked loosely here; events are verified by the caller (js/verify.js).

export class Relay {
  /**
   * @param {string} url
   * @param {{onState?: (state: string) => void, random?: () => number, baseDelay?: number, WebSocketImpl?: typeof WebSocket}} [opts]
   */
  constructor(url, { onState, random = Math.random, baseDelay = 1000, WebSocketImpl = globalThis.WebSocket } = {}) {
    this.url = url;
    this.onState = onState || (() => {});
    this.random = random;
    this.baseDelay = baseDelay;
    this.WS = WebSocketImpl;
    this.subs = new Map();
    this.seq = 0;
    this.attempt = 0;
    this.connect();
  }

  /** Next reconnect delay: exponential up to 30 s (30 × baseDelay), with jitter (0.5–1.5×) so clients spread out. */
  retryDelay() {
    const base = Math.min(this.baseDelay * 2 ** this.attempt, 30 * this.baseDelay);
    return Math.round(base * (0.5 + this.random()));
  }

  connect() {
    this.onState('connecting');
    const ws = new this.WS(this.url);
    this.ws = ws;
    ws.onopen = () => {
      this.attempt = 0;
      this.onState('live');
      for (const id of this.subs.keys()) this.send(id);
    };
    ws.onmessage = (m) => this.receive(m.data);
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.onState('error');
      for (const sub of this.subs.values()) sub.onDisconnect();
      setTimeout(() => this.connect(), this.retryDelay());
      this.attempt += 1;
    };
  }

  send(id) {
    const sub = this.subs.get(id);
    if (!sub || this.ws.readyState !== 1) return;
    let filters;
    try { filters = sub.filters(); } catch { return; }
    this.ws.send(JSON.stringify(['REQ', id, ...filters]));
  }

  receive(data) {
    let msg;
    try { msg = JSON.parse(data); } catch { return; }
    if (!Array.isArray(msg) || typeof msg[1] !== 'string') return;
    const sub = this.subs.get(msg[1]);
    if (!sub) return;
    try {
      if (msg[0] === 'EVENT') sub.onEvent(msg[2]);
      else if (msg[0] === 'EOSE') sub.onEose();
      else if (msg[0] === 'CLOSED') { this.subs.delete(msg[1]); sub.onClosed(typeof msg[2] === 'string' ? msg[2].slice(0, 200) : ''); }
    } catch (err) {
      // One bad event or handler must not stop the connection or other subscriptions.
      console.error(err);
    }
  }

  /**
   * Subscribe until closed. `filters` is an array or a function returning one.
   * onClosed is called when the relay closes the subscription (with its reason).
   */
  sub(filters, { onEvent = () => {}, onEose = () => {}, onClosed = () => {}, onDisconnect = () => {} } = {}) {
    const id = 's' + (++this.seq);
    this.subs.set(id, { filters: typeof filters === 'function' ? filters : () => filters, onEvent, onEose, onClosed, onDisconnect });
    this.send(id);
    return id;
  }

  close(id) {
    if (!this.subs.delete(id)) return;
    if (this.ws.readyState === 1) this.ws.send(JSON.stringify(['CLOSE', id]));
  }

  /**
   * Fetch stored events. Resolves {events, end, reason}: end is 'eose' when the relay said it
   * sent everything, 'closed' when it refused, 'timeout' when it did not answer in time,
   * 'disconnected' when the connection dropped.
   * Only 'eose' means the result is complete; an empty result with another end is not "no events".
   */
  fetch(filters, timeout = 10000) {
    return new Promise((resolve) => {
      const events = [];
      let id;
      const finish = (end, reason = '') => {
        if (!timer) return;
        clearTimeout(timer);
        timer = null;
        this.close(id);
        resolve({ events, end, reason });
      };
      let timer = setTimeout(() => finish('timeout'), timeout);
      id = this.sub(filters, {
        onEvent: (e) => events.push(e),
        onEose: () => finish('eose'),
        onClosed: (reason) => finish('closed', reason),
        onDisconnect: () => finish('disconnected'),
      });
    });
  }
}

// bech32 (NIP-19) for npub / note / nevent links.
const CHARSET = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l';
function polymod(values) {
  const G = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
  let chk = 1;
  for (const v of values) {
    const b = chk >>> 25;
    chk = ((chk & 0x1ffffff) << 5) ^ v;
    for (let i = 0; i < 5; i++) if ((b >>> i) & 1) chk ^= G[i];
  }
  return chk >>> 0;
}
const hexBytes = (hex) => Array.from({ length: hex.length / 2 }, (_, i) => parseInt(hex.slice(i * 2, i * 2 + 2), 16));

function encode(hrp, bytes) {
  const data = [];
  let acc = 0, bits = 0;
  for (const b of bytes) {
    acc = (acc << 8) | b; bits += 8;
    while (bits >= 5) { bits -= 5; data.push((acc >> bits) & 31); }
    acc &= (1 << bits) - 1;
  }
  if (bits) data.push((acc << (5 - bits)) & 31);
  const hv = [...hrp].map((c) => c.charCodeAt(0) >> 5).concat([0], [...hrp].map((c) => c.charCodeAt(0) & 31));
  const p = polymod(hv.concat(data, [0, 0, 0, 0, 0, 0])) ^ 1;
  for (let i = 0; i < 6; i++) data.push((p >>> (5 * (5 - i))) & 31);
  return hrp + '1' + data.map((d) => CHARSET[d]).join('');
}

/** npub / note from a 32-byte hex value. */
export const bech32 = (hrp, hex) => encode(hrp, hexBytes(hex));

/** nevent with a relay hint and the author (NIP-19 TLV), so web viewers can find the event. */
export function nevent(id, relay, author) {
  const r = [...new TextEncoder().encode(relay)];
  return encode('nevent', [0, 32, ...hexBytes(id), 1, r.length, ...r, 2, 32, ...hexBytes(author)]);
}
