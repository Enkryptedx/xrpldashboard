/* Backoff state machine for the /pools live constellation feed.
 *
 * WHY THIS IS A SEPARATE FILE. The poll loop lives inline in
 * templates/pools.html, where no test can reach it. On 2026-11-29..12-01 the
 * feed took 30,777 rate-limit 429s in three days and the page handled every
 * one of them like this:
 *
 *     .then(function (r) { return r.ok ? r.json() : null; })
 *     .catch(function () { /- silent retry next tick -/ })
 *
 * A 429 is not r.ok, so it yielded null, the handler no-opped, and
 * setInterval kept firing every 3s forever. The comets simply stopped while
 * the page went on claiming to be LIVE -- a silent failure, and one that
 * kept hammering the endpoint that was already refusing it.
 *
 * Only the DECISION is extracted here (how long to wait, and whether to show
 * the paused note). Comet firing, gsap and the star map stay in the template
 * -- lifting those out would be a rewrite, not a fix.
 *
 * No dependencies, no clock of its own: the caller passes elapsed time in.
 * That is what makes the sequence testable without sleeping through 60s.
 */
(function (root) {
  'use strict';

  var BASE_MS = 3000;      // normal cadence, and the floor: never faster
  var CEIL_MS = 60000;     // ceiling once backoff has escalated

  // 3s, 6s, 12s, 24s, then 60s forever. Note the last step jumps 24 -> 60
  // rather than doubling to 48: the ceiling is a deliberate value, not the
  // next term in the series.
  var LADDER_MS = [3000, 6000, 12000, 24000, 60000];

  /* A Retry-After may be delta-seconds ("120") or an HTTP-date. We honour
   * the numeric form and ignore the date form rather than half-parse it --
   * a misparsed date could yield a nonsense delay, and the ladder is a safe
   * fallback. Returns null when there is nothing usable. */
  function parseRetryAfter(raw) {
    if (raw === null || raw === undefined) return null;
    var s = String(raw).trim();
    if (!s) return null;
    if (!/^\d+$/.test(s)) return null;          // HTTP-date: ignored on purpose
    var secs = parseInt(s, 10);
    if (!isFinite(secs) || secs < 0) return null;
    return secs * 1000;
  }

  function isRetryableStatus(status) {
    // 429 and 5xx mean "come back later". A 404 or 400 means the request is
    // wrong and backing off would just hide it, so those are not escalated.
    return status === 429 || (status >= 500 && status <= 599);
  }

  function create(opts) {
    opts = opts || {};
    var base = opts.baseMs || BASE_MS;
    var ladder = opts.ladderMs || LADDER_MS;
    var step = -1;           // -1 = healthy; 0.. = index into the ladder
    var lastRetryAfterMs = null;

    return {
      /* Called on any non-ok response. Returns the delay to use next. */
      onFailure: function (status, retryAfterHeader) {
        if (!isRetryableStatus(status)) {
          // Not a throttle or an outage: keep the normal cadence so a genuine
          // bug stays visible in the network panel instead of being smoothed
          // into a slow trickle.
          return this.delay();
        }
        if (step < ladder.length - 1) step += 1;
        lastRetryAfterMs = parseRetryAfter(retryAfterHeader);
        return this.delay();
      },

      /* Called on the first ok response: straight back to normal cadence. */
      onSuccess: function () {
        step = -1;
        lastRetryAfterMs = null;
        return base;
      },

      /* The delay to wait before the next poll. */
      delay: function () {
        if (step < 0) return base;
        var d = ladder[Math.min(step, ladder.length - 1)];
        // Retry-After wins only when it asks for LONGER. A server asking us
        // back sooner than our own ladder does not earn a faster poll.
        if (lastRetryAfterMs !== null && lastRetryAfterMs > d) {
          d = lastRetryAfterMs;
        }
        return Math.max(base, d);     // the 3s floor, unconditionally
      },

      /* True while backed off -- drives the "Live feed paused" note. */
      isPaused: function () { return step >= 0; },

      /* Introspection for tests and for the status note. */
      step: function () { return step; },

      baseMs: base,
      ceilMs: ladder[ladder.length - 1]
    };
  }

  var api = {
    create: create,
    parseRetryAfter: parseRetryAfter,
    isRetryableStatus: isRetryableStatus,
    BASE_MS: BASE_MS,
    CEIL_MS: CEIL_MS,
    LADDER_MS: LADDER_MS,
    /* Exact visitor-facing microcopy. Defined here so the template and the
     * tests cannot drift apart on the wording.
     *
     * NOT "Live feed paused" (Charlie, 2026-12-02). Comets have TWO sources:
     * the WebSocket relay (templates/pools.html:1118, worker-independent)
     * and this recent_events poll (:1021, which replays the worker-written
     * amm_pool_events ring buffer). The relay is the primary live path, and
     * it keeps firing comets while this poll is throttled -- so the green
     * pill reading "connected - listening for AMM events" is TRUE at the
     * same time, and claiming the live feed is paused contradicted a pill
     * that was being honest. The note now names only what actually stopped. */
    PAUSED_LABEL: 'Event catch-up paused \u2014 retrying'
  };

  if (typeof module === 'object' && module.exports) {
    module.exports = api;                 // node, for tests
  } else {
    root.PoolsFeedBackoff = api;          // browser
  }
})(typeof self !== 'undefined' ? self : this);
