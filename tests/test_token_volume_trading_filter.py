"""/token and /tokens must count TRADES, and the daily bars must sum to the
heading above them.

Three independent bugs made the RLUSD page incoherent (2026-12-06):

1. **No path_type filter.** `xrpl_stream.py`'s own contract says downstream
   readers must filter `path_type IN ('AMM','CLOB','MIXED')` to exclude
   non-trading rows (DIRECT transfers, AMM_LP ops). No reader did, so DIRECT
   was 99.8% of RLUSD's advertised "XRP volume" -- 3.26B XRP against a pool
   holding 2.08M, i.e. ~1,500x the whole pool in a week.

2. **Per-hour overwrite.** `token_volume` is uniquely keyed on
   (currency, issuer, hour_bucket, path_type), but the bars were built with a
   dict comprehension keyed on hour_bucket alone, so each path_type silently
   replaced the previous. 7 bars summed to 13,769 under a heading of 680,300,
   and Tue 12-01 rendered as an 835-trade dip when it was the second-busiest
   day of the week at 116,186.

3. **Window off-by-one.** `hour_bucket >= now_hour - 168` spans 169 buckets
   while the bars span 168, so the heading counted an hour the bars excluded
   and the sums could never match even with (2) fixed.

Hermetic: pure functions and source scans. No DB, no network.
"""

from __future__ import annotations

import os
import re

import db

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FILTER_SQL = "path_type IN ('AMM', 'CLOB', 'MIXED')"


def _db_src():
    with open(os.path.join(REPO, "db.py"), encoding="utf-8") as fh:
        return fh.read()


