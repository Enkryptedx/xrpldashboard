"""An ENABLED amendment leaves 'The vote race' and stops being counted by it.

Found live on 2026-12-31. fixCleanup3_5_0 activated at 3:33:51 PM ET and for
the rest of the afternoon it was still listed in "The vote race" with a vote
bar, and still counted by the "being voted on" tile (which read 8). Its name
was not even tappable, because the race links a name only when the amendment
is in `state.in_flight`, and the ledger drops it from Majorities at
activation.

Both halves came from one omission. `roll_call_card` deliberately KEEPS an
enabled amendment as a row (`status='enabled'`, `"enabled": True`) so that its
own roll-call card can read "enabled" rather than a meaningless vote state --
that is correct and is not what changed. The race block in
templates/amendments.html then consumed `roll_call.rows` UNFILTERED for both
`race_total` and its loop.

The 2026-12-15 tile/race reconciliation is also correct and must stay: the
tile and the list derive from the same inputs so they cannot disagree. The
missing piece was a MEMBERSHIP rule -- an enabled amendment is already
represented by "Just went LIVE" and the "live on mainnet" tile, so it belongs
in neither the count nor the race.

These assertions are at the template layer because the fix is in the
template: `roll_call_card` still returns the enabled row on purpose, so a
builder-level test would (correctly) see no change at all.
"""
import re

import pytest


def _row(h, name, yes, enabled=False, unrecognized=False, status="short"):
    return {
        "hash": h, "name": name, "yes_round": yes, "yes_carried": yes,
        "needed": 25, "short_by": max(0, 25 - yes),
        "status": "enabled" if enabled else status,
        "passes": False, "prev_passes": False,
        "enabled": enabled, "unrecognized": unrecognized,
        "best_possible": yes + 5, "needed_full": 29, "not_heard": 5,
        "count_state": "short", "ledger_holding": None,
    }


def _roll_call(rows, seen=30, unl_size=35):
    thr = (unl_size * 80) // 100
    return {
        "unl_full": unl_size, "threshold_full": thr, "needed_full": thr + 1,
        "rows": rows, "unl_size": unl_size, "seen": seen,
        "trusted_available": unl_size, "threshold": thr, "needed": thr + 1,
        "not_heard": unl_size - seen, "needed_heard": (seen * 80) // 100 + 1,
        "voting_ledger": 109018367, "flag_ledger": 109018368,
        "next_voting_ledger": 109018623, "next_eta_min": 10,
        "next_overdue": False, "seconds_per_ledger": 3.86, "any_reset": False,
        "stale": False, "observed_utc": "2026-12-31 20:44:50 UTC",
        "observed_et": "3:44:50 PM ET", "observed_iso": "2026-12-31T20:44:50Z",
        "age_min": 2, "rounds_recorded": 60,
        "first_round_iso": "2026-09-26T11:44:53Z", "unl_sequence": 1,
        "source": "own-node", "flag_counter": None,
    }


def _render(rows, in_flight=None):
    import app
    from flask import render_template
    if in_flight is None:
        in_flight = [{"hash": "AAA111", "name": "Alpha"},
                     {"hash": "BBB222", "name": "Beta"}]
    state = {
        "ok": True, "enabled_count": 98, "in_flight_count": len(in_flight),
        "ledger_index": 109018388, "recognized_enabled": [],
        "unrecognized_enabled": [], "unrecognized_enabled_count": 0,
        "in_flight": in_flight, "superseded": [], "majorities": [],
        "network_votes_source": {}, "in_development": [],
        "upstream_obsolete": [],
    }
    with app.app.test_request_context("/amendments"):
        return render_template(
            "amendments.html", state=state, majority_history=[],
            page_sourcing="sovereign", roll_call=_roll_call(rows),
            flag_counter=None, cite=None, node_version="3.5.0",
            cache_ttl_seconds=300)


