/* Node assertions for the /pools live-feed backoff ladder.
 *
 * FAKE CLOCK, FAKE FETCH, NO NETWORK. The module deliberately owns no clock
 * and no fetch -- the caller hands it a status code and a Retry-After header
 * -- which is what lets the 60s ceiling be asserted without sleeping for a
 * minute. Driven by tests/test_pools_feed_backoff.py so it runs in the same
 * pytest chain as everything else.
 */
'use strict';
const assert = require('assert');
const path = require('path');
const B = require(path.join(__dirname, '..', '..', 'static', 'js',
                            'pools_feed_backoff.js'));

let passed = 0;
function test(name, fn) {
  fn();
  passed += 1;
  console.log('  ok  ' + name);
}

/* ── a fake clock: nothing in the module reads a real one ─────────────── */
function FakeClock() {
  this.now = 0;
  this.timers = [];
}
FakeClock.prototype.setTimeout = function (fn, ms) {
  this.timers.push({ at: this.now + ms, fn: fn });
  return this.timers.length - 1;
};
FakeClock.prototype.advance = function (ms) {
  const until = this.now + ms;
  this.timers.sort((a, b) => a.at - b.at);
  while (this.timers.length && this.timers[0].at <= until) {
    const t = this.timers.shift();
    this.now = t.at;
    t.fn();
  }
  this.now = until;
};

/* ── a fake fetch: returns queued responses, records call times ───────── */
function fakeFetch(clock, queue) {
  const calls = [];
  const fn = function () {
    calls.push(clock.now);
    const next = queue.length ? queue.shift() : { ok: true, status: 200 };
    return {
      ok: next.ok,
      status: next.status,
      headers: { get: (h) => (h === 'Retry-After' ? (next.retryAfter ?? null) : null) }
    };
  };
  fn.calls = calls;
  return fn;
}

// ── 1. the backoff sequence and the ceiling ──────────────────────────────

test('ladder is 3s, 6s, 12s, 24s then 60s', () => {
  const f = B.create();
  assert.strictEqual(f.delay(), 3000, 'healthy cadence');
  const got = [];
  for (let i = 0; i < 6; i++) { f.onFailure(429, null); got.push(f.delay()); }
  assert.deepStrictEqual(got, [3000, 6000, 12000, 24000, 60000, 60000]);
});

test('ceiling holds and never doubles past 60s', () => {
  const f = B.create();
  for (let i = 0; i < 25; i++) f.onFailure(429, null);
  assert.strictEqual(f.delay(), 60000);
  assert.strictEqual(f.ceilMs, 60000);
});

test('24s does NOT double to 48s -- the ceiling is a chosen value', () => {
  const f = B.create();
  for (let i = 0; i < 4; i++) f.onFailure(429, null);
  assert.strictEqual(f.delay(), 24000);
  f.onFailure(429, null);
  assert.strictEqual(f.delay(), 60000, 'jumps 24 -> 60, not 24 -> 48');
});

test('5xx escalates the same ladder as 429', () => {
  const f = B.create();
  f.onFailure(503, null); f.onFailure(500, null);
  assert.strictEqual(f.delay(), 6000);
  assert.ok(f.isPaused());
});

test('4xx that is not 429 keeps the normal cadence and does not pause', () => {
  const f = B.create();
  f.onFailure(404, null);
  assert.strictEqual(f.delay(), 3000);
  assert.strictEqual(f.isPaused(), false,
    'backing off on a 404 would smooth a real bug into a trickle');
});

// ── 2. Retry-After is respected ──────────────────────────────────────────

test('Retry-After is used when LONGER than the ladder', () => {
  const f = B.create();
  f.onFailure(429, '120');
  assert.strictEqual(f.delay(), 120000);
});

test('Retry-After is ignored when SHORTER than the ladder', () => {
  const f = B.create();
  f.onFailure(429, null); f.onFailure(429, null); f.onFailure(429, null);
  assert.strictEqual(f.delay(), 12000);
  f.onFailure(429, '1');
  assert.ok(f.delay() >= 12000, 'a server asking us back sooner earns nothing');
});

test('Retry-After: 0 cannot breach the 3s floor', () => {
  const f = B.create();
  f.onFailure(429, '0');
  assert.strictEqual(f.delay(), 3000);
});

test('HTTP-date Retry-After is ignored rather than half-parsed', () => {
  assert.strictEqual(B.parseRetryAfter('Wed, 02 Dec 2026 19:00:00 GMT'), null);
  assert.strictEqual(B.parseRetryAfter('120'), 120000);
  assert.strictEqual(B.parseRetryAfter(''), null);
  assert.strictEqual(B.parseRetryAfter(null), null);
  assert.strictEqual(B.parseRetryAfter('-5'), null);
});

// ── 3. the cadence resets on success ─────────────────────────────────────

test('first success goes straight back to 3s from the ceiling', () => {
  const f = B.create();
  for (let i = 0; i < 10; i++) f.onFailure(429, null);
  assert.strictEqual(f.delay(), 60000);
  f.onSuccess();
  assert.strictEqual(f.delay(), 3000, 'no gradual ramp-down, straight back');
  assert.strictEqual(f.isPaused(), false);
});

test('success clears a long Retry-After too', () => {
  const f = B.create();
  f.onFailure(429, '600');
  assert.strictEqual(f.delay(), 600000);
  f.onSuccess();
  assert.strictEqual(f.delay(), 3000);
});

