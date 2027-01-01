"""Visible counts must render from their source, never be typed.

2027-01-01 audit. Four typed numbers had drifted or could drift:

  /connect:111         "The 15 tools"  while openapi.json reported 19
  methodology:788      "15-tool MCP inventory"                  likewise
  about.html:150       "13 pending protocol amendments (10 in flight,
                        3 in their 14-day countdown)" vs a live 7 / 0
  about.html:154       "74 named accounts" -- correct that day, ungraded

The amendments one is the instructive case: about() was ALREADY computing
the live in-flight count and passing it to the template, which ignored it and
printed a hard-coded 13. The fix is not new plumbing, it is consuming the
plumbing that existed.

Source-level tests: no DB, no network, no render.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Template source with Jinja {# #} comments stripped.

    A "this typed string must be gone" assertion will otherwise match the
    comment that DOCUMENTS the removal -- which is exactly what happened when
    this file was written: the comment above about.html's amendments line
    quotes the old "13 pending protocol amendments (10 in flight, 3 in their
    14-day countdown)" wording, and the test failed on its own explanation.
    Stripping comments keeps the documentation and keeps the assertion honest.
    """
    return re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)


# --------------------------------------------------------------------------
# The typed numbers must be gone
# --------------------------------------------------------------------------

def test_connect_no_longer_types_the_tool_count():
    src = _read_no_comments("templates", "connect.html")
    assert "The 15 tools appear" not in src
    assert "{{ tool_count }}" in src


def test_methodology_no_longer_types_the_tool_count():
    src = _read_no_comments("templates", "methodology.html")
    assert "15-tool MCP inventory" not in src
    assert "{{ tool_count }}" in src


def test_about_no_longer_types_amendment_counts():
    src = _read_no_comments("templates", "about.html")
    for typed in ("13 pending protocol amendments",
                  "10 in flight",
                  "3 in their 14-day countdown"):
        assert typed not in src, f"still types {typed!r}"
    assert "amendments_in_flight" in src


def test_about_no_longer_types_the_named_account_count():
    src = _read_no_comments("templates", "about.html")
    assert "74 named accounts" not in src
    assert "attested_count" in src


# --------------------------------------------------------------------------
# They must read the SAME source the spec reads
# --------------------------------------------------------------------------

def test_tool_count_comes_from_the_openapi_inventory():
    """connect() and methodology() must both pass the same length openapi
    reports as info.x-mcp-tools.tool_count, so page and spec cannot diverge."""
    src = _read("app.py")
    spec = "\"tool_count\": len(AGENT_TIER_MCP_INVENTORY_ENRICHED)"
    assert spec in src, "openapi's tool_count source moved"
    passes = src.count("tool_count=len(AGENT_TIER_MCP_INVENTORY_ENRICHED)")
    assert passes == 2, (
        f"expected connect() and methodology() to pass the inventory length, "
        f"found {passes}"
    )


def test_about_reads_named_accounts_at_render_time():
    src = _read("app.py")
    assert "attested_count = len(json.load(f))" in src
    assert "attested_count=attested_count" in src


def test_about_fetches_both_amendment_figures_from_one_state_read():
    """Two figures, one fetch -- a second fetch_amendments_state_cached() call
    could straddle a cache boundary and report an inconsistent pair."""
    src = _read("app.py")
    i = src.index("def about():")
    body = src[i:i + 2600]
    assert body.count("fetch_amendments_state_cached()") == 1, \
        "about() should read the amendments state exactly once"
    assert "_amd_state.get(\"in_flight_count\")" in body
    assert "len(_amd_state.get(\"majorities\") or [])" in body
    assert "amendments_in_countdown=amendments_in_countdown" in src


# --------------------------------------------------------------------------
# Degradation: never print None, never print "0 in countdown"
# --------------------------------------------------------------------------

def test_countdown_clause_is_suppressed_at_zero():
    """Printing '0 in their 14-day countdown' reads as a broken widget. The
    clause must be inside a truthiness guard, not an is-not-none guard."""
    src = _read("templates", "about.html")
    assert "{%- if amendments_in_countdown %}" in src


def test_amendments_line_degrades_without_rendering_none():
    """about() sets both figures to None if the state read raises."""
    src = _read("templates", "about.html")
    assert "{%- if amendments_in_flight is not none -%}" in src
    assert "live tracker — protocol amendments summarized in plain language" in src


def test_named_account_line_degrades_without_rendering_none():
    src = _read("templates", "about.html")
    i = src.index("named accounts on our watchlist")
    line = src[max(0, i - 200):i + 80]
    assert "{% if attested_count %}" in line


# --------------------------------------------------------------------------
# 600 stays typed, deliberately (Charlie, 2027-01-01)
# --------------------------------------------------------------------------

def test_mcp_hourly_limit_is_still_typed_on_purpose():
    """Left as-is by explicit decision: the figure is correct and there is no
    named constant to template from. Introducing one was out of scope. This
    records the decision so a later reader does not 'finish the job'."""
    src = _read("templates", "methodology.html")
    assert "600 tool calls per hour per session." in src


# --------------------------------------------------------------------------
# Guard against re-typing
# --------------------------------------------------------------------------

def test_no_bare_two_digit_tool_count_returns_to_either_page():
    for page in ("connect.html", "methodology.html"):
        src = _read_no_comments("templates", page)
        assert not re.search(r"\b1[0-9][- ]tool", src), \
            f"{page} re-typed a tool count"


def test_the_comment_stripper_actually_strips():
    """Guard the guard: if _read_no_comments stopped working, several
    assertions above would silently pass against commented-out text."""
    raw = _read("templates", "about.html")
    stripped = _read_no_comments("templates", "about.html")
    assert "{#" in raw, "fixture assumes about.html carries Jinja comments"
    assert "{#" not in stripped
    assert len(stripped) < len(raw)
