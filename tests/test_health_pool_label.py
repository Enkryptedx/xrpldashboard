"""/health must not print a bare pool count the homepage contradicts.

2027-01-01 audit. /health said "A live catalogue of the 31,496 AMM pools we
currently track on the XRP Ledger" while the homepage said "22,296 priced of
30,163 pools". Both were correct for what they measured -- amms_in_index is
pools INDEXED (len(amm_index), app.py:4089), ranked_pool_count is pools RANKED
and browsable -- but two bare numbers on two pages invite the reader to
conclude one is stale, and an outside audit did exactly that.

I also got the attribution wrong twice before pinning it: I first blamed the
rank_amms cursor total. The cursor walks the same index, so cursor-total and
amms_in_index are the same figure from the same source -- but "the cursor
produces it" was wrong, and only reading app.py:4089 settled it.

The fix names both quantities and explains the gap. No DB, no network.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

HEALTH = ("templates", "health.html")


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Jinja {# #} comments AND <style> blocks stripped.

    Comments: a 'this text must be gone' assertion otherwise matches the
    comment documenting its removal.

    Style blocks: health.html line 38 contains the CSS colour
    rgba(59,130,246,0.05), which contains the substring "30,246". A raw
    substring check for a typed pool count matched that and failed against
    correct code -- a stylesheet is not prose and must not be searched for
    copy. Found the hard way on this very file.
    """
    src = re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)
    return re.sub(r"<style[^>]*>.*?</style>", "", src, flags=re.S | re.I)


# --------------------------------------------------------------------------
# Approved wording
# --------------------------------------------------------------------------

def test_indexed_phrasing_is_the_approved_text():
    src = _read(*HEALTH)
    assert "AMM pools indexed on the XRP Ledger." in src


def test_ranked_clause_is_the_approved_text():
    src = _read(*HEALTH)
    assert "that are ranked appear on" in src
    assert "the rest are still being scanned or have no usable price." in src


def test_ranked_clause_links_to_pools():
    src = _read(*HEALTH)
    i = src.index("that are ranked appear on")
    assert '<a href="/pools">/pools</a>' in src[i:i + 200]


def test_the_ambiguous_phrasing_is_gone():
    """'pools we currently track' beside a bare number was the whole bug."""
    src = _read_no_comments(*HEALTH)
    assert "AMM pools we currently track" not in src


def test_the_amm_explainer_survives():
    """Don't over-delete: the what-is-an-AMM sentence is still wanted."""
    src = _read(*HEALTH)
    assert "without an order book" in src


# --------------------------------------------------------------------------
# Both numbers come from data, neither is typed
# --------------------------------------------------------------------------

def test_neither_count_is_typed():
    """Neither figure may be typed into the markup.

    Matched on word boundaries over comment- and style-stripped source: a
    bare `in` check hit the CSS colour rgba(59,130,246,0.05) and failed
    against correct code.
    """
    src = _read_no_comments(*HEALTH)
    for typed in ("31,496", "30,163", "30,246"):
        assert not re.search(rf"(?<![\d.]){re.escape(typed)}(?![\d.])", src), (
            f"{typed!r} is hard-coded into the template"
        )


def test_the_stripper_removes_style_blocks():
    """Guard the guard: if <style> stripping regressed, the typed-count
    assertion would fail on a CSS colour again and look like a real finding.

    Deliberately does NOT assert "rgba(" is absent. The first version did, and
    failed -- health.html has a <script> block containing rgba() for canvas
    drawing, which this stripper is not meant to touch. Asserting a side
    effect the function never promised is how a guard test becomes noise.
    """
    raw = _read(*HEALTH)
    stripped = _read_no_comments(*HEALTH)
    assert "<style" in raw, "fixture assumes health.html carries a style block"
    assert "<style" not in stripped


def test_boundary_match_rejects_a_css_colour():
    """The actual property that makes test_neither_count_is_typed correct.

    rgba(59,130,246,0.05) contains the substring "30,246". A bare `in` check
    matched it and failed against correct code; the boundary lookarounds are
    what reject it.
    """
    assert not re.search(r"(?<![\d.])30,246(?![\d.])", "rgba(59,130,246,0.05)")
    assert re.search(r"(?<![\d.])30,246(?![\d.])", "about 30,246 pools")


def test_indexed_count_renders_amms_in_index():
    src = _read(*HEALTH)
    i = src.index("AMM pools indexed on the XRP Ledger.")
    assert "scan.amms_in_index" in src[max(0, i - 300):i]


def test_ranked_count_renders_the_route_variable():
    src = _read(*HEALTH)
    i = src.index("that are ranked appear on")
    assert "ranked_pool_count" in src[max(0, i - 300):i]


# --------------------------------------------------------------------------
# Degradation: a missing ranked count must omit the clause, not half-print it
# --------------------------------------------------------------------------

def test_ranked_clause_is_guarded_on_none():
    """The /health route sets ranked_pool_count=None when PG is unavailable.
    Printing 'The None that are ranked' would be worse than saying nothing."""
    src = _read(*HEALTH)
    assert "{% if ranked_pool_count is not none %}" in src


def test_indexed_count_keeps_its_own_none_guard():
    """Pre-existing guard must survive the edit."""
    src = _read(*HEALTH)
    assert 'if scan.amms_in_index is not none else "—"' in src


# --------------------------------------------------------------------------
# The route actually supplies it
# --------------------------------------------------------------------------

def test_route_passes_ranked_pool_count():
    src = _read("app.py")
    assert "ranked_pool_count=ranked_pool_count," in src


def test_route_reads_it_from_the_sql_aggregate_not_a_full_scan():
    """read_amm_homepage_stats aggregates in SQL -- its docstring says it
    exists to stop the homepage pulling ~30,300 rows per render. /health must
    use that, not materialise the pool list."""
    src = _read("app.py")
    i = src.index("ranked_pool_count = None")
    block = src[i:i + 600]
    assert "db.read_amm_homepage_stats(top_n=1)" in block
    assert "pool_count" in block


def test_route_failure_degrades_to_none():
    src = _read("app.py")
    i = src.index("ranked_pool_count = None")
    block = src[i:i + 600]
    assert "except Exception:" in block, "a PG hiccup must not 500 /health"
