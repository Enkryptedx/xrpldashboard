"""The shared WSS retry ladder: one owner for "which URL, and when to give up".

WHY. static/js/live_stream.js earned a primary-first retry ladder through two
bug fixes. The sockets on templates/tokens.html and templates/wallet.html
never got it: each opened its own socket inline, tried our node, conceded
after 2 consecutive closes, switched to the SINGLE configured fallback for the
rest of the tab, and never retried our node again.

Measured read-only 2026-12-13: 53 rows in walker_node_fallback carrying a BARE
primary label (`wss.xrpldashboard.com` rather than a wss:// URL) between
2026-11-23 and 2026-12-13, 5 of them that day. The bare label is the tell --
live_stream.js posts the full URL -- so those rows are the page sockets. Every
one went to xrplcluster, because the page sockets had exactly ONE fallback
target where live_stream.js has three, and the per-period count was RISING
(9 -> 10 -> 11) while live_stream.js's fell.

This module holds two kinds of check:

1. The CLASS-LEVEL rule -- no raw `new WebSocket` anywhere in the templates or
   the shipped JS except inside the ladder module, with static/js/live_stream.js
   as the single allowed exception until PR 2 migrates it. That is what stops a
   third page socket being hand-rolled next month and quietly re-earning the
   same 53 rows.
2. The module's own contract read from source: the constants, and the one
   deliberate DIVERGENCE from live_stream.js (see
   test_background_retry_resets_the_failure_count).

The behavioural assertions -- ladder order, recovery, watchdog, telemetry --
run under node against the real module and are driven by
test_ladder_behaviour_under_node below.

Hermetic: no database, no network, no browser.
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_MODULE = ROOT / "static" / "js" / "wss_ladder.js"
JS_TEST = ROOT / "tests" / "js" / "wss_ladder.test.js"
TEMPLATES = ROOT / "templates"
STATIC_JS = ROOT / "static" / "js"

#: Files still allowed to construct a socket by hand. This is a RATCHET, not
#: a permission list: it may only ever shrink, and
#: test_the_raw_socket_baseline_is_exactly_the_known_three pins it so a fourth
#: hand-rolled socket fails on arrival.
#:
#: PR 1's spec called live_stream.js "the single allowed exception". Verified
#: 2026-12-13, the tree disagreed: THREE files constructed sockets by hand, so
#: an assert-zero-except-live_stream rule was red on arrival.
#:
#: SHRUNK TO TWO on 2026-12-13 by PR 2, which migrated static/js/live_stream.js
#: onto the module and fixed its background-retry bug on the way. Its entry was
#: REMOVED rather than left behind -- that removal is forced by
#: test_every_baselined_file_still_has_a_raw_socket, which failed the moment
#: the migration landed and is exactly why a stale licence cannot survive here.
#: (live_stream.js is 423 lines, not the 633 an earlier note in this file
#: claimed; the figure was never measured.)
#:
#: Remaining, and why:
#:
#:   templates/pools.html, templates/whales.html -- page sockets of exactly
#:     the class PR 1 fixes: same wsFailCount / wsUsingFallback /
#:     CONSECUTIVE_FAIL_TO_FALLBACK machinery, same single fallback target,
#:     same no-way-back. They are NOT in PR 1's scope (which the handoff
#:     scoped to tokens + wallet) and they are not silent offenders either --
#:     neither posts /api/walker-node-fallback at all, which is why the 53
#:     bare-label rows are attributable to tokens + wallet alone. whales.html
#:     additionally pins itself to the public raw stream below
#:     RELAY_WHALE_TIER_DROPS, so its migration is not mechanical.
ALLOWED_RAW_SOCKET_FILES = set()

#: The module itself, which legitimately constructs the socket -- through the
#: injected `WebSocketImpl`, so it does not even match the raw pattern.
LADDER_MODULE_REL = "static/js/wss_ladder.js"

#: Anchored on the constructor call. Written as a character class so this
#: docstring and the prose above cannot match it themselves.
RAW_SOCKET_RE = re.compile(r"new[ \t]+WebSocket[ \t]*\(")


def _strip_comments(text: str) -> str:
    """Remove JS block/line comments and Jinja comments.

    The ban is discussed in prose inside the very files being scanned -- both
    templates carry a WAS/NOW comment describing the socket they replaced --
    so a naive scan would trip on the explanation of the rule. Equally, a
    commented-out socket must not hide a live one, which is why this strips
    rather than skips whole files.

    `//` is only treated as a comment at the start of a trimmed line, so
    `wss://` and `https://` inside code survive.
    """
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"\{#.*?#\}", " ", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    kept = []
    for line in text.splitlines():
        if line.strip().startswith(("//", "*")):
            continue
        kept.append(line)
    return "\n".join(kept)


def _scan_targets():
    """Every shipped template and front-end JS file, as (relpath, source)."""
    out = []
    for path in sorted(TEMPLATES.glob("*.html")):
        out.append((f"templates/{path.name}", path.read_text(encoding="utf-8")))
    for path in sorted(STATIC_JS.glob("*.js")):
        out.append((f"static/js/{path.name}", path.read_text(encoding="utf-8")))
    return out


# ── the class-level rule ────────────────────────────────────────────────

def test_no_raw_websocket_outside_the_ladder_module():
    """No page may hand-roll a socket; the ladder owns the URL decision.

    A new inline socket is how the 53 bare-label fallback rows happened in the
    first place: each page re-implemented "which URL, and when to give up" and
    got a worse answer than live_stream.js's.
    """
    offenders = {}
    for rel, src in _scan_targets():
        if rel in ALLOWED_RAW_SOCKET_FILES or rel == LADDER_MODULE_REL:
            continue
        hits = RAW_SOCKET_RE.findall(_strip_comments(src))
        if hits:
            offenders[rel] = len(hits)
    assert offenders == {}, (
        "raw `new WebSocket(` outside the ladder module: "
        f"{offenders}. Use WssLadder.create({{...}}) from "
        "static/js/wss_ladder.js, or add a reasoned exception here."
    )


def test_the_scan_pattern_still_works():
    """Guard the guard, now that NOTHING in the tree should match.

    A rotted pattern reads exactly like a clean tree, and as of PR 3 the
    class-level rule is a plain assert-zero -- so there is no longer a real
    file to prove the regex against. It is therefore exercised on synthetic
    samples, which is the only honest option once the baseline is empty.

    History: this anchored on live_stream.js until PR 2 migrated it, then on
    the baseline itself until PR 3 emptied it. Each step was forced by a
    failing assertion rather than noticed by hand.
    """
    for sample in ("new WebSocket(url)", "new  WebSocket ('wss://x')",
                   "ws = new\tWebSocket(u)"):
        assert RAW_SOCKET_RE.search(sample), f"pattern missed: {sample!r}"
    for benign in ("new WebSocketLadder(", "WssLadder.create(",
                   "new WebSocketImpl(url)"):
        assert not RAW_SOCKET_RE.search(benign), f"pattern over-matched: {benign!r}"


def test_the_baseline_is_empty_and_stays_empty():
    """The ratchet reached zero on 2026-12-13 (PR 3) and retires itself.

    Every socket on the site now goes through static/js/wss_ladder.js. The
    exception list exists only so that re-adding one is a visible, reviewed
    act rather than a quiet import -- it must never gain an entry again.

    Sequence, each step forced by a failing assertion rather than remembered:
    three files (PR 1) -> two once live_stream.js migrated (PR 2) -> none once
    pools.html and whales.html migrated (PR 3).
    """
    assert ALLOWED_RAW_SOCKET_FILES == set(), (
        "a hand-rolled socket is back. That is how the 53 bare-label fallback "
        "rows happened, one page at a time -- migrate the surface onto "
        "WssLadder.create() instead of listing it here."
    )


def test_the_two_unmigrated_pages_do_not_post_fallback_telemetry():
    """Pins the attribution this PR's justification rests on.

    The 53 walker_node_fallback rows carrying a BARE primary label are
    attributed to tokens.html + wallet.html. That only holds while pools.html
    and whales.html post no fallback telemetry at all -- if either starts, the
    bare-label tell stops identifying the migrated pages and the measurement
    in this module's docstring becomes wrong.
    """
    for name in ("pools.html", "whales.html"):
        src = _strip_comments((TEMPLATES / name).read_text(encoding="utf-8"))
        assert "walker-node-fallback" not in src, (
            f"{name} now posts fallback telemetry -- re-derive the 53-row "
            "attribution before trusting the bare-label tell"
        )


def test_the_ladder_module_does_not_itself_use_a_raw_socket():
    """It constructs through the injected WebSocketImpl, which is what makes
    the behavioural suite able to drive the real shipped module."""
    src = _strip_comments(JS_MODULE.read_text(encoding="utf-8"))
    assert not RAW_SOCKET_RE.search(src)
    assert "new WebSocketImpl(" in src
    assert "opts.WebSocket" in src, "the seam the node tests inject through"


#: Every template whose inline socket goes through the module. All four as of
#: 2026-12-13 (PR 3) -- there are no others, because the class-level rule above
#: is now a plain assert-zero.
LADDER_PAGES = ("tokens.html", "wallet.html", "pools.html", "whales.html")


def test_every_page_socket_uses_the_module():
    for name in LADDER_PAGES:
        code = _strip_comments((TEMPLATES / name).read_text(encoding="utf-8"))
        assert "WssLadder.create(" in code, f"{name} does not use the module"
        assert "ladder.connect()" in code, f"{name} never starts the ladder"
        assert not RAW_SOCKET_RE.search(code), f"{name} still hand-rolls a socket"


def test_the_module_is_loaded_once_from_head_meta_not_per_page():
    """The tag lives in _head_meta.html only.

    PR 1 gave tokens.html and wallet.html their own tag because nothing else
    loaded the module yet. PR 2 added it to _head_meta.html for every page
    (live_stream.js needs it there), which made the per-page tags redundant --
    harmless, since the module early-returns on window.WssLadder, but it read
    as two independent dependencies on one file. PR 3 removed them.

    _head_meta.html is in <head>, so the module is defined long before any of
    these pages' inline sockets call create() at parse time.
    """
    head = (TEMPLATES / "_head_meta.html").read_text(encoding="utf-8")
    assert 'src="/static/js/wss_ladder.js"' in head, (
        "_head_meta.html must load the module for every page"
    )
    for name in LADDER_PAGES:
        html = (TEMPLATES / name).read_text(encoding="utf-8")
        assert '<script src="/static/js/wss_ladder.js">' not in html, (
            f"{name} carries a duplicate per-page tag; _head_meta.html "
            "already loads the module"
        )
        assert '{% include "_head_meta.html" %}' in html, (
            f"{name} relies on the module but does not include _head_meta.html"
        )


def test_whales_preserves_the_relay_tier_gate():
    """A below-cut tier must never be served by our relay.

    The relay's whale_transactions feed is CUT at RELAY_WHALE_TIER_DROPS, so
    for a tier below that cut our node simply never sends those whales and the
    page would show FEWER whales than its own tier claims. That is a
    correctness rule, not a preference.

    Expressed previously by pre-setting wsUsingFallback = true, which the
    ladder has no equivalent of; now by handing the ladder an EMPTY primaryUrl,
    which pins it to the public targets and the raw transactions stream.
    """
    code = _strip_comments((TEMPLATES / "whales.html").read_text(encoding="utf-8"))
    assert "RELAY_WHALE_TIER_DROPS = 50000000000" in code, "the cut moved"
    assert "tierDrops < RELAY_WHALE_TIER_DROPS" in code, "the gate is gone"
    assert "mayUseOwnRelay" in code
    # The gate must decide the LADDER'S URL, not merely a payload shape: a
    # below-cut tier that still connected to our relay would under-report.
    assert "primaryUrl: mayUseOwnRelay ? streamPrimary : ''" in code, (
        "the tier gate must pin the ladder to public targets, not just the "
        "subscribe payload"
    )
    # And the named relay feed must stay gated behind the same flag.
    assert "ownRelay = (mayUseOwnRelay && url === streamPrimary)" in code


def test_page_sockets_keep_proof_of_life_stricter_than_tcp_open():
    """TCP open was never proof on these pages -- that is what caused the ~1s
    reconnect loop when the relay accepted a handshake and then rejected the
    subscription. Each page hands the ladder a predicate keyed on a subscribe
    response for its own id, or a real transaction frame."""
    for name, fn in (("pools.html", "isPoolsProof"), ("whales.html", "isWhalesProof")):
        code = _strip_comments((TEMPLATES / name).read_text(encoding="utf-8"))
        assert f"function {fn}(" in code, f"{name} lost its proof predicate"
        assert "isProofOfLife" in code, f"{name} does not pass it to the ladder"
        stream_id = "pools-stream" if name == "pools.html" else "whales-stream"
        assert stream_id in code


def test_page_templates_no_longer_carry_their_own_fallback_machinery():
    """Each page kept its protocol and UI; the URL decision moved out.

    Comment prose explaining what was removed is allowed -- the WAS/NOW blocks
    name these identifiers deliberately -- so this reads stripped source.
    """
    dead = (
        "__xrpldashboardWssUsingFallback",
        "__xrpldashboardWssFailCount",
        "CONSECUTIVE_FAIL_TO_FALLBACK",
        "__provenLive",
    )
    for name in ("tokens.html", "wallet.html"):
        src = _strip_comments((TEMPLATES / name).read_text(encoding="utf-8"))
        still_there = [d for d in dead if d in src]
        assert still_there == [], f"{name} still carries {still_there}"


def test_wallet_branches_its_payload_on_the_own_node_flag():
    """The named relay feed exists ONLY on our own node.

    With no own node configured app.py defaults primary == fallback ==
    xrplcluster, and urlIdx 0 is then still "primary" to the ladder -- so
    branching on `url === streamPrimary` would send xrplcluster a feed it does
    not serve. The old code seeded `wsUsingFallback = (streamPrimary ===
    streamFallback)` for exactly this reason; the flag preserves it.
    """
    src = _strip_comments((TEMPLATES / "wallet.html").read_text(encoding="utf-8"))
    assert "live_stream_wss_own_node" in src, "the own-node flag is not read"
    assert "ownNode && url === streamPrimary" in src, (
        "the payload must branch on the own-node flag, not on the url alone"
    )
    assert "wallet_transactions" in src, "the named relay feed is still sent"


# ── the module's own constants, read from source ────────────────────────

def test_module_constants_are_the_agreed_ladder():
    src = JS_MODULE.read_text(encoding="utf-8")
    m = re.search(r"PRIMARY_BACKOFF_MS\s*=\s*\[([^\]]+)\]", src)
    assert m, "PRIMARY_BACKOFF_MS not found"
    assert [int(x.strip()) for x in m.group(1).split(",")] == [2000, 6000, 18000]
    assert re.search(r"PRIMARY_FAIL_LIMIT\s*=\s*3\b", src)
    assert re.search(r"PRIMARY_WATCHDOG_MS\s*=\s*15000\b", src)
    assert re.search(r"PRIMARY_RETRY_MS\s*=\s*30000\b", src)


def test_module_has_three_public_targets():
    """One fallback is what the page sockets had, and why all 53 rows went to
    the same host."""
    src = JS_MODULE.read_text(encoding="utf-8")
    m = re.search(r"PUBLIC_URLS\s*=\s*\[(.*?)\]", src, re.S)
    assert m, "PUBLIC_URLS not found"
    urls = re.findall(r"'([^']+)'", m.group(1))
    assert urls == [
        "wss://xrplcluster.com",
        "wss://s2.ripple.com",
        "wss://s1.ripple.com",
    ], urls


def test_watchdog_closes_without_stepping():
    """The second ported bug: the watchdog used to advance urlIdx AND close,
    and onclose then advanced again -- so one trip skipped a candidate."""
    src = JS_MODULE.read_text(encoding="utf-8")
    i = src.index("watchdogTimer = setTimeout(")
    body = src[i:src.index("}, PRIMARY_WATCHDOG_MS)", i)]
    assert "urlIdx" not in body, (
        "the watchdog must not touch urlIdx; onclose owns step-or-retry"
    )
    assert "ws.close()" in body


def test_background_retry_resets_the_failure_count():
    """The deliberate DIVERGENCE from live_stream.js, pinned so it cannot be
    "tidied" back into a no-op.

    On conceding, primaryFailures is left at PRIMARY_FAIL_LIMIT. Without a
    reset, the retry's own close reaches stepOrRetryPrimary() with
    isOnPrimary() true, increments to limit+1, fails the `< limit` test and
    advances urlIdx straight back off the primary -- so the reader never gets
    a socket to our node and the retry just churns the fallback every 30s.
    live_stream.js:197-202 has this defect today; PR 2 fixes it there.
    """
    src = JS_MODULE.read_text(encoding="utf-8")
    i = src.index("retryTimer = setInterval(")
    body = src[i:src.index("}, PRIMARY_RETRY_MS)", i)]
    assert "primaryFailures = 0" in body, (
        "without this the background primary retry can never reach the primary"
    )
    assert "urls.indexOf(primaryUrl)" in body


def test_telemetry_posts_the_full_url_not_a_bare_label():
    """The bare host label is what made the 53 rows unattributable."""
    src = JS_MODULE.read_text(encoding="utf-8")
    i = src.index("function pingFallbackTelemetry")
    body = src[i:src.index("function noteFallbackLive", i)]
    assert "primary: primaryUrl" in body, "must post the full wss:// url"
    assert "fallback: fallbackUrl" in body
    assert "fallbackPinged" in body, "must fire at most once per session"
    assert "if (fallbackUrl === primaryUrl) return;" in body, (
        "primary->primary rows were the bulk of the 2026-09 false positives"
    )


# ── the behavioural suite, under node ───────────────────────────────────

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_ladder_behaviour_under_node():
    """Runs tests/js/wss_ladder.test.js against the REAL shipped module.

    Fake clock, fake WebSocket, fake fetch, no network. Covers the ladder
    order (3 primary attempts with staged backoff before any public step,
    walking the public targets without skipping), the watchdog (armed only on
    the primary, advances one url not two, disarmed by ANY inbound frame),
    recovery (a live frame forgives earlier failures; the 30s retry returns
    the reader to our node and then stops), the telemetry contract, and the
    caller seam.

    node is DECLARED in ci.yml via actions/setup-node, so this cannot
    silently stop running after a runner-image change.
    """
    proc = subprocess.run(
        [shutil.which("node"), str(JS_TEST)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, (
        "node assertions failed:\n" + proc.stdout[-4000:] + proc.stderr[-4000:]
    )
    assert "passed" in proc.stdout, proc.stdout[-2000:]
    count = int(re.search(r"(\d+) passed", proc.stdout).group(1))
    assert count >= 26, f"expected the full suite, only {count} ran"
