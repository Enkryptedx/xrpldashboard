"""/cold-storage "Latest movement" box.

2027-01-01: the page answered "how much is locked" but not "what just
happened" -- the question a reader actually arrives with. The facts were all
present already, spread across four sections and a calendar.

THE PROPERTY THAT MATTERS MOST is Eastern-first dating PER EVENT. The monthly
tranche closes at 00:00 UTC on the 1st, which is the PREVIOUS EVENING in ET.
December's release is "7:00 PM ET Nov 30" while its re-escrow is "Dec 1" --
two different ET dates inside one unlock_month. A single month-level date
would be wrong for one of the two legs, which is the bug Charlie caught in the
first draft of this copy.

Pure-function tests plus a render: no DB, no network, no real clock.
"""

import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import escrow_unlock_history as h  # noqa: E402

UTC = dt.timezone.utc
NAMES = {
    "r9UUEXn3cx2seufBkDa8F86usfjWM6HiYp": {"name": "Ripple Escrow #02"},
    "rB3WNZc45gxzW31zxfXdkx8HusAhoqscPn": {"name": "Ripple Escrow #03"},
}


def _row(tx_type, xrp, close_utc, owner="r9UUEXn3cx2seufBkDa8F86usfjWM6HiYp"):
    return {
        "tx_hash": f"{tx_type}{xrp}{close_utc.isoformat()}",
        "tx_type": tx_type,
        "ledger_index": 109_000_000,
        "close_time": close_utc,
        "unlock_month": dt.datetime(close_utc.year, close_utc.month, 1),
        "denom": "XRP",
        "amount_drops": int(xrp * 1_000_000),
        "amount_json": None,
        "escrow_owner": owner,
        "escrow_destination": owner,
        "submitter": "rN3fS7uuyw1v7P3eVMUxH5VrbQu3m2npLk",
        "tx_result": "tesSUCCESS",
        "source": "own-node",
        "observed_at": close_utc,
    }


# --------------------------------------------------------------------------
# Eastern-first dating, per event
# --------------------------------------------------------------------------

def test_release_at_midnight_utc_dates_to_the_previous_et_evening():
    """The bug Charlie caught: 00:00 UTC Dec 1 is 7:00 PM ET Nov 30."""
    rows = [_row("EscrowFinish", 1_000_000_000, dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC))]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["released"]["et_day"] == "Nov 30"
    assert lm["released"]["et_time"] == "7:00 PM"
    assert lm["released"]["utc_stamp"] == "2026-12-01 00:00 UTC"


