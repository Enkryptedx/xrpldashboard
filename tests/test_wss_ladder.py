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
ALLOWED_RAW_SOCKET_FILES = {
    "templates/pools.html",
    "templates/whales.html",
}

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


def test_the_scan_actually_matches_something():
    """Guard the guard.

    A rotted pattern reads exactly like a clean tree, so the scan must be
    proven to still match a file that genuinely hand-rolls a socket.

    Re-anchored 2026-12-13 (PR 2): this used to point at live_stream.js, which
    has now been migrated and no longer matches. It deliberately anchors on
    the BASELINE rather than on one named file, so the next migration moves
    the anchor automatically instead of silently emptying this guard -- and
    when the baseline finally reaches zero, the assertion below says so
    explicitly rather than passing on nothing.
    """
    assert ALLOWED_RAW_SOCKET_FILES, (
        "baseline is empty: every surface is migrated, so delete this guard "
        "and turn the class-level rule into a plain assert-zero"
    )
    matched = {}
    for rel in sorted(ALLOWED_RAW_SOCKET_FILES):
        src = (ROOT / rel).read_text(encoding="utf-8")
        matched[rel] = len(RAW_SOCKET_RE.findall(_strip_comments(src)))
    assert any(matched.values()), (
        f"the raw-socket pattern matched nothing in {sorted(matched)} -- it "
        "has rotted, so the class-level test is passing on nothing"
    )


def test_the_raw_socket_baseline_is_exactly_the_known_two():
    """The ratchet. This set may shrink as surfaces migrate; it may never grow.

    A THIRD hand-rolled socket is the regression this file exists to catch --
    that is how the 53 bare-label fallback rows happened, one page at a time.
    If you are here because this failed: migrate the new page onto
    WssLadder.create() rather than adding it below.

    Was three until 2026-12-13; PR 2 migrated static/js/live_stream.js.
    PR 3 takes the remaining two.
    """
    assert ALLOWED_RAW_SOCKET_FILES == {
        "templates/pools.html",
        "templates/whales.html",
    }, "the baseline may only shrink; migrate the surface instead"


def test_every_baselined_file_still_has_a_raw_socket():
    """Keep the ratchet honest in the shrinking direction too.

    Once a surface is migrated its entry must be REMOVED, not left behind as a
    permanent licence. A stale entry would silently re-permit a hand-rolled
    socket on a page that had already been cleaned up.
    """
    stale = []
    for rel in sorted(ALLOWED_RAW_SOCKET_FILES):
        src = (ROOT / rel).read_text(encoding="utf-8")
        if not RAW_SOCKET_RE.search(_strip_comments(src)):
            stale.append(rel)
    assert stale == [], (
        f"{stale} no longer hand-rolls a socket -- drop it from the baseline"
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


def test_both_page_templates_load_and_use_the_module():
    for name in ("tokens.html", "wallet.html"):
        html = (TEMPLATES / name).read_text(encoding="utf-8")
        assert 'src="/static/js/wss_ladder.js"' in html, f"{name} does not load it"
        assert "WssLadder.create(" in html, f"{name} does not use it"
        # The tag must precede the inline script that calls create() at parse
        # time; a later tag would throw on window.WssLadder.
        #
        # Read from STRIPPED source: the Jinja comment above each tag explains
        # this very ordering rule and names WssLadder.create() while doing so,
        # so a raw-source index finds the explanation before the tag and fails
        # on a correctly ordered file.
        code = _strip_comments(html)
        assert code.index('src="/static/js/wss_ladder.js"') < code.index(
            "WssLadder.create("
        ), f"{name} loads the module after using it"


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
