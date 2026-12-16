// The permanent page of one report (?e=…): which post a link names, getting it, and what its
// areas are called (no DOM, no network: the caller passes the relay's fetch and the verifier).
import { drawnAreas } from './map-model.js';
import { BOT, isPost, isRead, postFilter } from './model.js';
import { decodeNevent, decodeNote } from './relay.js';
import { wellFormed } from './verify.js';

const HEX32 = /^[0-9a-f]{64}$/;

/**
 * The post an `e` value names: {id}, or {error: 'link'} (not an nevent, note or 64-digit hex id) or
 * {error: 'author'} (an nevent naming another author than the bot).
 */
export function parseTarget(text, author = BOT) {
  const value = text.replace(/^nostr:/, '');
  if (HEX32.test(value)) return { id: value };
  if (value.startsWith('note1')) {
    const id = decodeNote(value);
    return id ? { id } : { error: 'link' };
  }
  const e = decodeNevent(value);
  if (!e) return { error: 'link' };
  return e.author && e.author !== author ? { error: 'author' } : { id: e.id };
}

/** The `e` value an old `#note1…` link means, or null. */
export function noteHash(hash) {
  return hash.startsWith('#note1') && decodeNote(hash.slice(1)) ? hash.slice(1) : null;
}

/** Parameters that only say how this device shows the page: kept on a permanent page. */
const LOCAL_PARAMS = ['theme', 'map', 'status'];

/** The query of a permanent page: `e` and the local parameters of `search`; no filters or period. */
export function permalinkSearch(search, value) {
  const from = new URLSearchParams(search);
  const to = new URLSearchParams({ e: value });
  for (const key of LOCAL_PARAMS) if (from.has(key)) to.set(key, from.get(key));
  return to.toString();
}

/**
 * The post with `id`: {state: 'ok', record} from `known` (loaded and verified before), else asked
 * from the relay once and checked as every post is. Without it, state says why: 'missing' (the relay
 * has no such post of the bot), 'signature' (what it sent does not verify), 'closed' (the relay refused
 * the request), or 'timeout' (no complete answer: nothing can be said).
 */
export async function loadPost(id, { known, fetch, verify, parse, author = BOT, channel }) {
  if (known) return { state: 'ok', record: known };
  const { events, end } = await fetch([{ ids: [id], ...postFilter({}, channel), authors: [author] }]);
  let forged = false;
  for (const e of events) {
    if (!wellFormed(e) || e.id !== id || !isRead(e, { author, channel }) || !isPost(e, channel)) continue;
    if (await verify(e)) return { state: 'ok', record: parse(e) };
    forged = true;
  }
  return { state: forged ? 'signature' : end === 'eose' ? 'missing' : end === 'closed' ? 'closed' : 'timeout' };
}

/**
 * The names of a post's areas and volcanoes, wide areas as their members. `name(system, code)` is the
 * map data's name or null; then the code is shown.
 */
export function areaNames(map, groups, name) {
  if (!map) return [];
  const names = [
    ...drawnAreas(map.areas, groups).map((a) => name(a.system, a.code) || `コード ${a.code}`),
    ...map.volcanoes.map((v) => name('volcano', v.code) || `火山 ${v.code}`),
  ];
  return [...new Set(names)];
}