def test_two_legs_of_one_month_carry_their_own_et_dates():
    """Release and re-escrow must not share a month-level date."""
    rows = [
        _row("EscrowCreate", 700_000_000, dt.datetime(2026, 12, 1, 18, 55, tzinfo=UTC)),
        _row("EscrowFinish", 1_000_000_000, dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["released"]["et_day"] == "Nov 30"
    assert lm["re_escrowed"]["et_day"] == "Dec 1"
    assert lm["released"]["et_day"] != lm["re_escrowed"]["et_day"]


# --------------------------------------------------------------------------
# Collapse vs range
# --------------------------------------------------------------------------

def test_same_timestamp_events_collapse_to_one_stamp():
    t = dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    rows = [_row("EscrowFinish", n, t) for n in (300_000_000, 400_000_000,
                                                 100_000_000, 200_000_000)]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["released"]["count"] == 4
    assert lm["released"]["xrp"] == 1_000_000_000
    assert lm["released"]["et_time"] == "7:00 PM"
    assert lm["released"]["et_time_from"] is None
    assert lm["released"]["et_time_to"] is None


def test_multi_time_RELEASE_leg_renders_as_a_range_not_none():
    """The 2027-01-01 bug. Every range test here originally targeted the
    re-escrow leg, so a multi-time RELEASE leg was never covered -- and the
    in-progress template branch printed only `et_time`, which is None the
    moment releases span more than one ET minute. On the day the tranche
    finished across 06:50 and 08:02 the box rendered "at None ET".

    Reproduces that day's real shape: 500M at 06:50:32, then 200M and 300M
    eleven seconds apart at 08:02.
    """
    rows = [
        _row("EscrowFinish", 500_000_000, dt.datetime(2027, 1, 1, 11, 50, 32, tzinfo=UTC)),
        _row("EscrowFinish", 200_000_000, dt.datetime(2027, 1, 1, 13, 2, 31, tzinfo=UTC),
             owner="rB3WNZc45gxzW31zxfXdkx8HusAhoqscPn"),
        _row("EscrowFinish", 300_000_000, dt.datetime(2027, 1, 1, 13, 2, 42, tzinfo=UTC),
             owner="rB3WNZc45gxzW31zxfXdkx8HusAhoqscPn"),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    rel = lm["released"]
    assert rel["xrp"] == 1_000_000_000 and rel["count"] == 3
    assert rel["et_time"] is None, "multi-time leg must not claim a single stamp"
    assert rel["et_time_from"] == "6:50 AM"
    assert rel["et_time_to"] == "8:02 AM"
    assert rel["utc_span"] == "11:50\u201313:02 UTC"


def test_single_time_leg_has_no_utc_span():
    """utc_span exists only for ranges; a single stamp must not grow one."""
    rows = [_row("EscrowFinish", 500_000_000,
                 dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC))]
    rel = h.build_latest_movement(rows, names=NAMES)["released"]
    assert rel["et_time"] == "6:50 AM"
    assert rel["utc_span"] is None


def test_in_progress_branch_never_prints_none():
    """Template-level guard: the word None must not reach the reader."""
    p = open(os.path.join(HERE, "templates",
                          "_cold_storage_latest_movement.html"),
             encoding="utf-8").read()
    start = p.index('data-lm-inprogress="1"')
    branch = p[start:p.index("</span>", start)]
    assert "et_time_from" in branch, (
        "in-progress branch needs the range fallback; without it a multi-time "
        "release renders 'at None ET'"
    )
    assert "utc_span" in branch, "range case needs the UTC span, not one endpoint"


def test_spread_events_render_as_a_range():
    rows = [
        _row("EscrowCreate", 400_000_000, dt.datetime(2026, 12, 1, 18, 52, tzinfo=UTC)),
        _row("EscrowCreate", 300_000_000, dt.datetime(2026, 12, 1, 18, 55, tzinfo=UTC)),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["re_escrowed"]["et_time"] is None
    assert lm["re_escrowed"]["et_time_from"] == "1:52 PM"
    assert lm["re_escrowed"]["et_time_to"] == "1:55 PM"


# --------------------------------------------------------------------------
# The two copy shapes
# --------------------------------------------------------------------------

def test_month_in_progress_has_no_net():
    """Releases but no re-escrow yet -> in-progress shape, net withheld."""
    rows = [_row("EscrowFinish", 500_000_000, dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC))]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["month_complete"] is False
    assert lm["re_escrowed"] is None
    assert lm["net_xrp"] is None
    assert lm["released"]["owner_name"] == "Ripple Escrow #02"
    assert lm["released"]["et_day"] == "Jan 1"
    assert lm["released"]["et_time"] == "6:50 AM"


def test_complete_month_computes_net_rather_than_typing_it():
    rows = [
        _row("EscrowFinish", 1_000_000_000, dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)),
        _row("EscrowCreate", 700_000_000, dt.datetime(2026, 12, 1, 18, 52, tzinfo=UTC)),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["month_complete"] is True
    assert lm["net_xrp"] == 300_000_000
    assert lm["net_xrp"] == lm["released"]["xrp"] - lm["re_escrowed"]["xrp"]


def test_only_the_newest_month_is_summarised():
    rows = [
        _row("EscrowFinish", 500_000_000, dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC)),
        _row("EscrowFinish", 1_000_000_000, dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["month"] == "2027-01"
    assert lm["released"]["xrp"] == 500_000_000


# --------------------------------------------------------------------------
# Owner name: resolved, or omitted -- never a raw r-address
# --------------------------------------------------------------------------

def test_unknown_owner_yields_none_not_a_raw_address():
    rows = [_row("EscrowFinish", 500_000_000,
                 dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC), owner="rUnknownAddr123")]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["released"]["owner_name"] is None


def test_mixed_owners_yield_no_single_name():
    t = dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC)
    rows = [
        _row("EscrowFinish", 200_000_000, t, owner="r9UUEXn3cx2seufBkDa8F86usfjWM6HiYp"),
        _row("EscrowFinish", 300_000_000, t, owner="rB3WNZc45gxzW31zxfXdkx8HusAhoqscPn"),
    ]
    lm = h.build_latest_movement(rows, names=NAMES)
    assert lm["released"]["owner_name"] is None


# --------------------------------------------------------------------------
# Always renders
# --------------------------------------------------------------------------

def test_no_rows_reports_has_data_false_without_raising():
    lm = h.build_latest_movement([], names=NAMES)
    assert lm["has_data"] is False
    assert lm["released"] is None and lm["net_xrp"] is None


def test_build_history_carries_latest_movement():
    rows = [_row("EscrowFinish", 500_000_000, dt.datetime(2027, 1, 1, 11, 50, tzinfo=UTC))]
    out = h.build_history(rows)
    assert "latest_movement" in out
    assert out["latest_movement"]["has_data"] is True


# --------------------------------------------------------------------------
# Template: tile demotion + single anchor link
# --------------------------------------------------------------------------

def test_source_tile_demoted_and_link_not_duplicated():
    src = open(os.path.join(HERE, "templates", "cold_storage.html"),
               encoding="utf-8").read()
    partial = open(os.path.join(HERE, "templates",
                               "_cold_storage_latest_movement.html"),
                   encoding="utf-8").read()
    # The link MOVED into the box, so the parent must now carry zero and the
    # partial exactly one -- one link on the assembled screen. Asserting the
    # parent alone was the first version of this test and it was wrong: it
    # demanded 1 from a file the link had deliberately left.
    assert src.count('href="#monthly-release-history"') == 0, (
        "the release-history link belongs in the Latest movement box now"
    )
    assert partial.count('href="#monthly-release-history"') == 1, (
        "two links to one anchor on the same screen read as a rendering bug"
    )
    assert 'id="monthly-release-history"' in src, "anchor target must stay here"
    assert "See what was actually released each month" not in src
    assert 'data-kpi-provenance="1"' in src
    assert src.count('<div class="l">{{ _(\'Source\') }}</div>') == 0, (
        "Source is provenance, not a KPI; as a 5th tile it orphaned in the "
        "repeat(4, 1fr) grid"
    )
    assert '{% include "_cold_storage_latest_movement.html" %}' in src


def test_partial_never_hides_itself():
    """Charlie 2027-01-01: always show the box; a quiet month is an answer."""
    p = open(os.path.join(HERE, "templates", "_cold_storage_latest_movement.html"),
             encoding="utf-8").read()
    assert 'data-lm-empty="1"' in p, "empty state must be explicit, not blank"
    assert "this morning" not in p.lower(), "absolute dates only, no relative phrasing"
