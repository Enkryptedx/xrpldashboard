"""/amendments sourcing banner: one text per state (2026-12-05).

The banner used to print a single sentence for BOTH fallback states, saying
our node "was unavailable for this fetch" even when `page_sourcing` was
`public-no-tunnel-configured` -- a state that means the tunnel env was never
configured, so our node was never ASKED. Reading a config gap as an outage is
the one way this banner can mislead, and the two causes call for different
reader actions.

Also pins the properties that made this surface safe in the first place, so
they cannot regress:

  * the banner NEVER renders on `sovereign` -- never lead with the fallback;
  * the countdown does not depend on the browser ledger stream. This page
    loads no live_stream.js, so visitor load cannot push anyone onto public
    data here; the only way the banner appears is a SERVER-side sourcing
    value. (Other surfaces DO ride live_stream.js -- that is a separate fix.)

The banner region is extracted from the REAL template and rendered, rather
than retyped into the test, so these assertions bind the shipped text.
"""
from __future__ import annotations

import html
import os
import re

import jinja2
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL = os.path.join(REPO, "templates", "amendments.html")

FALLBACK_TEXT = ("Our node didn't answer \u2014 these figures came from a public "
                 "XRPL node. Checking ours again shortly.")
NO_TUNNEL_TEXT = ("Not reading our own node right now \u2014 these figures came "
                  "from a public XRPL node.")


def _source() -> str:
    return open(TPL, encoding="utf-8").read()


def _banner_region() -> str:
    """The real banner block, lifted from the template by its own markers."""
    src = _source()
    start = src.index("{% if page_sourcing in (")
    # walk to the matching endif (the block contains one nested if/else)
    depth, i = 0, start
    while True:
        m = re.compile(r"\{%-?\s*(if|endif)\b").search(src, i)
        assert m, "unbalanced if/endif in the banner block"
        depth += 1 if m.group(1) == "if" else -1
        i = m.end()
        if depth == 0:
            return src[start:src.index("%}", i) + 2]


def _render(sourcing: str) -> str:
    """Render with autoescape ON (as production does), then unescape.

    Autoescape turns the apostrophe in "didn't" into `&#39;`, so asserting
    on the raw output compares against markup rather than against what a
    reader sees. Escaping stays enabled so the template is exercised the
    way Flask exercises it; the unescape is only so the assertions talk
    about reader-visible text.
    """
    env = jinja2.Environment(autoescape=True)
    env.globals["_"] = lambda s: s          # no-op gettext
    out = env.from_string(_banner_region()).render(page_sourcing=sourcing)
    return html.unescape(out)


# ───────────────────────── one text per state ─────────────────────────

def test_sovereign_renders_no_banner():
    assert _render("sovereign").strip() == "", "never lead with the fallback"


def test_fallback_public_rpc_says_our_node_did_not_answer():
    out = _render("fallback-public-rpc")
    assert FALLBACK_TEXT in out
    assert NO_TUNNEL_TEXT not in out, "the two states must not share a sentence"


def test_no_tunnel_configured_does_not_claim_an_outage():
    out = _render("public-no-tunnel-configured")
    assert NO_TUNNEL_TEXT in out
    assert FALLBACK_TEXT not in out
    for word in ("unavailable", "didn't answer", "did not answer", "down"):
        assert word not in out, (
            f"{word!r} implies our node failed; this state means it was "
            "never asked")


def test_the_two_texts_are_actually_different():
    a = _render("fallback-public-rpc")
    b = _render("public-no-tunnel-configured")
    assert a != b
    assert FALLBACK_TEXT != NO_TUNNEL_TEXT


def test_banner_exposes_the_raw_sourcing_value():
    """So a machine surface reports the same state the prose describes."""
    for s in ("fallback-public-rpc", "public-no-tunnel-configured"):
        assert f'data-sourcing="{s}"' in _render(s)


def test_the_old_conflating_sentence_is_gone():
    assert "was unavailable for this fetch" not in _source()


@pytest.mark.parametrize("sourcing", ["sovereign", "fallback-public-rpc",
                                      "public-no-tunnel-configured", "", None])
def test_every_sourcing_value_renders_without_error(sourcing):
    _render(sourcing)          # unknown/empty must not raise


def test_unknown_sourcing_shows_no_banner():
    """A new sourcing value must not silently paint an outage banner."""
    assert _render("something-new").strip() == ""


# ───────────── the countdown must not ride the browser stream ─────────────

def _code_only() -> str:
    """Template source with Jinja and HTML comments stripped.

    The comments in this template deliberately NAME live_stream.js while
    explaining that the page does not load it, so a raw substring scan
    matches the explanation and reports a dependency that is not there.
    """
    src = _source()
    src = re.sub(r"\{#.*?#\}", "", src, flags=re.S)
    src = re.sub(r"<!--.*?-->", "", src, flags=re.S)
    return src


def test_page_loads_no_browser_ledger_stream():
    code = _code_only()
    # the script tag that would pull the shared stream in
    assert not re.search(r"<script[^>]+live_stream", code)
    # and no call into it
    assert "LiveStream." not in code
    assert "onLedger(" not in code


def test_the_comment_still_records_why_that_matters():
    """The explanation must survive; only the dependency is forbidden."""
    assert "live_stream.js" in _source(), "keep the why on record"


def test_countdown_is_server_rendered_from_the_fetched_state():
    src = _source()
    assert "countdown_to" in src, "initial value must be server-rendered"
    assert "data-activation-iso" in src, "local-clock tick target"
    assert "data-majority-close-iso" in src, "majority CloseTime reaches the page"


def test_no_public_rpc_host_is_hardcoded_into_the_banner():
    """The disclosure names the SOURCE, never a baked-in endpoint."""
    region = _banner_region()
    for host in ("s1.ripple.com", "xrplcluster.com", "data.xrpl.org"):
        assert host not in region


# ───────────── the route still derives sourcing from the fetcher ─────────────

def test_route_takes_sourcing_from_the_fetcher_result():
    app_src = open(os.path.join(REPO, "app.py"), encoding="utf-8").read()
    assert 'page_sourcing = state.get("sourcing") or "sovereign"' in app_src
    assert "page_sourcing=page_sourcing," in app_src
