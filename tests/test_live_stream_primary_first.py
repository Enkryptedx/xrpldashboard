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
    src = re.sub(r"/\*.*?\*/", "", _js(), flags=re.S)
    return re.sub(r"^[ \t]*//.*$", "", src, flags=re.M)


def test_fail_limit_and_backoff_are_the_agreed_values():
    js = _js()
    assert f"PRIMARY_FAIL_LIMIT = {FAIL_LIMIT};" in js
    assert "PRIMARY_BACKOFF_MS = [" + ", ".join(str(m) for m in BACKOFF_MS) + "]" in js


def test_primary_retry_interval_is_unchanged():
    """Charlie: PRIMARY_RETRY_MS stays as-is so recovery stays automatic."""
    assert "PRIMARY_RETRY_MS = 30000;" in _js()


def test_background_retry_resets_the_failure_count():
    """The retry must make a FRESH attempt, not continue the conceding run.

    Without this reset the entire background retry is a no-op. On conceding,
    primaryFailures is left AT PRIMARY_FAIL_LIMIT; the interval sets urlIdx
    back to the primary and closes the socket, and that close reaches
    stepOrRetryPrimary() with isOnPrimary() true, increments to limit+1,
    fails the `< limit` test and advances urlIdx straight back off the
    primary. No socket to our node is ever opened -- a reader who fell back
    stayed on public data until they reloaded the page.

    Pinned in Python as well as under node because this is the second time
    this exact defect has shipped: the same omission was ported verbatim into
    static/js/wss_ladder.js and caught there by PR 1's suite.
    """
    code = _code_only()
    start = code.index("primaryRetryTimer = setInterval(")
    end = code.index("PRIMARY_RETRY_MS);", start)
    body = code[start:end]
    assert "primaryFailures = 0" in body, (
        "the background primary retry can never reach the primary without it"
    )
    assert "WS_URLS.indexOf(PRIMARY_URL)" in body


def test_watchdog_no_longer_steps_on_its_own():
    """The watchdog closes; onclose owns the step-or-retry decision.

    Asserted on the watchdog callback specifically, not the whole file: a
    bare `urlIdx++ not in js` check would also forbid the one legitimate
    step site inside stepOrRetryPrimary().
    """
    code = _code_only()
    start = code.index("primaryWatchdogTimer = setTimeout(")
    end = code.index("PRIMARY_LEDGER_WATCHDOG_MS);", start)
    body = code[start:end]
    assert "urlIdx++" not in body, "watchdog must not advance the url itself"
    assert "ws.close()" in body


def test_onclose_delegates_rather_than_stepping_inline():
    code = _code_only()
    start = code.index("ws.onclose = function ()")
    end = code.index("};", code.index("stepOrRetryPrimary();", start))
    body = code[start:end]
    assert "urlIdx++" not in body, "onclose must delegate to stepOrRetryPrimary"


def test_exactly_one_step_site_remains():
    """Two step sites is what caused the double-advance."""
    assert _code_only().count("urlIdx++") == 1


def test_the_comments_still_record_why_that_matters():
    """The explanation must survive; only the second step site is forbidden."""
    js = _js()
    assert "advanced TWO" in js, "keep the double-step history on record"
    assert "browser_wss" in js, "keep the measured rate on record"


def test_comment_stripper_does_not_eat_wss_urls():
    """Guard the guard: `wss://` must survive comment stripping."""
    code = _code_only()
    assert "wss://xrplcluster.com" in code
    assert "wss://s1.ripple.com" in code


def test_counter_resets_on_a_successful_primary_ledger():
    js = _js()
    start = js.index("function onFirstLedgerForThisSocket()")
    end = js.index("function connect()", start)
    body = js[start:end]
    assert "primaryFailures = 0;" in body


def test_module_still_parses_under_node():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    proc = subprocess.run(
        [shutil.which("node"), "--check", str(JS_MODULE)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
