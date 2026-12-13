/* Shared primary-first WebSocket retry ladder.
 *
 * WHY THIS EXISTS (2026-12-13). static/js/live_stream.js earned a retry
 * ladder through two bug fixes (#243 and its predecessor). The sockets on
 * templates/tokens.html and templates/wallet.html never got it: each opens
 * its own socket inline, tries wss.xrpldashboard.com, gives up after 2
 * consecutive closes, switches to xrplcluster.com for the REST OF THE TAB,
 * and never retries our node again.
 *
 * Measured read-only 2026-12-13: 53 rows in walker_node_fallback carrying a
 * BARE primary label (`wss.xrpldashboard.com` rather than a wss:// URL)
 * between 2026-11-23 and 2026-12-13, 5 of them that day. Those rows are the
 * page sockets -- the bare label is the tell, because live_stream.js:170
 * posts the full PRIMARY_URL. Every one of the 53 went to xrplcluster,
 * because the page sockets have exactly ONE fallback target where
 * live_stream.js has three. The per-period count was RISING (9 -> 10 -> 11)
 * while live_stream.js's fell.
 *
 * This module is a faithful port of live_stream.js's ladder so the two
 * cannot drift again. PR 1 points the page sockets here and deliberately
 * leaves live_stream.js untouched -- it is 633 lines of hardened behaviour
 * with 9+ node assertions against the real file, and refactoring the surface
 * that works in order to fix the surfaces that don't is the wrong order.
 * PR 2 migrates it, gated on those assertions.
 *
 * NOT a ledger-stream client: no subscribe payload, no banner strings, no
 * DOM. Callers own their protocol and their UI. This owns only the decision
 * of WHICH URL to be on and WHEN to give up or come back.
 */
