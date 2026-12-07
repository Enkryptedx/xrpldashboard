/* Node assertions for live_stream.js's primary-first reconnect.
 *
 * FAKE CLOCK, FAKE WEBSOCKET, NO NETWORK. Drives the REAL
 * static/js/live_stream.js rather than a copy of its ladder, so the shipped
 * decision is what gets asserted. Run by
 * tests/test_live_stream_primary_first.py so it joins the same pytest chain.
 *
 * WHY. ws.onclose used to do urlIdx++ on ANY close, so one blip on a
 * long-open tab stepped straight to public data: 750 walker_node_fallback
 * `browser_wss` rows in 7 days, ~107/day, every one a cascade away from our
 * own relay. A tunnel re-handshake or a laptop wake is not our node failing.
 *
 * Second bug fixed here: the watchdog did urlIdx++ AND closed the socket,
 * and onclose then incremented again -- so a watchdog trip advanced TWO
 * URLs and skipped a candidate outright.
 */
'use strict';
const assert = require('assert');
const path = require('path');

const PRIMARY = 'wss://wss.xrpldashboard.com';
const CLUSTER = 'wss://xrplcluster.com';

let passed = 0;
function test(name, fn) {
  fn();
  passed += 1;
  console.log('  ok - ' + name);
}

// ── harness ────────────────────────────────────────────────────────────
// Fresh module + fresh fakes per scenario: live_stream.js is an IIFE that
// connects on load and guards with `if (window.LiveStream) return`.
function boot() {
  let now = 0;
  const timers = [];
  const opened = [];

  global.setTimeout = (fn, ms) => {
    timers.push({ at: now + (ms || 0), fn, live: true });
    return timers.length - 1;
  };
  global.clearTimeout = (id) => { if (timers[id]) timers[id].live = false; };
  // The background primary-retry interval is out of scope here; swallow it.
  global.setInterval = () => 0;
  global.clearInterval = () => {};

  function advance(ms) {
    const target = now + ms;
    for (;;) {
      const due = timers
        .map((t, i) => ({ t, i }))
        .filter((x) => x.t.live && x.t.at <= target)
        .sort((a, b) => a.t.at - b.t.at)[0];
      if (!due) break;
      due.t.live = false;
      now = Math.max(now, due.t.at);
      due.t.fn();
    }
    now = target;
  }

  function FakeWS(url) {
    opened.push(url);
    this.url = url;
    FakeWS.last = this;
  }
  FakeWS.prototype.send = function () {};
  FakeWS.prototype.close = function () {
    if (this.onclose) this.onclose();
  };
  global.WebSocket = FakeWS;

  // NOT setting global.navigator: node >=22 defines it as a getter-only
  // property, so assigning throws. The module only touches it behind a
  // `typeof navigator.sendBeacon === 'function'` guard, and node's own
  // navigator has no sendBeacon, so the fetch branch is taken harmlessly.
  global.window = {
    addEventListener: () => {},
    LIVE_STREAM_WSS_PRIMARY: PRIMARY
  };

  const p = path.join(__dirname, '..', '..', 'static', 'js', 'live_stream.js');
  delete require.cache[require.resolve(p)];
  require(p);

  const LS = global.window.LiveStream;
  return {
    LS, opened, advance, FakeWS,
    // a close on the socket the module currently holds
    drop() { FakeWS.last.onclose(); },
    // open + first ledger on the socket the module currently holds
    deliverLedger() {
      const ws = FakeWS.last;
      if (ws.onopen) ws.onopen();
      ws.onmessage({ data: JSON.stringify({ type: 'ledgerClosed', ledger_index: 1 }) });
    }
  };
}

// ── the ladder ─────────────────────────────────────────────────────────

test('connects to the primary first', () => {
  const h = boot();
  assert.strictEqual(h.opened[0], PRIMARY);
  assert.strictEqual(h.LS.isOnPrimary(), true);
});

test('one close does NOT step to public -- retries the primary at 2s', () => {
  const h = boot();
  h.drop();
  assert.strictEqual(h.LS.getCurrentUrl(), PRIMARY, 'must stay on primary');
  h.advance(1999);
  assert.strictEqual(h.opened.length, 1, 'must not reconnect before 2s');
  h.advance(1);
  assert.strictEqual(h.opened[1], PRIMARY);
});

test('second close retries the primary at 6s, still not public', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop();
  assert.strictEqual(h.LS.getCurrentUrl(), PRIMARY);
  h.advance(5999);
  assert.strictEqual(h.opened.length, 2);
  h.advance(1);
  assert.strictEqual(h.opened[2], PRIMARY, 'third attempt is still our node');
});

test('third consecutive failure concedes and steps to public', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop();                        // 3rd === PRIMARY_FAIL_LIMIT
  assert.strictEqual(h.LS.isOnPrimary(), false, 'now conceded');
  h.advance(1500);                 // reconnectDelay
  assert.strictEqual(h.opened[3], CLUSTER);
});

test('the whole ladder tries our node 3 times before any public step', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(1500);
  const primaryAttempts = h.opened.filter((u) => u === PRIMARY).length;
  assert.strictEqual(primaryAttempts, 3, h.opened.join(', '));
  assert.strictEqual(h.opened[h.opened.length - 1], CLUSTER);
});

// ── the counter resets ─────────────────────────────────────────────────

test('a successful primary ledger forgives earlier failures', () => {
  const h = boot();
  h.drop(); h.advance(2000);       // failure 1
  h.deliverLedger();               // our node delivers -> forgiven
  h.drop();                        // this is failure 1 again, not 2
  assert.strictEqual(h.LS.getCurrentUrl(), PRIMARY);
  h.advance(2000);
  h.drop();                        // failure 2
  assert.strictEqual(h.LS.getCurrentUrl(), PRIMARY, 'still not conceded');
});

test('an hours-old blip cannot accumulate into a step', () => {
  const h = boot();
  for (let i = 0; i < 5; i++) {
    h.drop(); h.advance(2000);
    h.deliverLedger();             // recovers every time
  }
  assert.strictEqual(h.LS.isOnPrimary(), true);
  assert.ok(h.opened.every((u) => u === PRIMARY), h.opened.join(', '));
});

// ── the watchdog no longer double-steps ────────────────────────────────

test('a watchdog trip advances ONE url, not two', () => {
  const h = boot();
  const ws = h.FakeWS.last;
  if (ws.onopen) ws.onopen();      // arms the 15s primary watchdog
  h.advance(15000);                // no ledger -> watchdog closes the socket
  // That close is failure #1, so we must still be on the primary -- and we
  // must NOT have skipped to index 2 (s2.ripple.com).
  assert.strictEqual(h.LS.getCurrentUrl(), PRIMARY,
    'watchdog must not step on its own');
  h.advance(2000);
  assert.strictEqual(h.opened[1], PRIMARY);
});

test('three watchdog trips land on the FIRST public url, never skipping one', () => {
  const h = boot();
  for (let i = 0; i < 3; i++) {
    const ws = h.FakeWS.last;
    if (ws.onopen) ws.onopen();
    h.advance(15000);
    h.advance(20000);              // let whichever retry is pending fire
  }
  assert.ok(h.opened.indexOf(CLUSTER) !== -1,
    'must try xrplcluster (index 1), not jump past it: ' + h.opened.join(', '));
});

console.log('\n  ' + passed + ' passed');
