"""hours_active: what each /tokens aggregate counts, and why.

THE BUG: token_volume is keyed (hour_bucket, currency, issuer, path_type), so
a token trading through several path types in ONE hour has one row per path
type for that hour. COUNT(*) counted each as another "active hour", inflating
hours_active by up to 5x (AMM / AMM_LP / CLOB / DIRECT / MIXED), worst on the
busiest tokens. RLUSD rendered ~14,420 "h active" against 4,840 real distinct
hours -- 1.6 years on a table whose whole history is ~4,900 hours.

#215 fixed it with COUNT(DISTINCT hour_bucket) in the GROUP BY over all ~28.5k
groups. #218 REVERTED that: on the walker's pooled connection it cost 7.66s
against a 25s statement_timeout and died during the 22:00 pg_backup window,
freezing the precomputed tokens_summary row /tokens renders from.

RE-LANDED 2026-12-02 as rank-then-count. The ranking uses SUM(trade_count),
which the path_type duplication does not affect, so the top-N selection is
unchanged; the exact COUNT(DISTINCT hour_bucket) then runs as a correlated
subquery for AT MOST `limit` groups, each a prefix lookup on
token_volume_path_uniq_idx. Measured on the pooled path, range=all:

    COUNT(DISTINCT) over all groups (#215)   7.66s
    two-level pre-aggregate                  3.58s  (14.46s at 4x concurrency)
    rank-then-count (shipped)                1.22s  ( 4.02s at 4x concurrency)
    COUNT(*) (the wrong one it replaces)     1.15s

Equivalence was proven in ONE REPEATABLE READ snapshot across all 28,569
(currency, issuer) groups: 0 hours mismatches, 0 trades mismatches, 0 groups
on one side only; and identical top-N for 24h/50, 7d/50, all/50, all/500.
A cross-transaction comparison proves nothing -- the walker writes
token_volume continuously, so `trades` drifts between two queries seconds
apart.

Both readers now count distinct hours, and these tests pin that:

    read_token_volume_aggregates   rank-then-count   correct, cheap
    read_token_warning_aggregates  COUNT(DISTINCT)   correct (24h, ~10k rows)

The performance invariant matters as much as the correctness one: if the
LIMIT ever stops bounding the distinct count, this becomes #215 again.
"""

import re

import pytest

import db


def _sql_params_of(fn):
    """Capture the SQL and bound params a reader would execute, no database."""
    seen = {}

    class Cur:
        def execute(self, sql, params=None):
            seen["sql"] = " ".join(str(sql).split())
            seen["params"] = list(params) if params is not None else []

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
    return seen["sql"], seen.get("params", [])


def _sql_of(fn):
    return _sql_params_of(fn)[0]


VOLUME = [
    ("read_token_volume_aggregates", lambda: db.read_token_volume_aggregates()),
    ("read_token_volume_aggregates(168)",
     lambda: db.read_token_volume_aggregates(hours_back=168)),
]


# ── the fix, pinned ────────────────────────────────────

@pytest.mark.parametrize("name,call", VOLUME, ids=[r[0] for r in VOLUME])
def test_volume_aggregates_counts_distinct_hours(name, call):
    """Replaces test_volume_aggregates_uses_fast_count_star, which pinned the
    #218 revert. COUNT(*) AS hours_active is the 5x over-count."""
    sql = _sql_of(call)
    # The alias belongs to the correlated subquery, not to the COUNT itself,
    # so these are two separate facts -- asserting adjacency would pin #215's
    # exact SQL shape and reject any other correct plan.
    assert re.search(r'COUNT\s*\(\s*DISTINCT\s+(?:\w+\.)?hour_bucket\s*\)',
                     sql, re.I), sql
    assert re.search(r'\)\s*AS\s+hours_active', sql, re.I), sql
    assert not re.search(r'COUNT\s*\(\s*\*\s*\)\s*AS\s+hours_active', sql, re.I), (
        "COUNT(*) counts one row per path_type per hour: " + sql)


@pytest.mark.parametrize("name,call", VOLUME, ids=[r[0] for r in VOLUME])
def test_distinct_count_is_bounded_by_the_limit(name, call):
    """THE PERFORMANCE INVARIANT. #215 ran COUNT(DISTINCT) across all ~28.5k
    groups (7.66s, died in the backup window). This query must rank first and
    count distinct hours only for the ranked rows, so the LIMIT placeholder
    has to appear BEFORE the correlated subquery."""
    sql = _sql_of(call)
    assert re.search(r'WITH\s+ranked\s+AS', sql, re.I), sql
    limit_at = sql.upper().index("LIMIT %S")
    distinct_at = sql.upper().index("COUNT(DISTINCT")
    assert limit_at < distinct_at, (
        "the LIMIT must bound the ranking, else every group gets a distinct "
        "count and this is #215 again: " + sql)


@pytest.mark.parametrize("name,call", VOLUME, ids=[r[0] for r in VOLUME])
def test_ranking_has_a_deterministic_tiebreaker(name, call):
    """Ties on trades are common in the tail; without a tiebreaker the top-N
    set is unstable and "identical rows" is untestable."""
    sql = _sql_of(call)
    assert re.search(r'ORDER\s+BY\s+trades\s+DESC\s*,\s*currency\s*,\s*issuer',
                     sql, re.I), sql


def test_windowed_call_filters_the_distinct_count_too():
    """If the correlated subquery omits the cutoff, a 7d call reports hours
    from ALL of history while its trades cover 7 days."""
    sql, params = _sql_params_of(
        lambda: db.read_token_volume_aggregates(hours_back=168, limit=50))
    assert sql.count("hour_bucket >= %s") == 2, sql
    assert re.search(r'AND\s+tv\.hour_bucket\s*>=\s*%s', sql, re.I), sql
    assert len(params) == 3, params
    assert params[0] == params[2], ("both arms must use the SAME cutoff", params)
    assert params[1] == 50, params


def test_all_range_binds_only_the_limit():
    sql, params = _sql_params_of(
        lambda: db.read_token_volume_aggregates(hours_back=None, limit=50))
    assert "hour_bucket >= %s" not in sql, sql
    assert params == [50], params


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

def test_hours_active_should_not_exceed_window_length():
    """Was skipped under the #218 revert; un-skipped 2026-12-02 now that a
    cheaper equivalent is proven across all 28,569 groups in one snapshot."""
    sql = _sql_of(lambda: db.read_token_volume_aggregates(hours_back=168))
    assert re.search(r'COUNT\s*\(\s*DISTINCT\s+(?:\w+\.)?hour_bucket\s*\)',
                     sql, re.I), sql
    assert re.search(r'\)\s*AS\s+hours_active', sql, re.I), sql


def test_the_overcount_arithmetic_is_understood():
    """Pure arithmetic, no DB: documents the mechanism the fix removes."""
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
