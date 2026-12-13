/* Node assertions for the SHARED primary-first WSS retry ladder.
 *
 * FAKE CLOCK, FAKE WEBSOCKET, FAKE FETCH, NO NETWORK. Drives the REAL
 * static/js/wss_ladder.js rather than a copy of its ladder, so what gets
 * asserted is the decision the /tokens and /wallet sockets actually ship.
 * Run by tests/test_wss_ladder.py so it joins the same pytest chain.
 *
 * WHY THIS SUITE EXISTS. The page sockets on tokens.html and wallet.html
 * never had the ladder live_stream.js earned through two bug fixes: each
 * tried our node, conceded after 2 consecutive closes, switched to the one
 * configured fallback for the rest of the tab, and never came back. Measured
 * read-only 2026-12-13: 53 walker_node_fallback rows carrying a BARE primary
 * label between 2026-11-23 and 2026-12-13, every one to xrplcluster, the
 * per-period count rising 9 -> 10 -> 11 while live_stream.js's fell.
 *
 * The two bugs this ladder is a port of, both asserted below:
 *   - onclose must NOT step on a single blip (a tunnel re-handshake or a
 *     laptop wake is not our node failing);
 *   - the watchdog must close the socket WITHOUT advancing urlIdx, because
 *     onclose owns step-or-retry -- doing both advanced TWO urls and skipped
 *     a candidate outright.
 *
 * The module takes WebSocket/fetch/navigator by injection, so nothing here
 * touches node's real globals except the clock.
 */
'use strict';
const assert = require('assert');
const path = require('path');

const MODULE_PATH = path.join(__dirname, '..', '..', 'static', 'js',
                              'wss_ladder.js');
const L = require(MODULE_PATH);

const PRIMARY = 'wss://wss.xrpldashboard.com';
const CLUSTER = 'wss://xrplcluster.com';
const S2 = 'wss://s2.ripple.com';
const S1 = 'wss://s1.ripple.com';

let passed = 0;
function test(name, fn) {
  fn();
  passed += 1;
  console.log('  ok - ' + name);
}

// ── fake clock ─────────────────────────────────────────────────────────
// Date.now() is faked too, not just the timers: the watchdog compares
// Date.now() - lastDataAt against PRIMARY_WATCHDOG_MS, so a real Date.now()
// beside a fake timer clock would make every watchdog trip return early and
// the suite would assert a watchdog that never fires.
let now = 0;
let timers = [];

// Handles are 1-BASED, like a browser's. A 0 handle is the subtle trap here:
// code guarding with `if (timer)` instead of `if (timer !== null)` silently
// fails to clear handle 0, so the watchdog survives the very frame that
// should have disarmed it and tears the socket down 15s later. Returning
// `timers.length - 1` handed out 0 first and reproduced exactly that, which
// looked like a module bug and was really a harness bug.
global.setTimeout = function (fn, ms) {
  timers.push({ at: now + (ms || 0), fn: fn, live: true, every: null });
  return timers.length;
};
global.clearTimeout = function (id) {
  if (timers[id - 1]) timers[id - 1].live = false;
};
global.setInterval = function (fn, ms) {
  timers.push({ at: now + (ms || 0), fn: fn, live: true, every: (ms || 0) });
  return timers.length;
};
global.clearInterval = function (id) {
  if (timers[id - 1]) timers[id - 1].live = false;
};
Date.now = function () { return now; };

function advance(ms) {
  const target = now + ms;
  for (;;) {
    let due = null;
    for (let i = 0; i < timers.length; i++) {
      const t = timers[i];
      if (!t.live || t.at > target) continue;
      if (!due || t.at < due.at) due = t;
    }
    if (!due) break;
    now = Math.max(now, due.at);
    if (due.every) due.at = now + due.every;
    else due.live = false;
    due.fn();
  }
  now = target;
}

