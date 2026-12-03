// Minimal read-only Nostr relay client (NIP-01). No keys, no publishing.
// Reconnects with backoff and re-sends open subscriptions.

export class Relay {
  constructor(url, { onState } = {}) {
    this.url = url;
    this.onState = onState || (() => {});
    this.subs = new Map();
    this.seq = 0;
    this.delay = 1000;
    this.connect();
  }

  connect() {
    this.onState('connecting');
    const ws = new WebSocket(this.url);
    this.ws = ws;
    ws.onopen = () => {
      this.delay = 1000;
      this.onState('live');
      for (const [id, sub] of this.subs) ws.send(JSON.stringify(['REQ', id, ...sub.filters]));
    };
    ws.onmessage = (m) => {
      let msg;
      try { msg = JSON.parse(m.data); } catch { return; }
      const sub = this.subs.get(msg[1]);
      if (!sub) return;
      if (msg[0] === 'EVENT' && msg[2]) sub.onEvent(msg[2]);
      else if (msg[0] === 'EOSE') { sub.onEose(); if (sub.once) this.close(msg[1]); }
      else if (msg[0] === 'CLOSED') { sub.onEose(); this.subs.delete(msg[1]); }
    };
    ws.onclose = () => {
      this.onState('error');
      setTimeout(() => this.connect(), this.delay);
      this.delay = Math.min(this.delay * 2, 30000);
    };
  }

  /** Subscribe. With once, the subscription is closed after EOSE. */
  sub(filters, { onEvent = () => {}, onEose = () => {}, once = false } = {}) {
    const id = 's' + (++this.seq);
    this.subs.set(id, { filters, onEvent, onEose, once });
    if (this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(['REQ', id, ...filters]));
    return id;
  }

  close(id) {
    this.subs.delete(id);
    if (this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(['CLOSE', id]));
  }

  /** Fetch stored events matching filters; resolves at EOSE or after timeout. */
  fetch(filters, timeout = 8000) {
    return new Promise((resolve) => {
      const out = [];
      let done = false;
      const finish = () => { if (!done) { done = true; resolve(out); } };
      const id = this.sub(filters, { onEvent: (e) => out.push(e), onEose: finish, once: true });
      setTimeout(() => { this.close(id); finish(); }, timeout);
    });
  }
}

// bech32 (NIP-19) encoding for npub / note links.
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
