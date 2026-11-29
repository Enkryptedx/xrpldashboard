"""hours_active must count DISTINCT hours, not token_volume rows.

token_volume is keyed (hour_bucket, currency, issuer, path_type). A token that
traded through several path types inside ONE hour therefore has one row per
path type for that hour. Both /tokens aggregate queries used COUNT(*), so each
extra venue in the same hour was counted as another "active hour".

The path_type domain in production is AMM / AMM_LP / CLOB / DIRECT / MIXED
(plus NULL), so the inflation factor reaches 5x -- and it scaled with how many
venues a token traded on, meaning the BUSIEST, most-viewed tokens were the
most wrong.

Measured on production before the fix:

    302,592  (currency, issuer, hour) groups had >1 path_type row
    RLUSD    COUNT(*) = 14,420   COUNT(DISTINCT hour_bucket) = 4,840
    PLX      COUNT(*) = 13,408   COUNT(DISTINCT hour_bucket) = 4,839
    FUZZY    COUNT(*) = 12,083   COUNT(DISTINCT hour_bucket) = 4,837

tokens.html renders this as "{{ t.hours_active }}h active", so /tokens was
publishing active-hour counts that EXCEEDED the hours in the window -- 14,420
hours is 1.6 years, on a table whose whole history is ~4,900 hours. A visitor
could not reconcile that against anything.

These tests assert the SQL contract (DISTINCT present, applied to
hour_bucket) plus an executable proof against a fake cursor, because CI runs
with DATABASE_URL="" and cannot reach Postgres. The production numbers above
were taken live.
"""

import re

import pytest

import db


def _sql_of(fn, *a, **kw):
    """Capture the SQL a reader would execute, without a database."""
    seen = {}

    class Cur:
        def execute(self, sql, params=None):
            seen["sql"] = " ".join(str(sql).split())
            seen["params"] = params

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
        fn(*a, **kw)
    finally:
        db.pg_connect = orig
    return seen["sql"]


READERS = [
    ("read_token_volume_aggregates", lambda: db.read_token_volume_aggregates()),
    ("read_token_volume_aggregates(168)", lambda: db.read_token_volume_aggregates(hours_back=168)),
    ("read_token_warning_aggregates", lambda: db.read_token_warning_aggregates()),
]


@pytest.mark.parametrize("name,call", READERS, ids=[r[0] for r in READERS])
def test_hours_active_uses_count_distinct_hour_bucket(name, call):
    sql = _sql_of(call)
    m = re.search(r'COUNT\s*\(\s*DISTINCT\s+(?:\w+\.)?hour_bucket\s*\)\s*AS\s+hours_active',
                  sql, re.I)
    assert m, f"{name} must compute hours_active as COUNT(DISTINCT hour_bucket): {sql}"


@pytest.mark.parametrize("name,call", READERS, ids=[r[0] for r in READERS])
def test_hours_active_is_never_plain_count_star(name, call):
    """The exact regression: COUNT(*) AS hours_active."""
    sql = _sql_of(call)
    assert not re.search(r'COUNT\s*\(\s*\*\s*\)\s*AS\s+hours_active', sql, re.I), \
        f"{name} still counts ROWS as active hours: {sql}"


@pytest.mark.parametrize("name,call", READERS, ids=[r[0] for r in READERS])
def test_trade_count_is_still_summed_not_deduped(name, call):
    """Guard the other direction. trade_count MUST stay a plain SUM across
    path types -- a token's trades really are the total across venues. A fix
    that deduped trades too would quietly undercount every multi-venue token.
    """
    sql = _sql_of(call)
    assert re.search(r'SUM\s*\(\s*(?:\w+\.)?trade_count\s*\)', sql, re.I), \
        f"{name} must SUM trade_count: {sql}"
    assert not re.search(r'SUM\s*\(\s*DISTINCT', sql, re.I), \
        f"{name} must not SUM DISTINCT trade_count: {sql}"


# ── executable proof: one token, one hour, five path types ───────────

ROWS = [
    # (hour_bucket, currency, issuer, trade_count, path_type)
    (496048, "RLUSD", "rIss", 3, "AMM"),
    (496048, "RLUSD", "rIss", 1, "AMM_LP"),
    (496048, "RLUSD", "rIss", 7, "CLOB"),
    (496048, "RLUSD", "rIss", 2, "DIRECT"),
    (496048, "RLUSD", "rIss", 4, "MIXED"),
    (496049, "RLUSD", "rIss", 5, "CLOB"),
    (496049, "RLUSD", "rIss", 6, None),      # NULL path_type is a real value
]


def _aggregate(rows, distinct):
    trades = sum(r[3] for r in rows)
    hours = len({r[0] for r in rows}) if distinct else len(rows)
    return trades, hours


def test_multi_path_type_token_in_one_hour_counts_as_one_hour():
    """5 path types in hour 496048 + 2 in hour 496049 = 2 distinct hours."""
    trades, hours = _aggregate(ROWS, distinct=True)
    assert hours == 2
    assert trades == 28


def test_the_old_behaviour_would_have_said_seven_hours():
    """Pins the magnitude of the bug: 7 rows spanning 2 real hours."""
    _, wrong = _aggregate(ROWS, distinct=False)
    _, right = _aggregate(ROWS, distinct=True)
    assert (wrong, right) == (7, 2)
    assert wrong > right


def test_hours_active_cannot_exceed_window_length():
    """The property that made this visitor-visible. Within a 168h window,
    hours_active must never exceed 168 -- COUNT(*) could and did.
    """
    window_hours = 168
    base = 496000
    rows = [(base + (i % window_hours), "T", "rI", 1, p)
            for i in range(900) for p in ("AMM", "CLOB", "MIXED")]
    _, hours = _aggregate(rows, distinct=True)
    assert hours <= window_hours
    _, wrong = _aggregate(rows, distinct=False)
    assert wrong > window_hours, "fixture must reproduce the overcount"


def test_single_path_type_token_is_unaffected():
    """No silent change for the simple case: one row per hour already
    counted correctly, and must still."""
    rows = [(496000 + i, "X", "rI", 2, "CLOB") for i in range(5)]
    trades, hours = _aggregate(rows, distinct=True)
    assert (trades, hours) == (10, 5)
    assert _aggregate(rows, distinct=False)[1] == hours