def _func_src(name):
    src = _db_src()
    start = src.index(f"def {name}(")
    nxt = src.find("\ndef ", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


# ------------------------------------------------- (2) per-hour overwrite

def test_duplicate_hours_are_summed_not_overwritten():
    """The exact regression: several path_type rows in ONE hour."""
    rows = [(100, 10, 1.0), (100, 20, 2.0), (100, 5, 0.5)]
    by_hour, vol = db.aggregate_hourly_rows(rows)
    assert by_hour == {100: 35}, by_hour
    assert abs(vol[100] - 3.5) < 1e-9


def test_last_wins_would_have_been_wrong():
    """Pin the magnitude of the old bug so nobody 'simplifies' it back."""
    rows = [(1, 625178, 0.0), (1, 21032, 0.0), (1, 19772, 0.0),
            (1, 10768, 0.0), (1, 271, 0.0)]
    by_hour, _ = db.aggregate_hourly_rows(rows)
    assert by_hour[1] == 677021
    # A dict comprehension keyed on the hour alone keeps only the final row.
    assert {b: c for (b, c, _v) in rows}[1] == 271


def test_distinct_hours_are_kept_separate():
    by_hour, _ = db.aggregate_hourly_rows([(1, 5, 0.0), (2, 7, 0.0)])
    assert by_hour == {1: 5, 2: 7}


def test_none_values_are_tolerated():
    by_hour, vol = db.aggregate_hourly_rows([(1, None, None), (1, 3, 1.5)])
    assert by_hour == {1: 3} and abs(vol[1] - 1.5) < 1e-9


def test_empty_rows_give_empty_maps():
    assert db.aggregate_hourly_rows([]) == ({}, {})


# ------------------------------------- the headline: bars sum to the heading

def test_bar_sum_equals_heading_over_the_same_window():
    """THE invariant. Build 168 hours of traffic, then assert the 7 bars sum
    to exactly the total the heading reports for the same hours."""
    now_hour = 500_000
    rows = []
    expected_total = 0
    for i in range(168):
        hour = now_hour - 167 + i
        # Three path_type rows per hour, as production has.
        for trades in (3, 5, 7):
            rows.append((hour, trades, float(trades)))
            expected_total += trades
    by_hour, vol_by_hour = db.aggregate_hourly_rows(rows)
    bars, vols, _labels = db.daily_bars_from_hours(by_hour, vol_by_hour, now_hour)
    assert len(bars) == 7
    assert sum(bars) == expected_total, (sum(bars), expected_total)
    assert abs(sum(vols) - float(expected_total)) < 1e-6


def test_bars_cover_exactly_168_distinct_hours():
    now_hour = 500_000
    _t, _v, labels = db.daily_bars_from_hours({}, {}, now_hour)
    # bar[6] must end at now_hour, bar[0] must start at now_hour-167
    assert labels[-1] == now_hour
    first_start = now_hour - 7 * 24 + 1
    assert first_start == now_hour - 167
    assert labels[0] == first_start + 23


def test_an_hour_outside_the_window_is_not_counted():
    now_hour = 500_000
    rows = [(now_hour - 168, 999, 9.0)]          # one hour too old
    by_hour, vol = db.aggregate_hourly_rows(rows)
    bars, _v, _l = db.daily_bars_from_hours(by_hour, vol, now_hour)
    assert sum(bars) == 0, bars


def test_empty_days_stay_visible_as_zero_bars():
    """Charlie's 2026-09-20 ruling: an empty day renders as a labelled zero."""
    now_hour = 500_000
    by_hour, vol = db.aggregate_hourly_rows([(now_hour, 4, 1.0)])
    bars, _v, labels = db.daily_bars_from_hours(by_hour, vol, now_hour)
    assert len(bars) == 7 and len(labels) == 7
    assert bars[:6] == [0, 0, 0, 0, 0, 0] and bars[6] == 4


# ------------------------------------------- (3) window alignment off-by-one

def test_seven_day_cutoff_matches_the_bar_window():
    """`hour_bucket >= cutoff_7d` must span exactly the 168 bar hours."""
    src = _func_src("read_token_history")
    assert "cutoff_7d = now_hour - 24 * 7 + 1" in src, (
        "cutoff_7d must be now_hour-167 so the heading covers the same 168 "
        "hours as the bars; without the +1 it spans 169 and the sums cannot "
        "match"
    )
    assert "cutoff_24h = now_hour - 24 + 1" in src


def test_sparkline_cutoff_deliberately_has_no_plus_one():
    """It indexes cutoff_spark+1+i, so +1 here would run past now_hour."""
    src = _func_src("read_token_history")
    assert "cutoff_spark = now_hour - spark_hours\n" in src


# --------------------------------------------- (1) the path_type filter

def test_trading_path_types_are_the_documented_three():
    assert db.TRADING_PATH_TYPES == ("AMM", "CLOB", "MIXED")


def test_trade_reporting_readers_all_filter_path_type():
    for name in ("read_token_history",
                 "read_token_volume_aggregates",
                 "read_token_warning_aggregates",
                 "read_token_warnings_recent"):
        src = _func_src(name)
        assert "path_type IN ('AMM', 'CLOB', 'MIXED')" in src, (
            f"{name} reports trades/volume but does not filter path_type, so "
            "DIRECT transfers and AMM_LP ops are counted as trades"
        )


def test_every_token_volume_read_in_history_is_filtered():
    """All five reads inside read_token_history, not just some."""
    src = _func_src("read_token_history")
    reads = src.count("FROM token_volume")
    filters = src.count("path_type IN ('AMM', 'CLOB', 'MIXED')")
    assert reads >= 4, reads
    assert filters >= reads, (
        f"{reads} reads of token_volume but only {filters} path_type filters"
    )


def test_freshness_and_enumeration_readers_are_NOT_filtered():
    """Deliberate exclusions -- filtering these would be a regression.

    bucket_stats/max_bucket drive the 'how fresh is the data' label: an hour
    carrying only DIRECT rows is still an hour in which the watcher was alive,
    so filtering would report the feed as staler than it is. volume_issuers is
    a walker's input cohort; filtering would silently drop issuers whose only
    activity is transfers.
    """
    for name in ("read_token_volume_bucket_stats",
                 "read_max_token_bucket",
                 "read_token_volume_issuers"):
        src = _func_src(name)
        assert "path_type IN" not in src, (
            f"{name} is a freshness/enumeration reader and must stay "
            "unfiltered -- see the note in this test"
        )


# ------------------------------------------------- honest KPI labels

def _token_html_no_comments():
    with open(os.path.join(REPO, "templates", "token.html"), encoding="utf-8") as fh:
        html = fh.read()
    # Strip Jinja comments: the comments documenting these very changes quote
    # the OLD wording, so a raw scan matches its own prose.
    return re.sub(r"\{#.*?#\}", "", html, flags=re.S)


def test_all_time_label_states_its_real_start_date():
    """The trading filter excludes 21,332,209 pre-2026-08-02 rows (path_type
    NULL, untaggable), so the figure is neither 'all time' nor 'since watcher
    start'. The label must state the date it actually begins."""
    html = _token_html_no_comments()
    assert "Trades \u00b7 since 2026-08-02" in html
    assert "when trade tagging began" in html


def test_retired_all_time_wording_is_gone():
    """Both retired strings must be absent, or two surfaces claim different
    things about the same number."""
    html = _token_html_no_comments()
    assert "Trades \u00b7 all time" not in html
    assert "since watcher start" not in html


def test_24h_sub_names_the_venues_counted():
    """'on-ledger token events' was true only while DIRECT transfers and
    AMM_LP ops were counted. After the filter it overclaims."""
    html = _token_html_no_comments()
    assert "AMM, order book and mixed routes" in html
    assert "on-ledger token events" not in html


# ------------------------------------------------- pools-table label fix

def test_pools_table_labels_the_non_xrp_reserve_with_this_page_token():
    """The RLUSD/XRP row rendered 'XRP + XRP'. The second figure is the
    non-XRP reserve, i.e. this page's own token."""
    with open(os.path.join(REPO, "templates", "token.html"), encoding="utf-8") as fh:
        html = fh.read()
    # Strip Jinja comments FIRST. The comment documenting this very fix
    # contains the string `p.other_display` to explain what it replaced, so a
    # raw scan matches its own prose and fails on correct markup.
    html = re.sub(r"\{#.*?#\}", "", html, flags=re.S)
    idx = html.index("p.reserves.other_amount|float")
    region = html[idx:idx + 400]
    assert "data.display" in region, (
        "the non-XRP reserve must be labelled with this page's token"
    )
    # The partner label must no longer label that amount.
    after_amount = region.split("}}", 1)[1][:300]
    assert "p.other_display" not in after_amount, (
        "p.other_display names the pool PARTNER; on an XRP-paired pool that "
        "is 'XRP', which is what produced 'XRP + XRP'"
    )
    # Guard the guard: the scan must still be looking at real markup.
    assert "<span>" in region, region[:120]
