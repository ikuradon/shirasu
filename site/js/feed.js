// Collecting verified posts, and paging back through older ones (no DOM, no network).

/** Every field the signature covers, plus the signature: equal keys mean the same bytes were signed and sent. */
const signedKey = (e) => JSON.stringify([e.id, e.pubkey, e.created_at, e.kind, e.tags, e.content, e.sig]);

/**
 * Verified posts by id. Only a post that passes `verify` claims its id. Candidates with the
 * same id are all checked unless they are byte-for-byte identical (all signed fields and
 * the signature), so an invalid copy that arrives first cannot hide the real post.
 *
 * `accept` picks the events to check (the bot's events of the kinds read); `show` (default:
 * all of them) the ones the page shows. A checked event that is not shown (a channel copy of
 * a kind 1 post) still counts in `verified` (id -> created_at): what was read, for paging.
 */
export class Feed {
  /**
   * @param {{verify: (e: object) => Promise<boolean>, accept: (e: object) => boolean,
   *   parse: (e: object) => object, show?: (e: object) => boolean}} opts
   */
  constructor({ verify, accept, parse, show = () => true }) {
    this.verify = verify;
    this.accept = accept;
    this.show = show;
    this.parse = parse;
    this.events = new Map();
    this.verified = new Map();
    this.checking = new Map();   // signedKey -> promise of the check
    this.rejected = 0;
  }

  /** The created_at of a verified event with this id (shown or not), or undefined. */
  verifiedAt(id) { return this.verified.get(id); }

  /** Resolves to the new record, or null (not accepted, not shown, duplicate, or failed verification). */
  add(e) {
    if (!this.accept(e) || this.verified.has(e.id)) return Promise.resolve(null);
    const key = signedKey(e);
    if (this.checking.has(key)) return this.checking.get(key).then(() => null);
    const p = this.verify(e).then((ok) => {
      this.checking.delete(key);
      if (!ok) { this.rejected += 1; return null; }
      if (this.verified.has(e.id)) return null;
      this.verified.set(e.id, e.created_at);
      if (!this.show(e)) return null;
      const r = this.parse(e);
      this.events.set(e.id, r);
      return r;
    }, () => { this.checking.delete(key); this.rejected += 1; return null; });
    this.checking.set(key, p);
    return p;
  }

  /** Settles when every post received so far has been checked. */
  settled() {
    return Promise.all([...this.checking.values()]);
  }
}

/**
 * Where to continue after one page of older posts was fetched with `until` (inclusive).
 *
 * `count` is how many events the relay sent; `times` are the times of those that passed
 * verification (a relay's unverified times never move the cursor). Only an EOSE with fewer
 * events than the limit is the real end. A full page continues from its oldest verified
 * post; a full page without one cannot move on and is an error (try again). When every
 * post of a full page is in the second `until`, more of that second may lie beyond the
 * page. A smaller page than `maxLimit` (the relay's cap) asks again for the same `until`
 * with `retry: maxLimit`. Only a page of `maxLimit` steps one second back and reports that
 * second as `skipped` (possibly not fully loaded) instead of passing over it silently.
 */
export function nextPage({ until, limit, end, times, count = times.length, maxLimit = limit }) {
  const result = (fields) => ({ until, done: false, error: false, skipped: null, retry: null, ...fields });
  if (end !== 'eose') return result({ error: true });
  if (count < limit) return result({ until: times.length ? Math.min(until, ...times) : until, done: true });
  if (!times.length) return result({ error: true });
  const oldest = Math.min(...times);
  if (oldest < until) return result({ until: oldest });
  if (limit < maxLimit) return result({ retry: maxLimit });
  return result({ until: until - 1, skipped: until });
}
