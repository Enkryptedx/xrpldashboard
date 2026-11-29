"""hours_active: what each /tokens aggregate counts, and why they differ.

ORIGINAL BUG (#215 fixed it): token_volume is keyed
(hour_bucket, currency, issuer, path_type), so a token trading through several
path types in ONE hour has one row per path type for that hour. COUNT(*)
counts each as another "active hour", inflating hours_active by up to 5x
(AMM / AMM_LP / CLOB / DIRECT / MIXED), worst on the busiest tokens.

REVERTED 2026-11-29. Correctness in read_token_volume_aggregates cost more
than it bought:

    COUNT(DISTINCT hour_bucket)   9.55s  (5.70s warm)
    COUNT(*)                      0.73s

1.17M buffer READS over 2.1M rows / 28,055 groups -- I/O-bound.
statement_timeout is 25s, and tokens_summary_walker's whole tick ran 11.6s
before #215 and 17.9s after, leaving ~7s of headroom. It began timing out
intermittently at 21:37 ET and continuously through the 22:00-22:34 pg_backup
window, freezing the precomputed tokens_summary row that /tokens renders
from. Stale trade data for every visitor is worse than a cosmetically wrong
hour count for a few, so the fast-and-wrong query is back.

So the two readers now DISAGREE, deliberately:

    read_token_volume_aggregates   COUNT(*)                     fast, WRONG
    read_token_warning_aggregates  COUNT(DISTINCT hour_bucket)  correct

The warnings query is a fixed 24h window (~10k rows), nowhere near the
timeout, so there is no reason to make it wrong too.

These tests now pin that exact split, so neither half moves by accident:
the revert cannot be silently undone, the warnings query cannot silently
regress, and the over-count is recorded rather than forgotten.
"""

import re

import pytest

import db


def _sql_of(fn):
    """Capture the SQL a reader would execute, without a database."""
    seen = {}

    class Cur:
        def execute(self, sql, params=None):
            seen["sql"] = " ".join(str(sql).split())

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, *x):
            return False

    class Conn:
        def cursor(self):
            return Cur()

        def __enter__(self):
            return self

        def __exit__(self, *x):
            return False

    orig = db.pg_connect
    db.pg_connect = lambda *x, **y: Conn()
    try:
        fn()
    finally:
        db.pg_connect = orig
    return seen["sql"]


VOLUME = [
    ("read_token_volume_aggregates", lambda: db.read_token_volume_aggregates()),
    ("read_token_volume_aggregates(168)",
     lambda: db.read_token_volume_aggregates(hours_back=168)),
]


# ── the revert, pinned ──────────────────────────────────────────────

@pytest.mark.parametrize("name,call", VOLUME, ids=[r[0] for r in VOLUME])
def test_volume_aggregates_uses_fast_count_star(name, call):
    """Pins the REVERT. Not an endorsement -- see the module docstring. If
    someone re-lands COUNT(DISTINCT) here without a cheaper plan, the walker
    starts timing out again and /tokens freezes at the next backup."""
    sql = _sql_of(call)
    assert re.search(r'COUNT\s*\(\s*\*\s*\)\s*AS\s+hours_active', sql, re.I), sql
    assert not re.search(r'COUNT\s*\(\s*DISTINCT', sql, re.I), (
        "COUNT(DISTINCT hour_bucket) here took 9.55s against a 25s "
        "statement_timeout on a 17.9s tick; prove a cheaper equivalent first: "
        + sql
    )


@pytest.mark.parametrize("name,call", VOLUME, ids=[r[0] for r in VOLUME])
def test_trade_count_is_still_summed(name, call):
    """Unaffected by the revert and must stay correct: a token's trades really
    are the total across venues."""
    sql = _sql_of(call)
    assert re.search(r'SUM\s*\(\s*trade_count\s*\)', sql, re.I), sql
    assert not re.search(r'SUM\s*\(\s*DISTINCT', sql, re.I), sql


# ── the warnings query keeps the correct count ──────────────────────

def test_warning_aggregates_still_counts_distinct_hours():
    """24h window, ~10k rows, no timeout pressure -- so it stays correct.
    This is the half of #215 that survives."""
    sql = _sql_of(lambda: db.read_token_warning_aggregates())
    assert re.search(
        r'COUNT\s*\(\s*DISTINCT\s+(?:\w+\.)?hour_bucket\s*\)\s*AS\s+hours_active',
        sql, re.I), sql


# ── the known defect, recorded ──────────────────────────────────────

@pytest.mark.skip(reason=(
    "KNOWN DEFECT, accepted 2026-11-29: hours_active from "
    "read_token_volume_aggregates over-counts by up to 5x because COUNT(*) "
    "counts one row per path_type per hour. Measured live: 302,592 "
    "(currency, issuer, hour) groups have >1 path_type row; RLUSD renders "
    "~14,420 'h active' against 4,840 real distinct hours, i.e. 1.6 years on "
    "a table whose whole history is ~4,900 hours. Reverted because the "
    "correct query (9.55s) exceeded the 25s statement_timeout budget on a "
    "17.9s walker tick and froze /tokens. Un-skip when a cheaper equivalent "
    "is proven across all 28,055 groups in one snapshot, or an index "
    "supports the distinct count."))
def test_hours_active_should_not_exceed_window_length():
    """The property the shipped query violates, kept executable so re-landing
    the fix is a one-line un-skip rather than an archaeology exercise."""
    sql = _sql_of(lambda: db.read_token_volume_aggregates(hours_back=168))
    assert re.search(
        r'COUNT\s*\(\s*DISTINCT\s+hour_bucket\s*\)\s*AS\s+hours_active',
        sql, re.I), sql


def test_the_overcount_arithmetic_is_understood():
    """Pure arithmetic, no DB: documents the mechanism that makes the shipped
    number wrong, and stays green under the revert."""
    rows = [
        (496048, 3, "AMM"), (496048, 1, "AMM_LP"), (496048, 7, "CLOB"),
        (496048, 2, "DIRECT"), (496048, 4, "MIXED"),
        (496049, 5, "CLOB"), (496049, 6, None),
    ]
    counted_rows = len(rows)                      # what COUNT(*) returns
    real_hours = len({r[0] for r in rows})        # what COUNT(DISTINCT) returns
    assert (counted_rows, real_hours) == (7, 2)
    assert counted_rows > real_hours, "this is the defect, by construction"
    assert sum(r[1] for r in rows) == 28, "trade totals are unaffected"