(function (window) {
  'use strict';

  if (window.WssLadder) return;

  // ── Ported constants. Keep in lockstep with live_stream.js until PR 2
  // collapses the duplication; tests/test_wss_ladder.py asserts they match.

  // Public targets, in order. THREE of them, which is the whole point for
  // the page sockets: a reader whose fallback also fails currently has
  // nowhere to go.
  var PUBLIC_URLS = [
    'wss://xrplcluster.com',
    'wss://s2.ripple.com',
    'wss://s1.ripple.com'
  ];

  // Half-open detection: socket opens but no data arrives. 15s, bumped from
  // 10s on 2026-09-23 because cold Cloudflare-tunnel handshakes tripped ~24
  // false positives / 24h at 10s.
  var PRIMARY_WATCHDOG_MS = 15000;

  // While on a fallback, quietly try the primary again this often. This is
  // the capability the page sockets lack entirely today.
  var PRIMARY_RETRY_MS = 30000;

  // Consecutive primary failures tolerated before conceding to public.
  // 3 attempts is ~45s of watchdog plus 26s of backoff: ~70s of genuinely
  // trying our node, while a real outage still surfaces in ~2 minutes.
  var PRIMARY_FAIL_LIMIT = 3;
  var PRIMARY_BACKOFF_MS = [2000, 6000, 18000];

  var MAX_RECONNECT_DELAY = 30000;

  function create(opts) {
    opts = opts || {};
    var primaryUrl = (opts.primaryUrl || '').trim();
    var onOpen = opts.onOpen || function () {};
    var onMessage = opts.onMessage || function () {};
    var onState = opts.onState || function () {};
    var WebSocketImpl = opts.WebSocket || window.WebSocket;
    var fetchImpl = opts.fetch || (window.fetch && window.fetch.bind(window));
    var navigatorImpl = opts.navigator || window.navigator;

    // Optional predicate deciding which inbound frames count as PROOF OF
    // LIFE for the watchdog and the failure-forgiveness. Default: every
    // frame, which is what the page sockets need -- a quiet market can leave
    // token_top100_transactions minutes apart, so keying on interesting
    // frames alone would close a healthy socket over and over.
    //
    // live_stream.js passes one (2026-12-13, PR 2) because its watchdog has
    // always been a LEDGER watchdog, not a traffic watchdog. On the `ledger`
    // stream a subscribe ack normally CARRIES a ledger, so the two coincide
    // -- but an ERROR ack does not, and under the default rule that error
    // frame would disarm the watchdog and leave a dead primary socket open
    // indefinitely. The predicate keeps the stricter old behaviour exactly.
    var isProofOfLife = (typeof opts.isProofOfLife === 'function')
      ? opts.isProofOfLife
      : null;

    var urls = PUBLIC_URLS.slice();
    if (primaryUrl && urls.indexOf(primaryUrl) === -1) {
      urls.unshift(primaryUrl);
    }

    var urlIdx = 0;
    var ws = null;
    var closed = false;
    var reconnectDelay = 1500;
    var watchdogTimer = null;
    var retryTimer = null;
    var fallbackPinged = false;
    var primaryFailures = 0;
    var sawDataThisSocket = false;
    var lastDataAt = null;

    function currentUrl() { return urls[urlIdx % urls.length]; }
    function isOnPrimary() { return !!primaryUrl && currentUrl() === primaryUrl; }

    // Compared against null, NOT truthiness: a timer id of 0 is legal (the
    // HTML spec only requires a unique positive-or-zero handle, and a fake
    // clock in a test harness naturally hands out 0 first). With `if (timer)`
    // a zero id silently fails to clear, so the watchdog survives the frame
    // that should have disarmed it and tears down a healthy socket 15s later.
    // Browsers happen to start at 1, which is why this never bit in prod.
    function clearWatchdog() {
      if (watchdogTimer !== null) {
        clearTimeout(watchdogTimer);
        watchdogTimer = null;
      }
    }
    function clearRetry() {
      if (retryTimer !== null) {
        clearInterval(retryTimer);
        retryTimer = null;
      }
    }

    // Telemetry. Posts the FULL wss:// URL, never a bare label -- the bare
    // label is exactly what made the page sockets indistinguishable from a
    // stale-cache story for weeks. Fires once per session and only after
    // actually landing on a non-primary URL; primary->primary rows were the
    // bulk of the false positives in the 2026-09 data.
    function pingFallbackTelemetry(reason) {
      if (fallbackPinged) return;
      if (!primaryUrl) return;
      var fallbackUrl = currentUrl();
      if (fallbackUrl === primaryUrl) return;
      fallbackPinged = true;
      try {
        var params = new URLSearchParams({
          source: 'browser_wss',
          primary: primaryUrl,
          fallback: fallbackUrl,
          reason: reason || ''
        });
        var url = '/api/walker-node-fallback?' + params.toString();
        if (navigatorImpl && typeof navigatorImpl.sendBeacon === 'function') {
          navigatorImpl.sendBeacon(url);
        } else if (fetchImpl) {
          fetchImpl(url, { method: 'POST', keepalive: true })
            .catch(function () {});
        }
      } catch (e) {}
    }

    // Fired when a fallback URL has actually produced data. Starts the
    // background primary retry, which is what gets a reader back onto our
    // node without reloading the page.
    function noteFallbackLive(reason) {
      onState('fallback', currentUrl());
      pingFallbackTelemetry(reason);
      if (primaryUrl && !retryTimer) {
        retryTimer = setInterval(function () {
          if (closed || isOnPrimary()) { clearRetry(); return; }
          // A deliberate retry is a FRESH attempt at our node, not a
          // continuation of the run that made us concede.
          //
          // DIVERGENCE FROM live_stream.js (2026-12-13, PR 1). Its interval
          // (live_stream.js:197-202) omits this reset, and that makes the
          // whole background retry a no-op: on conceding, primaryFailures is
          // left AT PRIMARY_FAIL_LIMIT, so the close below reaches
          // stepOrRetryPrimary() with isOnPrimary() true, increments to
          // limit+1, fails the `< limit` test, and advances urlIdx straight
          // back off the primary. The reader never gets a socket to our node
          // -- the retry only churns the fallback every 30s. Caught by
          // tests/js/wss_ladder.test.js ("once live on a fallback, the 30s
          // retry returns the reader to our node"), which fails without this
          // line. live_stream.js carries the same defect and is deliberately
          // untouched here; it is PR 2's to fix.
          primaryFailures = 0;
          urlIdx = urls.indexOf(primaryUrl);
          if (ws) { try { ws.close(); } catch (e) {} }
        }, PRIMARY_RETRY_MS);
      }
    }

    // Called by the caller (or internally) on the first real payload for the
    // current socket. A successful primary payload FORGIVES earlier failures,
    // so an occasional blip never accumulates toward a step.
    function noteData() {
      lastDataAt = Date.now();
      if (sawDataThisSocket) return;
      sawDataThisSocket = true;
      clearWatchdog();
      if (isOnPrimary()) {
        primaryFailures = 0;
        reconnectDelay = 1500;
        clearRetry();
        onState('primary', currentUrl());
      } else {
        noteFallbackLive('first-data-on-fallback');
      }
    }

    // Owns the "retry our node or step to public" decision for EVERY close,
    // whether from a transport drop, an onerror, or a watchdog trip.
    function stepOrRetryPrimary() {
      if (isOnPrimary()) {
        primaryFailures++;
        if (primaryFailures < PRIMARY_FAIL_LIMIT) {
          // Stay on the primary. urlIdx is deliberately NOT advanced.
          var wait = PRIMARY_BACKOFF_MS[
            Math.min(primaryFailures - 1, PRIMARY_BACKOFF_MS.length - 1)];
          setTimeout(connect, wait);
          return;
        }
      }
      urlIdx++;
      scheduleReconnect();
    }

    function scheduleReconnect() {
      setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 1.5, MAX_RECONNECT_DELAY);
    }

    function connect() {
      if (closed) return;
      sawDataThisSocket = false;
      var url = currentUrl();
      try {
        ws = new WebSocketImpl(url);
      } catch (e) {
        stepOrRetryPrimary();
        return;
      }
      onState('connecting', url);

      ws.onopen = function () {
        try { onOpen(ws, url); } catch (e) {}
        // Primary-only watchdog. On a trip it performs a SILENT CLOSE ONLY
        // and must NOT advance urlIdx: onclose owns the step-or-retry
        // decision. live_stream.js used to do both, so a watchdog trip
        // advanced TWO urls and skipped a candidate outright.
        if (isOnPrimary()) {
          clearWatchdog();
          watchdogTimer = setTimeout(function () {
            watchdogTimer = null;
            if (lastDataAt && Date.now() - lastDataAt < PRIMARY_WATCHDOG_MS) {
              return;
            }
            try { ws.close(); } catch (e) {}
          }, PRIMARY_WATCHDOG_MS);
        }
      };

      ws.onmessage = function (msg) {
        // ANY inbound frame counts as proof of life, so the watchdog is a
        // true half-open detector rather than a "no interesting data"
        // detector. This matters for the page sockets and is why the
        // watchdog is safe to share: live_stream.js can rely on ledgerClosed
        // every ~3.5s, but token_top100_transactions only fires on a matching
        // trade and can be MINUTES apart on a quiet market. Keyed on
        // interesting frames only, a 15s watchdog would close a perfectly
        // healthy tokens socket over and over.
        //
        // Callers may still call noteData() explicitly; it is idempotent per
        // socket, so a caller cannot forget it and cannot double-count.
        //
        // A caller-supplied isProofOfLife() narrows WHICH frames count. It is
        // deliberately evaluated before onMessage and fail-SAFE: if the
        // predicate itself throws, the frame counts, because wrongly keeping a
        // live socket is far cheaper than wrongly tearing down a healthy one.
        var counts = true;
        if (isProofOfLife) {
          try { counts = !!isProofOfLife(msg, url); } catch (e) { counts = true; }
        }
        if (counts) noteData();
        try { onMessage(msg, ws, url); } catch (e) {}
      };

      ws.onerror = function () {};

      ws.onclose = function () {
        if (closed) return;
        clearWatchdog();
        onState('closed', url);
        stepOrRetryPrimary();
      };
    }

    function stop() {
      closed = true;
      clearWatchdog();
      clearRetry();
      if (ws) { try { ws.close(); } catch (e) {} }
    }

    return {
      connect: connect,
      stop: stop,
      noteData: noteData,
      currentUrl: currentUrl,
      isOnPrimary: isOnPrimary,
      urls: function () { return urls.slice(); },
      _state: function () {
        return { urlIdx: urlIdx, primaryFailures: primaryFailures,
                 fallbackPinged: fallbackPinged, retrying: !!retryTimer };
      }
    };
  }

  window.WssLadder = {
    create: create,
    PUBLIC_URLS: PUBLIC_URLS,
    PRIMARY_WATCHDOG_MS: PRIMARY_WATCHDOG_MS,
    PRIMARY_RETRY_MS: PRIMARY_RETRY_MS,
    PRIMARY_FAIL_LIMIT: PRIMARY_FAIL_LIMIT,
    PRIMARY_BACKOFF_MS: PRIMARY_BACKOFF_MS
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = window.WssLadder;
  }
})(typeof window !== 'undefined' ? window : globalThis);
