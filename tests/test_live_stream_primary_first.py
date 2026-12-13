"""live_stream.js reconnect: try our own node first, concede only after 3.

WHY. `ws.onclose` did `urlIdx++` on ANY close, so a single blip on a
long-open tab stepped straight to public data. Measured the day this
changed: 750 `walker_node_fallback` rows labelled `browser_wss` in 7 days
(~107/day), and EVERY one was a cascade away from our own relay --
654 to xrplcluster, 48 to s2.ripple.com, 26 to s1.ripple.com. A tunnel
re-handshake or a laptop wake is not our node being down.

A second bug fixed in the same change: the 15s watchdog did `urlIdx++`
AND closed the socket, and `onclose` then incremented again -- so a
watchdog trip advanced TWO urls and skipped a candidate outright
(primary straight to s2, never trying xrplcluster at index 1).

The behavioural assertions run under node against the REAL
static/js/live_stream.js with a fake clock and a fake WebSocket, following
the harness convention already used by tests/test_pools_feed_backoff.py.
This module drives them so they run in the same pytest chain, and adds the
Python-side checks on the constants.

Hermetic: no database, no network.
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_MODULE = ROOT / "static" / "js" / "live_stream.js"
JS_TEST = ROOT / "tests" / "js" / "live_stream_primary_first.test.js"
#: The ladder itself since 2026-12-13 (PR 2). live_stream.js delegates to it.
JS_LADDER = ROOT / "static" / "js" / "wss_ladder.js"
HEAD_META = ROOT / "templates" / "_head_meta.html"

#: Agreed with Charlie 2026-12-05. Sized against the 15s watchdog already in
#: the module: 3 attempts is ~45s of watchdog plus 26s of backoff, so roughly
#: 70s of genuinely trying our node before any public step, while a real
#: outage still surfaces inside a couple of minutes.
FAIL_LIMIT = 3
BACKOFF_MS = [2000, 6000, 18000]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_primary_first_ladder_under_node():
    """Runs tests/js/live_stream_primary_first.test.js.

    Covers: connects to the primary first; one and two closes retry the
    primary in place at 2s then 6s without stepping; the third consecutive
    failure concedes to the first public url; a successful primary ledger
    forgives earlier failures; repeated recovered blips never accumulate
    into a step; and a watchdog trip advances ONE url rather than two.

    Since 2026-12-13 (PR 2) it also covers the background primary retry
    actually REACHING the primary -- see
    test_background_retry_resets_the_failure_count for why that was broken,
    and why no earlier test could have caught it.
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
    assert count >= 12, f"expected the full ladder, got {count}"


# ── the constants, asserted in Python so a quiet edit is visible ────────

def _js() -> str:
    return JS_MODULE.read_text(encoding="utf-8")


def _code_only() -> str:
    """Module source with comments stripped.

    Load-bearing, not tidiness: the comments added with this change QUOTE
    `urlIdx++` while explaining that the watchdog no longer does it, so a
    raw scan counts the explanation and reports step sites that are not
    there. Only FULL-LINE `//` comments are removed -- a bare `//.*` strip
    would eat the `//` in `wss://wss.xrpldashboard.com`.
    """
    return _strip(_js())


def _strip(src: str) -> str:
    """Strip comments from any of the front-end modules.

    Generalised 2026-12-13 (PR 2) so the same stripper can be pointed at
    static/js/wss_ladder.js, which now owns the urls and the constants.
    """
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"^[ \t]*//.*$", "", src, flags=re.M)


# RETIRED/RELOCATED 2026-12-13 (PR 2). Everything below used to read these
# invariants out of live_stream.js. The migration moved the ladder itself into
# static/js/wss_ladder.js, so asserting them here would now pin an empty
# string. They are NOT dropped -- each one is re-asserted against the module,
# plus a matching "live_stream.js no longer owns a second copy" check, so the
# invariant is covered once and the duplication cannot come back.
#
# tests/test_wss_ladder.py pins the same constants independently; the overlap
# is deliberate, because losing BOTH files' coverage in one edit should take
# two mistakes rather than one.


def _ladder() -> str:
    return JS_LADDER.read_text(encoding="utf-8")


def test_fail_limit_and_backoff_are_the_agreed_values():
    """Now read from the module that owns them."""
    js = _ladder()
    assert f"PRIMARY_FAIL_LIMIT = {FAIL_LIMIT};" in js
    assert "PRIMARY_BACKOFF_MS = [" + ", ".join(str(m) for m in BACKOFF_MS) + "]" in js


def test_primary_retry_interval_is_unchanged():
    """Charlie: PRIMARY_RETRY_MS stays as-is so recovery stays automatic."""
    assert "PRIMARY_RETRY_MS = 30000;" in _ladder()


def test_background_retry_resets_the_failure_count():
    """The retry must make a FRESH attempt, not continue the conceding run.

    Without this reset the entire background retry is a no-op. On conceding,
    primaryFailures is left AT PRIMARY_FAIL_LIMIT; the interval sets urlIdx
    back to the primary and closes the socket, and that close reaches the
    step-or-retry decision with isOnPrimary() true, increments to limit+1,
    fails the `< limit` test and advances urlIdx straight back off the
    primary. No socket to our node is ever opened -- a reader who fell back
    stayed on public data until they reloaded the page.

    This shipped TWICE: once here and once, ported verbatim, into
    static/js/wss_ladder.js. PR 2 fixed it in live_stream.js (proved by the
    node assertion "the 30s background retry reaches the primary, not just
    urlIdx") and then migrated this file onto the module, so the module's
    copy is now the only one left to protect.
    """
    src = _ladder()
    start = src.index("retryTimer = setInterval(")
    end = src.index("}, PRIMARY_RETRY_MS)", start)
    body = src[start:end]
    assert "primaryFailures = 0" in body, (
        "the background primary retry can never reach the primary without it"
    )
    assert "urls.indexOf(primaryUrl)" in body


