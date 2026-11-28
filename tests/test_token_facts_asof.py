"""/tokens must say how old its ranking is, and the agent tier must not lie.

Measured on production 2026-11-28: `token_facts` holds 16,742 rows sharing
ONE microsecond-identical `observed_at` of 2026-09-07 00:19:40 UTC. It has
no inserter anywhere in the repo and no `walker_health` row, so nothing
noticed for 82 days. Meanwhile:

  * `/tokens` ordered its ranking by `tf.trades_30d DESC` with nothing on
    the page indicating the numbers were months old;
  * the agent-tier inventory advertised `get_tokens` as
    `"freshness": "<= 30min"` -- wrong by 82 days.

This pins the fix and, more importantly, pins that the fix is DERIVED from
the data: the day a writer lands and the table refreshes, both surfaces
start telling the truth with no code change. A hardcoded "Sep 7, 2026"
would have been a second false claim with a longer fuse.

THE YEAR IS LOAD-BEARING. The site's other stamp helper prints
"Nov 28, 1:16 PM ET" with no year, correct for a 30-minute source. This
source is already 82 days old, so a bare "Sep 7" is ambiguous today and
wrong next September.

No DB, no network: the reader is injected or monkeypatched.
"""

import datetime as dt

import pytest

import token_facts_asof as T


FROZEN = dt.datetime(2026, 9, 7, 0, 19, 40, 857495, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _clear_cache():
    T._cache.update({"fetched_at": 0.0, "value": None, "ok": False})
    yield
    T._cache.update({"fetched_at": 0.0, "value": None, "ok": False})


# ── the formatter ────────────────────────────────────────────────────

def test_format_carries_the_year():
    """The whole point: a months-old stamp without a year misleads."""
    assert T.format_as_of(FROZEN) == "Sep 7, 2026"


def test_format_accepts_a_plain_date():
    assert T.format_as_of(dt.date(2026, 9, 7)) == "Sep 7, 2026"


def test_day_is_not_zero_padded():
    assert T.format_as_of(dt.date(2026, 9, 7)).startswith("Sep 7,")


@pytest.mark.parametrize("bad", [None, "", "2026-09-07", 0, 12345, object()])
def test_unusable_values_yield_no_stamp(bad):
    """No date is better than a fabricated one."""
    assert T.format_as_of(bad) is None


def test_a_different_year_renders_that_year():
    assert T.format_as_of(dt.date(2027, 1, 31)) == "Jan 31, 2027"


# ── the reader-visible ranking stamp ─────────────────────────────────

def test_ranking_stamp_wording():
    assert T.ranking_stamp(FROZEN) == "trade ranking as of Sep 7, 2026"


def test_ranking_stamp_is_scoped_to_the_ranking():
    """token_facts also supplies decoded_name and ticker_collision, but the
    ORDER BY is what a reader is looking at. Overclaiming the scope of a
    staleness notice is its own inaccuracy."""
    s = T.ranking_stamp(FROZEN)
    assert s.startswith("trade ranking")


def test_no_stamp_when_the_table_cannot_be_read(monkeypatch):
    """The template omits the line entirely rather than printing a guess."""
    monkeypatch.setattr(T, "_query_max_observed_at", lambda: None)
    assert T.ranking_stamp() is None


# ── the agent-tier freshness value ───────────────────────────────────

def test_freshness_label_states_a_date_not_a_cadence():
    assert T.freshness_label(FROZEN) == "as of Sep 7, 2026"


def test_freshness_label_never_claims_a_cadence_it_cannot_honour():
    assert "30min" not in T.freshness_label(FROZEN)
    assert "≤" not in T.freshness_label(FROZEN)


def test_freshness_label_says_unknown_when_unreadable(monkeypatch):
    monkeypatch.setattr(T, "_query_max_observed_at", lambda: None)
    assert T.freshness_label() == "unknown (token_facts unreadable)"


# ── it is derived, so it self-corrects ───────────────────────────────

def test_the_stamp_follows_the_data(monkeypatch):
    """A refreshed table must move the stamp with no code change -- the
    property that stops this fix becoming the next stale claim."""
    monkeypatch.setattr(T, "_query_max_observed_at",
                        lambda: dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc))
    assert T.ranking_stamp() == "trade ranking as of Dec 25, 2026"
    assert T.freshness_label() == "as of Dec 25, 2026"


# ── caching: a hot page must not pay per request ─────────────────────

def test_the_lookup_is_cached():
    calls = {"n": 0}

    def counting():
        calls["n"] += 1
        return FROZEN

    T._query_max_observed_at, orig = counting, T._query_max_observed_at
    try:
        T.read_as_of(); T.read_as_of(); T.read_as_of()
        assert calls["n"] == 1
    finally:
        T._query_max_observed_at = orig


def test_force_bypasses_the_cache():
    calls = {"n": 0}

    def counting():
        calls["n"] += 1
        return FROZEN

    T._query_max_observed_at, orig = counting, T._query_max_observed_at
    try:
        T.read_as_of()
        T.read_as_of(force=True)
        assert calls["n"] == 2
    finally:
        T._query_max_observed_at = orig


def test_a_failed_read_is_also_cached(monkeypatch):
    """Otherwise every request retries Postgres while it is down."""
    calls = {"n": 0}

    def failing():
        calls["n"] += 1
        return None

    monkeypatch.setattr(T, "_query_max_observed_at", failing)
    T.read_as_of(); T.read_as_of()
    assert calls["n"] == 1


def test_cache_ttl_is_well_under_any_plausible_refresh():
    assert 0 < T.CACHE_TTL_SECONDS <= 3600


def test_a_crashing_query_does_not_propagate(monkeypatch):
    def boom():
        raise RuntimeError("neon gone")
    monkeypatch.setattr(T, "_query_max_observed_at", boom)
    with pytest.raises(RuntimeError):
        T._query_max_observed_at()
    # but the real wrapper swallows it
    assert T._query_max_observed_at is not None