// ── 4. the paused note appears and clears ────────────────────────────────

test('isPaused drives the note: false -> true -> false', () => {
  const f = B.create();
  const seen = [f.isPaused()];
  f.onFailure(429, null); seen.push(f.isPaused());
  f.onFailure(429, null); seen.push(f.isPaused());
  f.onSuccess();          seen.push(f.isPaused());
  assert.deepStrictEqual(seen, [false, true, true, false]);
});

test('the exact microcopy is pinned in the module', () => {
  assert.strictEqual(B.PAUSED_LABEL, 'Event catch-up paused \u2014 retrying');
  assert.ok(B.PAUSED_LABEL.includes('\u2014'), 'em dash, not a hyphen');
});

test('the note does NOT claim the whole live feed is paused', () => {
  // Comets have two sources: the WebSocket relay (pools.html:1118,
  // worker-independent) and this recent_events poll (:1021). The relay keeps
  // firing while the poll is throttled, so the green pill's "connected -
  // listening for AMM events" is TRUE at the same moment. A note reading
  // "Live feed paused" contradicted a pill that was being honest.
  assert.ok(!/live feed/i.test(B.PAUSED_LABEL),
    'must not overstate: the relay is still live, only catch-up stopped');
  assert.ok(/catch-up/i.test(B.PAUSED_LABEL), 'name what actually stopped');
});

// ── 5. the loop contract: fake clock + fake fetch, never faster than 3s ──

test('a throttled loop slows down instead of hammering at 3s', () => {
  const clock = new FakeClock();
  const queue = [
    { ok: false, status: 429 }, { ok: false, status: 429 },
    { ok: false, status: 429 }, { ok: true, status: 200 }
  ];
  const fetchFn = fakeFetch(clock, queue);
  const f = B.create();

  function tick() {
    const r = fetchFn();
    if (r.ok) f.onSuccess();
    else f.onFailure(r.status, r.headers.get('Retry-After'));
    clock.setTimeout(tick, Math.max(f.baseMs, f.delay()));
  }
  clock.setTimeout(tick, f.baseMs);
  clock.advance(100000);

  const gaps = fetchFn.calls.slice(1).map((t, i) => t - fetchFn.calls[i]);
  assert.ok(gaps.every((g) => g >= 3000), 'never polled faster than 3s: ' + gaps);
  assert.deepStrictEqual(gaps.slice(0, 3), [3000, 6000, 12000]);
});

test('a feed throttled for the whole window stops hammering', () => {
  // NOTE: my first version of this asserted a low call count on a queue that
  // RECOVERED mid-window, and failed at 29 calls. That was the assertion
  // being wrong, not the code: once the 200 arrives the ladder resets to 3s
  // and polling every 3s for the remaining ~79s is exactly correct. To
  // measure "stops hammering" the window has to stay throttled throughout.
  const clock = new FakeClock();
  const fetchFn = fakeFetch(clock, []);         // empty queue -> see below
  // Override: every response is a 429 for the whole run.
  const always429 = function () {
    fetchFn.calls.push(clock.now);
    return {
      ok: false, status: 429,
      headers: { get: () => null }
    };
  };
  always429.calls = fetchFn.calls;
  const f = B.create();

  function tick() {
    const r = always429();
    if (r.ok) f.onSuccess();
    else f.onFailure(r.status, r.headers.get('Retry-After'));
    clock.setTimeout(tick, Math.max(f.baseMs, f.delay()));
  }
  clock.setTimeout(tick, f.baseMs);
  clock.advance(100000);

  // The old setInterval(3s) would have fired ~33 times in this window.
  assert.ok(always429.calls.length <= 6,
    'throttled loop made ' + always429.calls.length + ' calls in 100s');
  assert.ok(always429.calls.length >= 3, 'should still be retrying, not dead');

  // Gaps are the ladder PREFIX, derived from the module rather than
  // hand-written: my first two attempts at this hard-coded the wrong numbers
  // (forgetting that the first failure yields ladder[0] = 3000, not 6000),
  // which made the test wrong twice while the code was right both times.
  const gaps = always429.calls.slice(1).map((t, i) => t - always429.calls[i]);
  assert.deepStrictEqual(gaps, B.LADDER_MS.slice(0, gaps.length),
    'gaps should walk the ladder in order: ' + gaps);
  assert.ok(gaps.every((g) => g >= 3000), 'floor holds while throttled');
});

test('recovered loop returns to a steady 3s cadence', () => {
  const clock = new FakeClock();
  const fetchFn = fakeFetch(clock, [{ ok: false, status: 429 }]);
  const f = B.create();
  function tick() {
    const r = fetchFn();
    if (r.ok) f.onSuccess();
    else f.onFailure(r.status, r.headers.get('Retry-After'));
    clock.setTimeout(tick, Math.max(f.baseMs, f.delay()));
  }
  clock.setTimeout(tick, f.baseMs);
  clock.advance(30000);
  const gaps = fetchFn.calls.slice(1).map((t, i) => t - fetchFn.calls[i]);
  assert.ok(gaps.slice(-3).every((g) => g === 3000),
    'should settle at 3s after recovery: ' + gaps);
});

console.log('\n  ' + passed + ' passed');