def test_watchdog_no_longer_steps_on_its_own():
    """The watchdog closes; onclose owns the step-or-retry decision.

    Asserted on the watchdog callback specifically, not the whole file: a
    bare `urlIdx not in ...` check would also forbid the one legitimate step
    site in the module.
    """
    src = _ladder()
    start = src.index("watchdogTimer = setTimeout(")
    end = src.index("}, PRIMARY_WATCHDOG_MS)", start)
    body = src[start:end]
    assert "urlIdx" not in body, "watchdog must not advance the url itself"
    assert "ws.close()" in body


def test_exactly_one_step_site_remains():
    """Two step sites is what caused the double-advance."""
    assert _ladder().count("urlIdx++") == 1


def test_the_comments_still_record_why_that_matters():
    """The explanation must survive the move, in whichever file now owns it."""
    both = _js() + _ladder()
    assert "advanced TWO" in both, "keep the double-step history on record"
    assert "browser_wss" in both, "keep the measured rate on record"


def test_comment_stripper_does_not_eat_wss_urls():
    """Guard the guard: `wss://` must survive comment stripping.

    The urls live in the module now, so the stripper is exercised against it.
    """
    code = _strip(_ladder())
    assert "wss://xrplcluster.com" in code
    assert "wss://s1.ripple.com" in code


def test_counter_resets_on_a_successful_primary_ledger():
    """A live primary forgives accumulated failures, so an hour-old blip
    never contributes to a later step to public."""
    src = _ladder()
    start = src.index("function noteData()")
    end = src.index("function stepOrRetryPrimary()", start)
    body = src[start:end]
    assert "primaryFailures = 0;" in body


# ── the migration itself: live_stream.js must own NO second ladder ──────

def test_live_stream_delegates_to_the_module():
    code = _code_only()
    assert "WssLadder" in code, "live_stream.js must use the shared module"
    assert "Ladder.create(" in code, "...via create()"
    assert "ladder.connect()" in code


def test_live_stream_no_longer_hand_rolls_a_socket():
    """The whole point of PR 2. A second copy of the ladder is how this file
    and the page sockets drifted apart in the first place."""
    code = _code_only()
    assert "new WebSocket(" not in code, "the module constructs the socket"
    for name in ("WS_URLS", "stepOrRetryPrimary", "scheduleReconnect",
                 "primaryWatchdogTimer", "primaryRetryTimer",
                 "PRIMARY_BACKOFF_MS"):
        assert name not in code, f"{name} is the module's job now"


def test_live_stream_keeps_a_LEDGER_watchdog_not_a_traffic_one():
    """The module's default counts ANY frame as proof of life, which is right
    for the page sockets but WRONG here: on the `ledger` stream an ERROR ack
    is a frame and not a ledger, and must not keep a dead primary socket
    alive. The predicate preserves the stricter old behaviour exactly.
    """
    code = _code_only()
    assert "isProofOfLife" in code, "migration must not loosen the watchdog"
    start = code.index("function isLedgerFrame(")
    end = code.index("function startLadder(", start)
    body = code[start:end]
    assert "ledgerClosed" in body
    assert "result.ledger_index" in body, "a subscribe ack carries a ledger"


def test_live_stream_refuses_to_run_without_the_module():
    """Fail loudly, not silently: every liveness surface depends on this."""
    code = _code_only()
    start = code.index("function startLadder(")
    end = code.index("ladder = Ladder.create(", start)
    body = code[start:end]
    assert "console.error" in body, "a missing module must be audible"


def test_head_meta_loads_the_module_before_live_stream():
    """Wrong order disables the ledger stream site-wide, because the file
    above refuses to hand-roll a socket."""
    html = HEAD_META.read_text(encoding="utf-8")
    assert "js/wss_ladder.js" in html, "the module is not loaded"
    assert html.index("js/wss_ladder.js") < html.index("js/live_stream.js"), (
        "_head_meta.html must load wss_ladder.js BEFORE live_stream.js"
    )


def test_the_public_api_survived_the_migration():
    """Consumers: _liveness_chip.html, index.html, learn.html, health.html."""
    code = _code_only()
    for name in ("onLedger:", "onStatus:", "onSourceState:", "getSourceState:",
                 "getSourceMessage:", "isConnected:", "getCurrentUrl:",
                 "isOnPrimary:", "getLastLedger:", "getLastLedgerReceivedAt:"):
        assert name in code, f"LiveStream.{name} was dropped"


def test_the_source_sentences_are_unchanged():
    """PR 2 is a refactor plus a bug fix; it introduces no new wording."""
    js = _js()
    assert "Connecting to our own node" in js
    assert "showing the public feed until it does" in js


def test_module_still_parses_under_node():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    proc = subprocess.run(
        [shutil.which("node"), "--check", str(JS_MODULE)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
