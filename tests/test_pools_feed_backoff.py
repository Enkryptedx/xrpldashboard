"""The /pools live-feed recovery: backoff ladder, microcopy, and the limit.

WHY. Between 2026-11-29 and 12-01 /api/pools/recent_events took 30,777
rate-limit 429s in three days. The page handled every one of them like this:

    .then(function (r) { return r.ok ? r.json() : null; })
    .catch(function () { /* silent retry next tick */ })

A 429 is not r.ok, so it yielded null, the handler no-opped, and
setInterval kept firing every 3s forever. The comets stopped while the
status pill still read LIVE -- a silent failure that also kept hammering an
endpoint already refusing it.

The decision logic lives in static/js/pools_feed_backoff.js precisely so it
can be tested. The JS assertions run under node with a FAKE CLOCK and FAKE
FETCH -- no network, and no sleeping through the 60s ceiling. This module
drives them so they run in the same pytest chain as everything else, and
adds the Python-side checks (the limit value, and that the template is
actually wired to the module).

Hermetic: no database, no network.
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_MODULE = ROOT / "static" / "js" / "pools_feed_backoff.js"
JS_TEST = ROOT / "tests" / "js" / "pools_feed_backoff.test.js"
POOLS_HTML = ROOT / "templates" / "pools.html"
APP_PY = ROOT / "app.py"

#: Exact visitor-facing microcopy. Duplicated here on purpose: if someone
#: edits the module string, this test is what notices.
#:
#: NOT "Live feed paused" (Charlie, 2026-12-02). Comets have TWO sources --
#: the WebSocket relay (pools.html:1118, worker-independent) and the
#: recent_events poll (:1021). The relay keeps firing while the poll is
#: throttled, so the green pill's "connected - listening for AMM events" is
#: TRUE at the same moment, and the old wording contradicted a pill that was
#: being honest.
PAUSED_LABEL = "Event catch-up paused \u2014 retrying"


# ── the JS ladder, under node with a fake clock and fake fetch ──────────

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_backoff_ladder_retry_after_and_reset_under_node():
    """Runs tests/js/pools_feed_backoff.test.js.

    Covers the backoff sequence, the 60s ceiling, Retry-After (honoured when
    longer, ignored when shorter, floored at 3s), the reset-on-success, the
    paused-state transitions, and a full fake-clock loop asserting it never
    polls faster than 3s.
    """
    proc = subprocess.run(
        [shutil.which("node"), str(JS_TEST)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, (
        "node assertions failed:\n" + proc.stdout[-4000:] + proc.stderr[-4000:]
    )
    # Guard against a silently empty run: the file must actually assert.
    assert "passed" in proc.stdout, proc.stdout[-2000:]
    count = int(re.search(r"(\d+) passed", proc.stdout).group(1))
    assert count >= 14, f"expected the full suite, only {count} ran"


# ── the module's own contract, read from source ─────────────────────────

def test_module_pins_the_exact_microcopy():
    src = JS_MODULE.read_text(encoding="utf-8")
    assert "PAUSED_LABEL" in src
    # \u2014 is an em dash; a hyphen here would be a different string.
    assert "Event catch-up paused \\u2014 retrying" in src or PAUSED_LABEL in src


def test_the_note_does_not_overstate_what_is_paused():
    """The relay is a SECOND comet source and stays live while the poll is
    throttled, so the note must not claim the whole live feed stopped."""
    src = JS_MODULE.read_text(encoding="utf-8")
    m = re.search(r"PAUSED_LABEL:\s*'([^']+)'", src)
    assert m, "PAUSED_LABEL not found"
    label = m.group(1)
    assert "live feed" not in label.lower(), (
        "overstates: the WebSocket relay is still firing comets")
    assert "catch-up" in label.lower(), "name what actually stopped"


def test_module_ladder_is_3_6_12_24_60():
    src = JS_MODULE.read_text(encoding="utf-8")
    m = re.search(r"LADDER_MS\s*=\s*\[([^\]]+)\]", src)
    assert m, "LADDER_MS not found"
    ladder = [int(x.strip()) for x in m.group(1).split(",")]
    assert ladder == [3000, 6000, 12000, 24000, 60000]
    # The last step is a CHOSEN ceiling, not a doubling of 24s.
    assert ladder[-1] != ladder[-2] * 2


def test_module_floor_is_three_seconds():
    src = JS_MODULE.read_text(encoding="utf-8")
    assert re.search(r"BASE_MS\s*=\s*3000", src)
    assert "Math.max(base" in src, "the 3s floor must be unconditional"


# ── the template is actually wired to it ────────────────────────────────

def test_template_loads_the_module_and_renders_the_note():
    html = POOLS_HTML.read_text(encoding="utf-8")
    assert "js/pools_feed_backoff.js" in html, "module not loaded"
    assert "PoolsFeedBackoff.create" in html, "module not used"
    assert 'id="feed-paused"' in html, "paused note element missing"
    assert "Event catch-up paused" in html, "microcopy missing from the template"
    assert 'aria-live="polite"' in html, "note should announce once, quietly"


def test_paused_note_sits_beside_the_relay_pill_not_in_the_map_corner():
    """Charlie, 2026-12-02: the note belonged next to the status pill at both
    widths, so the relay's state and the catch-up poll's state are read in one
    glance. It used to be absolutely positioned in the constellation's
    bottom-right corner, a page away from the pill it contradicted."""
    html = POOLS_HTML.read_text(encoding="utf-8")
    bar = html[html.index('<div class="live-stream-bar"'):]
    bar = bar[:bar.index("</div>")]
    assert 'id="feed-paused"' in bar, "note must live inside .live-stream-bar"
    assert "lsb-pill" in bar, "...alongside the relay pill"
    # And it must no longer be pinned to the map.
    assert ".constellation .feed-paused" not in html, "old corner CSS remains"


def test_template_no_longer_uses_setinterval_for_polling():
    """The regression this PR fixes. Comment mentions are allowed; an ACTIVE
    setInterval(poll ...) is not -- counting occurrences would pass on a
    comment, so non-comment lines are what gets checked."""
    active = [
        ln for ln in POOLS_HTML.read_text(encoding="utf-8").splitlines()
        if "setInterval(poll" in ln and not ln.strip().startswith(("//", "/*", "*"))
    ]
    assert active == [], f"setInterval(poll) still live: {active}"


def test_template_reschedules_on_the_hidden_and_non_live_paths():
    """With setInterval the next tick came for free. In a timeout chain, a
    path that returns without rescheduling stops the feed permanently."""
    html = POOLS_HTML.read_text(encoding="utf-8")
    assert "document.hidden) { scheduleNext(" in html, \
        "hidden-tab path must reschedule"
    assert "mode !== 'live') { scheduleNext(" in html, \
        "non-live path must reschedule"
    assert "scheduleNext(feed.delay())" in html, \
        "the settle path must use the ladder"


def test_scheduling_is_clamped_to_the_floor_in_the_template_too():
    html = POOLS_HTML.read_text(encoding="utf-8")
    assert "Math.max(POLL_MS" in html, \
        "scheduleNext must clamp, so Retry-After: 0 cannot poll faster"


# ── the rate limit ──────────────────────────────────────────────────────

def test_recent_events_limit_is_120_per_minute():
    """Raised from 60. /pools polls every 3s = 20 req/min per open tab, so 60
    could be tripped collectively by three tabs or two people behind one
    NAT -- and a 429 then killed the feed silently."""
    src = APP_PY.read_text(encoding="utf-8")
    i = src.index('@app.route("/api/pools/recent_events")')
    j = src.index("def api_pools_recent_events", i)
    block = src[i:j]
    limits = re.findall(r'@limiter\.limit\("(\d+) per minute"\)', block)
    assert limits == ["120"], f"expected one 120/min limit, found {limits}"


def test_recent_events_keeps_the_per_ip_key_and_documents_per_worker():
    src = APP_PY.read_text(encoding="utf-8")
    i = src.index('@app.route("/api/pools/recent_events")')
    j = src.index("def api_pools_recent_events", i)
    block = src[i:j]
    assert "per client IP" in block or "_client_ip_key" in block
    assert "PER GUNICORN WORKER" in block.upper().replace("-", " ") or \
           "per worker" in block.lower(), \
        "the memory:// per-worker caveat must be written down"
    assert "memory://" in block
