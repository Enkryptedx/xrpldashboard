"""Homepage must not hard-code a live status word into static copy.

2026-12-31: `templates/index.html` carried an UNCONDITIONAL string reading
"... totals updated every ~60s - escrow refresh paused - see as-of stamp
below". There is no `{% if %}` anywhere near it, so the homepage told every
visitor the escrow refresh was paused permanently -- while `escrow_walker`
was healthy (last_run_ok=t, 0 consecutive failures, completing on its 1800s
cadence). Two outside AI audits picked it up and reported it as a live
outage; it was stale typed copy.

A status word like "paused" or "delayed" is a claim about RUNTIME STATE. It
must come from state (a context flag, a freshness stamp), never from a typed
string, because a typed one cannot ever become false again on its own.

These tests read the template SOURCE rather than a render, so they need no
DB and no network and run in the trust-critical chain.
"""

import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(HERE, "templates", "index.html")

# Words that assert something about live state. Hard-coding any of these into
# static copy is the bug class this file exists to prevent.
STATUS_WORDS = (
    "paused",
    "refresh delayed",
    "feed unavailable",
    "currently offline",
    "temporarily stale",
)


def _source():
    with open(INDEX, encoding="utf-8") as fh:
        return fh.read()


def test_escrow_refresh_paused_clause_is_gone():
    """The exact 2026-12-31 clause must not come back."""
    src = _source()
    assert "escrow refresh paused" not in src, (
        "templates/index.html still hard-codes 'escrow refresh paused'. "
        "A refresh-state claim must be driven by state, not typed copy."
    )


def test_xc_sub_lines_carry_no_hardcoded_status_word():
    """No `.xc-sub` caption may hard-code a live-status word.

    `.xc-sub` is the supply/escrow caption under the hero counter -- the
    element that carried the stale clause. Scoped deliberately: this asserts
    on the element, not the whole page, because other parts of the template
    legitimately render status words out of context variables.
    """
    offenders = []
    for line in _source().splitlines():
        if "xc-sub" not in line:
            continue
        low = line.lower()
        for word in STATUS_WORDS:
            if word in low:
                offenders.append((word, line.strip()[:120]))
    assert not offenders, f"hard-coded status word(s) in .xc-sub: {offenders}"


def test_xc_sub_caption_still_describes_the_sourcing():
    """Guard against over-deletion: the sourcing disclosure must survive.

    Removing the stale clause must not take the own-node disclosure or the
    refresh cadence with it -- those are true, and the disclosure line is a
    trust surface.
    """
    src = _source()
    xc_sub = [ln for ln in src.splitlines() if "xc-sub" in ln]
    assert xc_sub, "no .xc-sub caption found in templates/index.html"
    joined = " ".join(xc_sub)
    assert "from our own node" in joined, "own-node sourcing disclosure lost"
    assert "100B design supply" in joined, "design-supply context lost"


def test_no_stray_separator_left_behind():
    """Deleting a trailing clause must not leave a dangling separator."""
    for line in _source().splitlines():
        if "xc-sub" not in line:
            continue
        m = re.search(r"_\('([^']*)'\)", line)
        if not m:
            continue
        text = m.group(1).strip()
        assert not text.endswith("\u00b7"), f"caption ends in a separator: {text!r}"
        assert "\u00b7 \u00b7" not in text, f"double separator in caption: {text!r}"
        assert "\u2014 \u00b7" not in text, f"orphaned em-dash in caption: {text!r}"
