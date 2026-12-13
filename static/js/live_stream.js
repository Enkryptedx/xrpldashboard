/* Shared live XRPL ledger stream. One WebSocket per page, many subscribers.
 *
 * The XRPL `ledger` stream pushes a `ledgerClosed` event every time a
 * ledger is validated (~3.5s cadence). Any panel that wants to react to
 * a real ledger close — the liveness chip, the home ticker, the /health
 * heartbeat — subscribes via LiveStream.onLedger(cb). No polling, no
 * server hop, no fake ticks.
 *
 * Why browser-direct WS instead of server-mediated SSE: the public ledger
 * stream is free, low-volume (~17 events/min), and CSP already allows
 * wss://xrplcluster.com. Going through Flask would tie up gunicorn workers
 * for every connected tab on the Render free tier. This is cheaper and
 * lower-latency for the panels that just need "did a ledger just close."
 *
 * Own-node primary: when the template injects
 * window.LIVE_STREAM_WSS_PRIMARY (differs from fallback), that URL is tried
 * first. Since 2026-12-13 (PR 2) the whole primary-first ladder -- url list,
 * 15s ledger watchdog, 3-strike fail limit with staged backoff, 30s
 * background primary retry and the /api/walker-node-fallback ping -- lives
 * in static/js/wss_ladder.js, shared with the /tokens and /wallet sockets.
 * This file is a LEDGER CLIENT on top of it: subscribe payload, ledger
 * parsing, the three-state source sentence, and the subscriber API.
 * templates/_head_meta.html loads the module immediately before this file.
 *
 * Keeping a second copy of the ladder here is what let the page sockets and
 * this file drift apart, and the background-retry bug fixed in PR 2 existed
 * in both copies independently. One copy now.
 *
 * Anything that needs server-derived data (load_factor, XRP/USD oracle,
 * Postgres-backed counters) still polls the JSON API on a slower cadence.
 */