// ── harness ────────────────────────────────────────────────────────────
function boot(opts) {
  opts = opts || {};
  now = 0;
  timers = [];

  const opened = [];
  const beacons = [];

  function FakeWS(url) {
    opened.push(url);
    this.url = url;
    this.sent = [];
    FakeWS.last = this;
  }
  FakeWS.prototype.send = function (payload) { this.sent.push(payload); };
  FakeWS.prototype.close = function () { if (this.onclose) this.onclose(); };

  function fakeFetch(url) {
    beacons.push(url);
    return { catch: function () { return this; } };
  }

  const states = [];
  const messages = [];
  const openUrls = [];

  const ladder = L.create({
    primaryUrl: ('primaryUrl' in opts) ? opts.primaryUrl : PRIMARY,
    WebSocket: FakeWS,
    fetch: fakeFetch,
    // Deliberately no sendBeacon, so the fetch branch is taken and the
    // telemetry URL is observable.
    navigator: {},
    onOpen: function (ws, url) { openUrls.push(url); },
    onMessage: function (msg, ws, url) { messages.push({ msg: msg, url: url }); },
    onState: function (state, url) { states.push([state, url]); }
  });

  const h = {
    ladder: ladder, opened: opened, beacons: beacons, states: states,
    messages: messages, openUrls: openUrls, FakeWS: FakeWS, advance: advance,
    open: function () { if (FakeWS.last.onopen) FakeWS.last.onopen(); },
    drop: function () { if (FakeWS.last.onclose) FakeWS.last.onclose(); },
    deliver: function (payload) {
      FakeWS.last.onmessage({ data: JSON.stringify(payload || { ok: 1 }) });
    },
    now: function () { return now; }
  };
  ladder.connect();
  return h;
}

// ── the published contract ─────────────────────────────────────────────

test('constants are the agreed ladder: 3 limit, [2000,6000,18000], 15s, 30s', () => {
  assert.strictEqual(L.PRIMARY_FAIL_LIMIT, 3);
  assert.deepStrictEqual(L.PRIMARY_BACKOFF_MS, [2000, 6000, 18000]);
  assert.strictEqual(L.PRIMARY_WATCHDOG_MS, 15000);
  assert.strictEqual(L.PRIMARY_RETRY_MS, 30000);
});

test('THREE public targets -- the whole point for the page sockets', () => {
  assert.deepStrictEqual(L.PUBLIC_URLS, [CLUSTER, S2, S1]);
  assert.strictEqual(L.PUBLIC_URLS.length, 3,
    'the page sockets had exactly ONE fallback before this module');
});

test('primary is prepended, giving 4 targets in order', () => {
  const h = boot();
  assert.deepStrictEqual(h.ladder.urls(), [PRIMARY, CLUSTER, S2, S1]);
});

test('a primary that IS a public url is not duplicated', () => {
  // app.py defaults primary == fallback == xrplcluster when no own node is
  // configured; the ladder must not then list xrplcluster twice.
  const h = boot({ primaryUrl: CLUSTER });
  assert.deepStrictEqual(h.ladder.urls(), [CLUSTER, S2, S1]);
  assert.strictEqual(h.ladder.isOnPrimary(), true);
});

// ── ladder ORDER ───────────────────────────────────────────────────────

test('connects to the primary first', () => {
  const h = boot();
  assert.strictEqual(h.opened[0], PRIMARY);
  assert.strictEqual(h.ladder.isOnPrimary(), true);
});

test('one close does NOT step to public -- retries the primary at 2s', () => {
  const h = boot();
  h.drop();
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY, 'must stay on primary');
  h.advance(1999);
  assert.strictEqual(h.opened.length, 1, 'must not reconnect before 2s');
  h.advance(1);
  assert.strictEqual(h.opened[1], PRIMARY);
});

test('second close retries the primary at 6s, still not public', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop();
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY);
  h.advance(5999);
  assert.strictEqual(h.opened.length, 2);
  h.advance(1);
  assert.strictEqual(h.opened[2], PRIMARY, 'third attempt is still our node');
});

test('third consecutive failure concedes and steps to the first public url', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop();                        // 3rd === PRIMARY_FAIL_LIMIT
  assert.strictEqual(h.ladder.isOnPrimary(), false, 'now conceded');
  h.advance(1500);                 // reconnectDelay
  assert.strictEqual(h.opened[3], CLUSTER);
});

test('the whole ladder tries our node exactly 3 times before any public step', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(1500);
  const primaryAttempts = h.opened.filter((u) => u === PRIMARY).length;
  assert.strictEqual(primaryAttempts, 3, h.opened.join(', '));
  assert.strictEqual(h.opened[h.opened.length - 1], CLUSTER);
});

