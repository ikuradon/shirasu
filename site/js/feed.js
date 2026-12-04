// Collecting verified posts, and paging back through older ones (no DOM, no network).

/** Every field the signature covers, plus the signature: equal keys mean the same bytes were signed and sent. */
const signedKey = (e) => JSON.stringify([e.id, e.pubkey, e.created_at, e.kind, e.tags, e.content, e.sig]);

/**
 * Verified posts by id. Only a post that passes `verify` claims its id. Candidates with the
 * same id are all checked unless they are byte-for-byte identical (all signed fields and
 * the signature), so an invalid copy that arrives first cannot hide the real post.
 */
export class Feed {
  /**
   * @param {{verify: (e: object) => Promise<boolean>, accept: (e: object) => boolean, parse: (e: object) => object}} opts
   */
  constructor({ verify, accept, parse }) {
    this.verify = verify;
    this.accept = accept;
    this.parse = parse;
    this.events = new Map();
    this.checking = new Map();   // signedKey -> promise of the check
    this.rejected = 0;
  }

  /** Resolves to the new record, or null (not accepted, duplicate, or failed verification). */
  add(e) {
    if (!this.accept(e) || this.events.has(e.id)) return Promise.resolve(null);
    const key = signedKey(e);
    if (this.checking.has(key)) return this.checking.get(key).then(() => null);
    const p = this.verify(e).then((ok) => {
      this.checking.delete(key);
      if (!ok) { this.rejected += 1; return null; }
      if (this.events.has(e.id)) return null;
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
 * Only an EOSE with fewer events than the limit is the real end. A full page made only
 * of posts already shown (they share the oldest second) moves one second back instead
 * of being read as the end.
 */
export function nextPage({ until, limit, end, times }) {
  if (end !== 'eose') return { until, done: false, error: true };
  if (times.length < limit) return { until: times.length ? Math.min(until, ...times) : until, done: true, error: false };
  const oldest = Math.min(...times);
  return { until: oldest < until ? oldest : until - 1, done: false, error: false };
}