(function (window) {
  'use strict';
  if (window.LiveStream) return;

  // ── THE LADDER NOW LIVES IN static/js/wss_ladder.js ──────────────────
  //
  // Migrated 2026-12-13 (PR 2). Everything about WHICH url to be on and
  // WHEN to give up or come back -- the bundled url list, the primary
  // prepend, the 15s watchdog, PRIMARY_FAIL_LIMIT, the staged backoff, the
  // 30s background retry and the /api/walker-node-fallback telemetry -- is
  // the module's. This file is now only a LEDGER CLIENT: the subscribe
  // payload, the ledger parsing, the three-state source sentence and the
  // subscriber API.
  //
  // Why migrate at all: tokens.html and wallet.html were pointed at the
  // module in PR 1 while this file kept its own copy, and a duplicated
  // ladder is how the two drifted in the first place. The retry bug fixed
  // in the previous commit existed in BOTH copies, independently.
  //
  // The module MUST already be loaded: templates/_head_meta.html loads
  // wss_ladder.js immediately before this file. If it is somehow absent we
  // refuse to hand-roll a socket -- that is precisely the duplication this
  // migration removes -- and say so once, loudly, rather than failing silent.
  var Ladder = window.WssLadder;

  var PRIMARY_URL = (window.LIVE_STREAM_WSS_PRIMARY || '').trim();
  var PRIMARY_LABEL = window.LIVE_STREAM_WSS_PRIMARY_LABEL || '';
  var FALLBACK_LABEL = window.LIVE_STREAM_WSS_FALLBACK_LABEL || 'public XRPL cluster';

  var ladder = null;
  var connected = false;
  var closed = false;

  var ledgerListeners = [];
  var statusListeners = [];

  var lastLedger = null;
  var lastLedgerReceivedAt = null;

  // Three-state source sequence:
  //   'connecting'  → "Connecting to our own node…"
  //   'fallback'    → "Our node is still connecting — showing the public feed until it does"
  //   'hidden'      → primary is live, nothing to report
  // Never lead with the fallback. Start in 'connecting' the moment the
  // page loads (if PRIMARY_URL is configured); flip to 'fallback' only
  // if the watchdog trips AND we've actually landed on a non-primary URL.
  var sourceState = 'hidden';
  var sourceListeners = [];

  // The sentences live HERE and nowhere else. The liveness chip's dot reads
  // them back through getSourceMessage()/onSourceState(), so there is exactly
  // one copy of each string and no template can drift from it.
  var CONNECTING_MESSAGE = 'Connecting to our own node…';
  var FALLBACK_MESSAGE = 'Our node is still connecting — showing the public feed until it does';

  function sourceMessage(state) {
    if (state === 'connecting') return CONNECTING_MESSAGE;
    if (state === 'fallback') return FALLBACK_MESSAGE;
    return '';
  }

  // Both delegate to the ladder, which owns urlIdx. Before the module
  // existed these read a local url list; the answers are identical.
  function currentUrl() {
    return ladder ? ladder.currentUrl() : '';
  }

  function isOnPrimary() {
    return ladder ? ladder.isOnPrimary() : false;
  }

  // 2026-10-05: the floating amber banner is GONE. It was a
  // position:fixed div pinned bottom-left on EVERY page that loads this
  // script, painted over whatever happened to be underneath it (it landed
  // on top of an /amendments countdown card during screenshot capture).
  // The same sentence now rides on the liveness chip's dot in the top bar,
  // which subscribes through onSourceState(). This function creates no DOM
  // at all any more — it is pure state plus a notification.
  function setSourceState(state) {
    if (state === sourceState) return;
    sourceState = state;
    var msg = sourceMessage(state);
    for (var i = 0; i < sourceListeners.length; i++) {
      try { sourceListeners[i](state, msg); } catch (e) {}
    }
  }

  // Old internal name kept so every existing call site below works unchanged.
  function setBanner(state) { setSourceState(state); }

  // Preserve the old API name for any legacy caller — routes through the
  // new state machine so we never fire the fallback state spuriously.
  function hideFallbackBanner() { setBanner('hidden'); }

  // The /api/walker-node-fallback ping and the 30s background primary retry
  // both moved into static/js/wss_ladder.js (2026-12-13, PR 2). The module
  // posts the FULL wss:// url, fires at most once per session and never
  // while still on the primary -- the same three rules this file enforced,
  // now enforced once for every socket on the site.
  //
  // The retry bug fixed in the previous commit is fixed in the module too,
  // and pinned there by tests/test_wss_ladder.py. That is the whole point of
  // having one copy.

  // Called after a successful step to a fallback URL AND its first ledger --
  // this is when the "fallback" sentence is genuinely correct. Callers who
  // fire ON PRIMARY (a watchdog trip, an onerror) must NOT call this; the
  // ladder just closes and steps, and this fires when the fallback url's
  // ledger actually lands.
  function noteFallbackLive() {
    setBanner('fallback');
  }

  function fireLedger(data) {
    lastLedger = data;
    lastLedgerReceivedAt = Date.now();
    for (var i = 0; i < ledgerListeners.length; i++) {
      try { ledgerListeners[i](data); } catch (e) {}
    }
  }

  function fireStatus(s) {
    for (var i = 0; i < statusListeners.length; i++) {
      try { statusListeners[i](s); } catch (e) {}
    }
  }

  // Called on the FIRST ledger arrival for a given socket -- decides which
  // source sentence the reader sees.
  //
  // The ladder independently clears its own watchdog, forgives accumulated
  // primary failures and stops its background retry when a frame it counts
  // as proof of life arrives (noteData). Since this file hands the ladder an
  // isProofOfLife predicate that accepts exactly the ledger frames below,
  // the two fire on the same frames -- so this function is now purely about
  // the SENTENCE, and no longer touches any timer or counter.
  function onFirstLedgerForThisSocket() {
    if (isOnPrimary()) {
      // Primary is delivering -- nothing to report.
      setBanner('hidden');
    } else {
      // On a fallback url and it is live: now, and only now, the fallback
      // sentence is genuinely correct.
      noteFallbackLive();
    }
  }

  // ── the socket, on the shared ladder ───────────────────────────
  //
  // WssLadder owns the url list, the 15s watchdog, PRIMARY_FAIL_LIMIT, the
  // staged backoff, the 30s background primary retry and the fallback
  // telemetry. What remains here is the ledger protocol and the sentence.

  // Which frames count as proof of life. This watchdog has ALWAYS been a
  // ledger watchdog, not a traffic watchdog: on the `ledger` stream a
  // subscribe ack normally carries the current validated ledger, so the two
  // coincide -- but an ERROR ack is a frame and not a ledger, and must not
  // be allowed to keep a dead primary socket open. Hence the predicate.
  function isLedgerFrame(msg) {
    var data;
    try { data = JSON.parse(msg.data); } catch (e) { return false; }
    if (!data) return false;
    if (data.type === 'ledgerClosed') return true;
    return !!(data.type === 'response' && data.result &&
              data.result.ledger_index);
  }

  function startLadder() {
    if (typeof WebSocket === 'undefined') return;
    if (!Ladder) {
      // Refuse to hand-roll a socket: a second copy of the ladder is exactly
      // what this migration removes. Fail LOUDLY rather than silently
      // serving no ledgers, because every liveness surface depends on this.
      try {
        console.error('[live_stream] static/js/wss_ladder.js is not loaded, ' +
                      'so the ledger stream is disabled. _head_meta.html ' +
                      'must load the module before this file.');
      } catch (e) {}
      return;
    }

    ladder = Ladder.create({
      primaryUrl: PRIMARY_URL,
      // Passed explicitly rather than letting the module reach for
      // window.WebSocket: this file is a classic script where the
      // constructor is a bare global, and the node harness installs its
      // fake the same way.
      WebSocket: WebSocket,
      isProofOfLife: isLedgerFrame,

      onState: function (state, url) {
        if (state === 'connecting') {
          // First-connect UX: aiming at our own node should read as intent,
          // never as a jarring "fallback".
          if (PRIMARY_URL && url === PRIMARY_URL && sourceState === 'hidden'
              && !lastLedger) {
            setBanner('connecting');
          }
          return;
        }
        if (state === 'closed') {
          connected = false;
          fireStatus('closed');
        }
      },

      onOpen: function (sock) {
        connected = true;
        fireStatus('open');
        try {
          sock.send(JSON.stringify({
            id: 'live-stream',
            command: 'subscribe',
            streams: ['ledger']
          }));
        } catch (e) {}
      },

      onMessage: function (msg, sock) {
        var data;
        try { data = JSON.parse(msg.data); } catch (e) { return; }
        if (!data) return;
        // Subscribe response carries the current validated ledger -- fire
        // immediately so the first paint isn't blank for 3.5s. The
        // __gotFirstLedger flag is per SOCKET, so the hook runs once per
        // socket lifetime rather than on every ledgerClosed after it.
        if (data.type === 'response' && data.result &&
            data.result.ledger_index) {
          if (!sock.__gotFirstLedger) {
            sock.__gotFirstLedger = true;
            onFirstLedgerForThisSocket();
          }
          fireLedger({
            type: 'ledgerClosed',
            ledger_index: data.result.ledger_index,
            ledger_hash: data.result.ledger_hash,
            ledger_time: data.result.ledger_time,
            fee_base: data.result.fee_base,
            reserve_base: data.result.reserve_base,
            reserve_inc: data.result.reserve_inc,
            _seed: true
          });
          return;
        }
        if (data.type === 'ledgerClosed') {
          if (!sock.__gotFirstLedger) {
            sock.__gotFirstLedger = true;
            onFirstLedgerForThisSocket();
          }
          fireLedger(data);
        }
      }
    });

    ladder.connect();
  }

  window.addEventListener('beforeunload', function () {
    closed = true;
    if (ladder) { ladder.stop(); }
  });

  window.LiveStream = {
    /* Subscribe to ledgerClosed events. Returns an unsubscribe function.
     * If a ledger has already been seen, the callback fires once
     * synchronously with the most recent event so late subscribers
     * still get the current state. */
    onLedger: function (cb) {
      if (typeof cb !== 'function') return function () {};
      ledgerListeners.push(cb);
      if (lastLedger) { try { cb(lastLedger); } catch (e) {} }
      return function () {
        var i = ledgerListeners.indexOf(cb);
        if (i >= 0) ledgerListeners.splice(i, 1);
      };
    },
    /* Subscribe to socket status events ('open' | 'closed'). */
    onStatus: function (cb) {
      if (typeof cb !== 'function') return function () {};
      statusListeners.push(cb);
      try { cb(connected ? 'open' : 'closed'); } catch (e) {}
      return function () {
        var i = statusListeners.indexOf(cb);
        if (i >= 0) statusListeners.splice(i, 1);
      };
    },
    /* Subscribe to data-source state ('hidden' | 'connecting' | 'fallback').
     * The callback receives (state, message) and fires once synchronously
     * with the current state, so a late subscriber (the liveness chip's dot,
     * which is parsed after this script) still paints correctly. The message
     * is this file's own constant — callers must not hardcode their own copy. */
    onSourceState: function (cb) {
      if (typeof cb !== 'function') return function () {};
      sourceListeners.push(cb);
      try { cb(sourceState, sourceMessage(sourceState)); } catch (e) {}
      return function () {
        var i = sourceListeners.indexOf(cb);
        if (i >= 0) sourceListeners.splice(i, 1);
      };
    },
    getSourceState: function () { return sourceState; },
    getSourceMessage: function () { return sourceMessage(sourceState); },
    isConnected: function () { return connected; },
    getCurrentUrl: function () { return currentUrl(); },
    isOnPrimary: function () { return isOnPrimary(); },
    getLastLedger: function () { return lastLedger; },
    getLastLedgerReceivedAt: function () { return lastLedgerReceivedAt; }
  };

  startLadder();
})(window);