test('it walks public targets in order and never skips one', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);       // -> cluster
  assert.strictEqual(h.ladder.currentUrl(), CLUSTER);
  h.drop(); h.advance(4000);       // -> s2
  assert.strictEqual(h.ladder.currentUrl(), S2);
  h.drop(); h.advance(8000);       // -> s1
  assert.strictEqual(h.ladder.currentUrl(), S1);
  assert.deepStrictEqual(
    h.opened.filter((u, i) => h.opened.indexOf(u) === i),
    [PRIMARY, CLUSTER, S2, S1]);
});

// ── the watchdog must not double-step ──────────────────────────────────

test('the watchdog is armed only on the primary', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);       // now on cluster
  assert.strictEqual(h.ladder.isOnPrimary(), false);
  const before = h.opened.length;
  h.open();
  h.advance(60000);                // no data, but no watchdog on a fallback
  assert.strictEqual(h.opened.length, before,
    'a public socket must not be watchdogged into a reconnect');
});

test('a watchdog trip advances ONE url, not two', () => {
  const h = boot();
  h.open();                        // arms the 15s primary watchdog
  h.advance(15000);                // no data -> watchdog closes the socket
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY,
    'watchdog must not step on its own; onclose owns that');
  h.advance(2000);
  assert.strictEqual(h.opened[1], PRIMARY);
});

test('three watchdog trips land on the FIRST public url, never skipping one', () => {
  const h = boot();
  for (let i = 0; i < 3; i++) {
    h.open();
    h.advance(15000);
    h.advance(20000);
  }
  assert.ok(h.opened.indexOf(CLUSTER) !== -1,
    'must try xrplcluster (index 1), not jump past it: ' + h.opened.join(', '));
  assert.strictEqual(h.opened.indexOf(S2), -1,
    'must not have reached s2 yet: ' + h.opened.join(', '));
});

test('ANY inbound frame disarms the watchdog, not just an interesting one', () => {
  // token_top100_transactions only fires on a matching trade and can be
  // minutes apart on a quiet market; keyed on interesting frames only, a 15s
  // watchdog would close a perfectly healthy tokens socket over and over.
  const h = boot();
  h.open();
  h.advance(14000);
  h.deliver({ type: 'response', status: 'success' });   // a mere ack
  h.advance(60000);
  assert.strictEqual(h.opened.length, 1,
    'an acked-but-quiet socket must be left alone: ' + h.opened.join(', '));
});

// ── RECOVERY ───────────────────────────────────────────────────────────

test('a successful primary frame forgives earlier failures', () => {
  const h = boot();
  h.drop(); h.advance(2000);       // failure 1
  h.open(); h.deliver();           // our node delivers -> forgiven
  h.drop();                        // this is failure 1 again, not 2
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY);
  h.advance(2000);
  h.drop();                        // failure 2
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY, 'still not conceded');
});

test('an hours-long series of blips cannot accumulate into a step', () => {
  const h = boot();
  for (let i = 0; i < 5; i++) {
    h.drop(); h.advance(2000);
    h.open(); h.deliver();         // recovers every time
  }
  assert.strictEqual(h.ladder.isOnPrimary(), true);
  assert.ok(h.opened.every((u) => u === PRIMARY), h.opened.join(', '));
});

test('once live on a fallback, the 30s retry returns the reader to our node', () => {
  // This is the capability the page sockets lacked ENTIRELY: the old code
  // conceded for the rest of the tab and only a reload came back.
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  assert.strictEqual(h.ladder.currentUrl(), CLUSTER);
  h.open(); h.deliver();                       // fallback proves live
  assert.strictEqual(h.ladder._state().retrying, true,
    'landing live on a fallback must start the background primary retry');
  h.advance(30000);                            // retry fires -> closes socket
  h.advance(2000);                             // reconnect
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY,
    'must be back on our node without a reload: ' + h.opened.join(', '));
  assert.strictEqual(h.opened[h.opened.length - 1], PRIMARY);
});