def _tile(html):
    k = html.find('class="stats stats-linked"')
    assert k != -1, "tile block missing"
    region = html[k:html.find("stats-ledger-line", k)]
    m = re.search(r'href="#vote-race">\s*<div class="num">(\d+)</div>', region)
    assert m, region[:400]
    return int(m.group(1))


# The live shape: two amendments still voting, one that just activated.
LIVE_ROWS = [
    _row("AAA111", "Alpha", 20),
    _row("BBB222", "Beta", 15),
    _row("CCC333", "fixCleanup3_5_0", 34, enabled=True),
]


def test_enabled_amendment_is_not_listed_in_the_race():
    html = _render(LIVE_ROWS)
    assert 'data-race-card="CCC333"' not in html, (
        "an enabled amendment is still drawn a vote bar in the race")
    assert 'data-race-card="AAA111"' in html
    assert 'data-race-card="BBB222"' in html


def test_enabled_amendment_is_not_counted_by_the_being_voted_on_tile():
    """The live defect: the tile read 8 with one of the 8 already enabled."""
    html = _render(LIVE_ROWS)
    assert _tile(html) == 2, "the tile is still counting an enabled amendment"


def test_tile_still_equals_the_number_of_race_cards():
    """The 2026-12-15 reconciliation is preserved, not traded away."""
    html = _render(LIVE_ROWS)
    assert _tile(html) == html.count('data-race-card="') == 2


def test_an_untallied_in_flight_amendment_is_still_counted_and_listed():
    """Filtering enabled rows must not disturb the untallied half."""
    rows = [_row("AAA111", "Alpha", 20),
            _row("CCC333", "fixCleanup3_5_0", 34, enabled=True)]
    html = _render(rows, in_flight=[{"hash": "AAA111", "name": "Alpha"},
                                    {"hash": "ZZZ999", "name": "Zeta"}])
    assert _tile(html) == html.count('data-race-card="') == 2
    assert 'data-race-card="ZZZ999"' in html
    assert 'data-race-card="CCC333"' not in html


def test_the_unnamed_note_still_works_and_excludes_enabled_rows():
    """`race_unnamed` explains the tile, so it reads the same filtered list."""
    rows = [_row("AAA111", "Alpha", 20),
            _row("7300E101", "7300E101", 8, unrecognized=True),
            _row("7300E102", "7300E102", 9, enabled=True, unrecognized=True)]
    html = _render(rows, in_flight=[{"hash": "AAA111", "name": "Alpha"}])
    assert 'data-race-unnamed="1"' in html, "the note stopped counting"
    assert "includes 1 amendment our node cannot name yet" in html
    assert _tile(html) == html.count('data-race-card="') == 2


def test_the_note_disappears_when_the_only_unnamed_row_is_enabled():
    rows = [_row("AAA111", "Alpha", 20),
            _row("7300E102", "7300E102", 9, enabled=True, unrecognized=True)]
    html = _render(rows)
    assert "data-race-unnamed" not in html
    assert "cannot name yet" not in html


def test_nothing_changes_when_no_row_is_enabled():
    rows = [_row("AAA111", "Alpha", 20), _row("BBB222", "Beta", 15)]
    html = _render(rows)
    assert _tile(html) == html.count('data-race-card="') == 2
    assert 'data-race-card="AAA111"' in html


def test_the_race_reads_one_filtered_list_not_roll_call_rows():
    """Source guard: the loop and the count must share the filtered list, or
    they can drift apart again the next time one of them is edited."""
    with open("templates/amendments.html", encoding="utf-8") as fh:
        src = fh.read()
    assert "rejectattr('enabled')" in src, "the membership rule is gone"
    k = src.find("{% set race_rows =")
    assert k != -1, "the race loop's row list was renamed"
    line = src[k:src.find("%}", k)]
    assert "_rc_live" in line, f"the race loop is back on an unfiltered list: {line}"
    assert "roll_call.rows" not in line, line
