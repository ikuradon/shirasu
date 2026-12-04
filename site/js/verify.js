// Check a Nostr event before showing it: its shape, its id (NIP-01) and its
// BIP-340 signature. A relay can return anything; only events that pass are used.
// The signature code is the vendored @noble/secp256k1 (see site/README.md);
// SHA-256 comes from WebCrypto, so the page needs a secure context (https or localhost).
import { schnorr } from '../vendor/noble-secp256k1-3.2.0/index.js';

const HEX32 = /^[0-9a-f]{64}$/;
const HEX64 = /^[0-9a-f]{128}$/;
const MAX_CONTENT = 64 * 1024;
const MAX_TAGS = 256;   // posts may carry map tags (about 80); room to spare

/** Whether the value has the NIP-01 event shape (types and sizes only). */
export function wellFormed(e) {
  if (!e || typeof e !== 'object' || Array.isArray(e)) return false;
  if (typeof e.id !== 'string' || !HEX32.test(e.id)) return false;
  if (typeof e.pubkey !== 'string' || !HEX32.test(e.pubkey)) return false;
  if (typeof e.sig !== 'string' || !HEX64.test(e.sig)) return false;
  if (!Number.isSafeInteger(e.created_at) || e.created_at < 0) return false;
  if (!Number.isSafeInteger(e.kind) || e.kind < 0 || e.kind > 65535) return false;
  if (typeof e.content !== 'string' || e.content.length > MAX_CONTENT) return false;
  if (!Array.isArray(e.tags) || e.tags.length > MAX_TAGS) return false;
  return e.tags.every((t) => Array.isArray(t) && t.length > 0 && t.length <= 16 && t.every((v) => typeof v === 'string' && v.length <= 8192));
}

const bytes = (hex) => {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
};
const toHex = (buf) => Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, '0')).join('');

/** The NIP-01 id: SHA-256 of the canonical serialization. */
export async function eventId(e) {
  const data = new TextEncoder().encode(JSON.stringify([0, e.pubkey, e.created_at, e.kind, e.tags, e.content]));
  return toHex(await crypto.subtle.digest('SHA-256', data));
}

/** Resolve true only for a well-formed event whose id and signature are both correct. */
export async function verifyEvent(e) {
  try {
    if (!wellFormed(e)) return false;
    if ((await eventId(e)) !== e.id) return false;
    return await schnorr.verifyAsync(bytes(e.sig), bytes(e.id), bytes(e.pubkey));
  } catch {
    return false;
  }
}