test('back on the primary and live, the background retry stops', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  h.open(); h.deliver();
  h.advance(30000); h.advance(2000);
  h.open(); h.deliver();                       // primary live again
  assert.strictEqual(h.ladder.isOnPrimary(), true);
  assert.strictEqual(h.ladder._state().retrying, false,
    'the retry interval must be cleared once we are home');
  assert.strictEqual(h.ladder._state().primaryFailures, 0,
    'a live primary resets the failure count');
});

// ── telemetry ──────────────────────────────────────────────────────────

test('telemetry posts the FULL wss:// url, never a bare host label', () => {
  // The bare label is exactly what made the 53 rows unattributable: it is
  // the tell that distinguished a page socket from live_stream.js.
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  h.open(); h.deliver();
  assert.strictEqual(h.beacons.length, 1, 'exactly one ping');
  const url = h.beacons[0];
  assert.ok(url.indexOf('source=browser_wss') !== -1, url);
  assert.ok(url.indexOf(encodeURIComponent(PRIMARY)) !== -1,
    'primary must be the full wss:// url: ' + url);
  assert.ok(url.indexOf(encodeURIComponent(CLUSTER)) !== -1,
    'fallback must be the full wss:// url: ' + url);
  assert.ok(url.indexOf('primary=wss.xrpldashboard.com') === -1,
    'a bare host label is the bug this replaces: ' + url);
});

test('telemetry does not fire while we are still on the primary', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.open(); h.deliver();
  h.drop(); h.advance(2000);
  assert.deepStrictEqual(h.beacons, [],
    'primary->primary rows were the bulk of the 2026-09 false positives');
});

test('telemetry fires at most once per session', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  h.open(); h.deliver();
  h.drop(); h.advance(4000);
  h.open(); h.deliver();                       // live on s2 as well
  assert.strictEqual(h.beacons.length, 1, h.beacons.join(' | '));
});

// ── the caller's contract ──────────────────────────────────────────────

test('onOpen is handed the url, so a caller can branch its payload', () => {
  const h = boot();
  assert.deepStrictEqual(h.openUrls, []);
  h.open();
  assert.deepStrictEqual(h.openUrls, [PRIMARY]);
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  h.open();
  assert.strictEqual(h.openUrls[h.openUrls.length - 1], CLUSTER,
    'wallet.html needs this to pick the public per-account sub');
});

test('onMessage receives the frame and the url it arrived on', () => {
  const h = boot();
  h.open();
  h.deliver({ type: 'transaction', validated: true });
  assert.strictEqual(h.messages.length, 1);
  assert.deepStrictEqual(JSON.parse(h.messages[0].msg.data),
    { type: 'transaction', validated: true });
  assert.strictEqual(h.messages[0].url, PRIMARY);
});

test('a throwing caller cannot break the socket or the ladder', () => {
  // The /tokens and /wallet onmessage handlers are load-bearing; one throw
  // used to detach onmessage from the WS and freeze the visual for the rest
  // of the session. The module swallows caller throws on purpose.
  now = 0;
  timers = [];
  const opened = [];
  let calls = 0;

  function FakeWS(url) { opened.push(url); this.url = url; FakeWS.last = this; }
  FakeWS.prototype.send = function () {};
  FakeWS.prototype.close = function () { if (this.onclose) this.onclose(); };

  const ladder = L.create({
    primaryUrl: PRIMARY,
    WebSocket: FakeWS,
    fetch: function () { return { catch: function () { return this; } }; },
    navigator: {},
    onOpen: function () { throw new Error('boom in onOpen'); },
    onMessage: function () { calls += 1; throw new Error('boom in onMessage'); }
  });
  ladder.connect();

  assert.doesNotThrow(function () { FakeWS.last.onopen(); },
    'a throwing onOpen must not escape the module');
  assert.doesNotThrow(function () {
    FakeWS.last.onmessage({ data: '{"type":"transaction"}' });
  }, 'a throwing onMessage must not escape the module');
  assert.strictEqual(calls, 1, 'the caller was still invoked');

  // And the ladder still works afterwards: the throw must not have eaten
  // the proof-of-life or the step-or-retry decision.
  assert.strictEqual(ladder._state().primaryFailures, 0,
    'the frame still counted as proof of life despite the throw');
  FakeWS.last.onclose();
  assert.strictEqual(ladder.currentUrl(), PRIMARY);
  advance(2000);
  assert.strictEqual(opened.length, 2, 'it still reconnected: ' + opened.join(', '));
  ladder.stop();
});

