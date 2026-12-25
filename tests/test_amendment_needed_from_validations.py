"""The published "votes needed" is derived from the validations HEARD.

WHY THIS FILE EXISTS
--------------------
Four surfaces computed the activation bar as `stored_threshold + 1`. That
stored threshold is rippled's raw 80% LINE as an upstream recorded it, and
both of our upstreams pin it to a 35-member UNL basis — so on a roll call
heard by fewer than 35 validators it is one too high, and `+1` publishes a bar
one above that again.

The case that proves it is real, not theoretical:

    fixCleanup3_5_0, 2026-12-17. Heard by 34 validators with 28 yes.
      stored threshold ............ 28   (pinned to /35)
      rippled's own line .......... max(1, (34*80)/100) = 27
      bar (strictly greater) ...... 28
      28 yes  ->  PASSES

    It gained majority on-ledger at CloseTime 850854530 = 2026-12-17
    20:28:50 UTC, activating 2026-12-31 20:28:50 UTC. Publishing
    `threshold + 1` = 29 would have called a passing amendment one vote short
    and moved the activation date by a day.

So 34 validations is the discriminating case throughout this file: the old
arithmetic and the new derivation differ there (29 vs 28) while AGREEING on
35 (29 both ways), which is why the defect survived every 35-validator day.

Hermetic: no DB, no network, no signing.
"""
from __future__ import annotations

import os
import re
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import amendment_threshold as at  # noqa: E402
import amendments_network_votes as anv  # noqa: E402


# ── 1. the derivation itself, at the validator counts that matter ────────

@pytest.mark.parametrize("validations,line,needed", [
    (34, 27, 28),    # THE discriminating case: old code published 29
    (33, 26, 27),    # 2026-12-23 shape (31 of 33 heard)
    (35, 28, 29),    # today's UNL -- old and new agree, which hid the bug
    (1,   1,  1),    # rippled switches to `>=`; a bare +1 demands 2 of 1
])
def test_bar_is_derived_from_validations_heard(validations, line, needed):
    derived = at.eighty_percent_line(validations)
    assert derived == line
    assert at.votes_needed(derived, validations) == needed


def test_thirty_four_is_where_old_and_new_visibly_differ():
    """Guards the discriminating case as a property, not a constant.

    Feeding the STORED (pinned-to-35) threshold into votes_needed reproduces
    the bug one layer down -- it returns 29. Re-deriving the line from the 34
    validations actually heard returns 28. This asserts the two disagree, so
    the test cannot silently pass if someone reverts to the stored value.
    """
    stored_pinned_threshold = 28          # what the upstream recorded for /34
    wrong = at.votes_needed(stored_pinned_threshold, 34)
    right = at.votes_needed(at.eighty_percent_line(34), 34)
    assert wrong == 29
    assert right == 28
    assert wrong != right


# ── 2. the live network-vote parser (was `needed: thr_num + 1`) ──────────

def _vhs_payload(threshold: str, yes: int, consensus: str) -> dict:
    """A minimal VHS response for one in-flight amendment."""
    return {
        "amendments": [{
            "id": "7300E10109D19BF1E87ACE63D3A79CD4ED6B9851C37D93ED94DE9BD41CF56835",
            "name": "fixCleanup3_5_0",
            "threshold": threshold,
            "consensus": consensus,
            "voted": {"validators": [
                {"unl": anv.UNL_KEY} for _ in range(yes)
            ]},
        }]
    }


def test_parser_derives_needed_for_a_34_validation_day():
    """28 of 34 is a PASS, so the bar it publishes must be 28, not 29."""
    out = anv._parse_amendments(
        _vhs_payload("28/34", yes=28, consensus="82.35%"),
        "https://example.invalid/amendments", "2026-12-17T20:28:50Z")
    entry = out["7300E10109D19BF1E87ACE63D3A79CD4ED6B9851C37D93ED94DE9BD41CF56835"]
    assert entry["validations"] == 34
    # The raw line the upstream reported is still carried, unchanged.
    assert entry["threshold"] == 28
    # ...but the BAR is derived, and on /34 that is 28 -- the old
    # `thr_num + 1` published 29 here.
    assert entry["needed"] == 28
    assert entry["count"] == 28


def test_parser_still_agrees_with_the_old_arithmetic_on_35():
    """The 35-validator path must not move; that is why this went unnoticed."""
    out = anv._parse_amendments(
        _vhs_payload("28/35", yes=33, consensus="94.29%"),
        "https://example.invalid/amendments", "2026-12-24T00:00:00Z")
    entry = next(iter(out.values()))
    assert entry["validations"] == 35
    assert entry["needed"] == 29


# ── 3. the majority-history surface (/amendments + dated permalinks) ─────

def test_app_helper_ignores_the_stored_threshold_and_uses_validations():
    """app._amendment_votes_needed must NOT trust the stored line.

    Passing (28, 34) -- the exact shape of the 2026-12-17 row -- has to come
    back 28. A wrapper that forwarded the stored 28 to votes_needed would
    return 29 and keep the bug.
    """
    import app
    assert app._amendment_votes_needed(28, 34) == 28
    assert app._amendment_votes_needed(28, 35) == 29
    # Unknown validations => no bar at all, never a guess. Every row written
    # before unl_validations existed is this case.
    assert app._amendment_votes_needed(28, None) is None
    assert app._amendment_votes_needed(None, None) is None


def test_walker_vote_lookup_returns_validations_too():
    """_vote_at must hand back (votes, threshold, validations) from ONE row.

    Reading the validations from a different tally row would let the pair
    describe two different roll calls, and the derived bar would then be wrong
    with nothing on the page able to reveal it.
    """
    sys.path.insert(0, os.path.join(_REPO, "scripts"))
    import amendment_majority_walker as w

    class _Cur:
        def execute(self, sql, params=None):
            assert "unl_validations" in sql, (
                "the walker must select unl_validations from the SAME tally "
                "row as unl_threshold")

        def fetchone(self):
            return (28, 28, 34)

    assert w._vote_at(_Cur(), "DEADBEEF") == (28, 28, 34)


# ── 4. no surface may publish `threshold + 1` again ──────────────────────

_BANNED = re.compile(r"(unl_threshold|threshold|thr_num)\s*\+\s*1")


@pytest.mark.parametrize("relpath", [
    "templates/amendments.html",
    "templates/amendments_permalink.html",
    "amendments_network_votes.py",
])
def test_no_surface_computes_the_bar_as_threshold_plus_one(relpath):
    """Bans the arithmetic, on the surfaces that actually render the bar.

    Comment lines are stripped first: this file and the fixed modules both
    EXPLAIN the removed pattern in prose, and a bare substring scan would
    fail on its own documentation -- the count-your-own-matches trap.
    """
    path = os.path.join(_REPO, relpath)
    raw = open(path, encoding="utf-8").read()
    # Strip Jinja {# ... #} and Python # comments before scanning.
    stripped = re.sub(r"\{#.*?#\}", "", raw, flags=re.S)
    stripped = "\n".join(
        ln.split("#")[0] if relpath.endswith(".py") else ln
        for ln in stripped.splitlines()
        if not ln.lstrip().startswith("#"))
    hit = _BANNED.search(stripped)
    assert hit is None, f"{relpath}: bar computed as threshold+1 -> {hit.group(0)!r}"