test('stop() ends the session: no further sockets, no retry timer', () => {
  const h = boot();
  h.drop(); h.advance(2000);
  h.drop(); h.advance(6000);
  h.drop(); h.advance(2000);
  h.open(); h.deliver();                       // retry interval running
  const before = h.opened.length;
  h.ladder.stop();
  h.advance(300000);
  assert.strictEqual(h.opened.length, before,
    'nothing may reconnect after stop(): ' + h.opened.join(', '));
});

// ── the optional proof-of-life predicate (PR 2) ──────────────────────

function bootWithPredicate(pred) {
  now = 0;
  timers = [];
  const opened = [];
  function FakeWS(url) { opened.push(url); this.url = url; FakeWS.last = this; }
  FakeWS.prototype.send = function () {};
  FakeWS.prototype.close = function () { if (this.onclose) this.onclose(); };
  const ladder = L.create({
    primaryUrl: PRIMARY,
    WebSocket: FakeWS,
    fetch: function () { return { catch: function () { return this; } }; },
    navigator: {},
    isProofOfLife: pred
  });
  ladder.connect();
  return {
    ladder: ladder, opened: opened, FakeWS: FakeWS,
    open: function () { if (FakeWS.last.onopen) FakeWS.last.onopen(); },
    deliver: function (o) { FakeWS.last.onmessage({ data: JSON.stringify(o) }); }
  };
}

test('default: every frame counts as proof of life', () => {
  // The page sockets depend on this -- a quiet market can leave
  // token_top100_transactions minutes apart.
  const h = boot();
  h.open();
  h.deliver({ type: 'response', status: 'success' });
  advance(60000);
  assert.strictEqual(h.opened.length, 1, h.opened.join(', '));
});

test('a predicate narrows which frames disarm the watchdog', () => {
  // live_stream.js's watchdog has always been a LEDGER watchdog. An ERROR
  // ack is a frame but not a ledger, and must NOT keep a dead primary
  // socket alive.
  const h = bootWithPredicate(function (msg) {
    var d;
    try { d = JSON.parse(msg.data); } catch (e) { return false; }
    return !!(d && d.type === 'ledgerClosed');
  });
  h.open();
  h.deliver({ type: 'response', error: 'unknownStream' });  // not a ledger
  advance(15000);                                           // watchdog trips
  assert.strictEqual(h.opened.length, 1,
    'the trip only CLOSES; the reconnect is still pending its backoff');
  advance(2000);                                            // staged backoff
  assert.strictEqual(h.opened.length, 2,
    'an error ack must not disarm the ledger watchdog: ' + h.opened.join(', '));
  assert.strictEqual(h.ladder.currentUrl(), PRIMARY,
    'and the trip must not step on its own');
});

test('a frame the predicate ACCEPTS does disarm the watchdog', () => {
  const h = bootWithPredicate(function (msg) {
    var d;
    try { d = JSON.parse(msg.data); } catch (e) { return false; }
    return !!(d && d.type === 'ledgerClosed');
  });
  h.open();
  h.deliver({ type: 'ledgerClosed', ledger_index: 1 });
  advance(60000);
  assert.strictEqual(h.opened.length, 1,
    'a real ledger must keep the socket: ' + h.opened.join(', '));
});

test('a THROWING predicate fails safe -- the frame counts', () => {
  // Wrongly keeping a live socket is far cheaper than wrongly tearing down
  // a healthy one, so a broken predicate must not become a reconnect loop.
  const h = bootWithPredicate(function () { throw new Error('boom'); });
  h.open();
  h.deliver({ type: 'ledgerClosed', ledger_index: 1 });
  advance(60000);
  assert.strictEqual(h.opened.length, 1,
    'a throwing predicate must not cause a teardown: ' + h.opened.join(', '));
});

test('noteData() is idempotent per socket, so a caller cannot double-count', () => {
  const h = boot();
  h.open();
  h.deliver();
  h.ladder.noteData();
  h.ladder.noteData();
  assert.strictEqual(h.ladder._state().primaryFailures, 0);
  assert.strictEqual(h.opened.length, 1);
});

console.log('\n  ' + passed + ' passed');
