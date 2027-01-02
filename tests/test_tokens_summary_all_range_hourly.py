"""aggregates_all is refreshed hourly, not every 300s (Charlie, 2027-01-02 fix (b)).

The load-bearing test here is
test_absent_column_is_left_alone_not_blanked. Skipping a column is only safe
because write_tokens_summary treats an ABSENT key as "keep". Under the previous
`values.get(c)` an omission hashed as None, compared unequal to the stored hash,
entered `changed`, and would have written SQL NULL -- blanking the all-time
column that /tokens serves. If that ever regresses, this walker silently
destroys the figure it exists to publish.
"""

import importlib.util
import json
import sys
import types

import pytest

REPO = __file__.rsplit("/tests/", 1)[0]


def _load_walker():
    spec = importlib.util.spec_from_file_location(
        "tsw_under_test", f"{REPO}/scripts/tokens_summary_walker.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


tsw = _load_walker()


# ---------------------------------------------------------------- the gate

def test_interval_is_one_hour_not_the_tick_cadence():
    assert tsw.ALL_RANGE_MIN_INTERVAL_S == 3600
    assert tsw.CADENCE_SECONDS == 300
    assert tsw.ALL_RANGE_MIN_INTERVAL_S > tsw.CADENCE_SECONDS, (
        "the whole point of (b) is that the all-time range refreshes far less "
        "often than the tick")


def test_forced_always_computes():
    due, reason = tsw.all_range_due({"aggregates_all": "h"}, force=True)
    assert due and reason == "forced"


def test_never_computed_always_computes():
    """No stored hash => the column has never been populated. Must compute, or
    the fresh-row INSERT path would seed a NULL all-time column."""
    due, reason = tsw.all_range_due({}, force=False)
    assert due and reason == "never-computed"
    due, _ = tsw.all_range_due({"aggregates_24h": "h"}, force=False)
    assert due, "a hash for a DIFFERENT column must not satisfy the gate"


def test_recent_compute_is_skipped(monkeypatch):
    monkeypatch.setattr(tsw, "_all_range_last_computed", lambda: 1_000_000.0)
    due, reason = tsw.all_range_due({"aggregates_all": "h"}, force=False,
                                    now=1_000_010.0)
    assert not due and "skip" in reason


def test_stale_compute_is_due(monkeypatch):
    monkeypatch.setattr(tsw, "_all_range_last_computed", lambda: 1_000_000.0)
    due, reason = tsw.all_range_due({"aggregates_all": "h"}, force=False,
                                    now=1_000_000.0 + 3600)
    assert due and reason.startswith("due")


def test_unreadable_state_fails_towards_doing_the_work(monkeypatch):
    """A missing/corrupt state file must mean 'compute', never 'serve stale'."""
    monkeypatch.setattr(tsw, "_STATE_PATH", "/nonexistent/dir/nope.json")
    assert tsw._all_range_last_computed() == 0.0
    due, _ = tsw.all_range_due({"aggregates_all": "h"}, force=False)
    assert due


# ------------------------------------------------- absent != blank (db.py)

def _fake_db(monkeypatch, exists=True):
    """Import db.py with pg_connect stubbed, capturing executed SQL."""
    sys.path.insert(0, REPO)
    import db as db_mod

    calls = []

    class _Cur:
        def execute(self, sql, params=None):
            calls.append((" ".join(sql.split()), params))

        def fetchone(self):
            return (1,) if exists else None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(db_mod, "pg_connect", lambda *a, **k: _Conn())
    return db_mod, calls


def test_absent_column_is_left_alone_not_blanked(monkeypatch):
    """THE REGRESSION TEST. Omitting aggregates_all must not write it."""
    db_mod, calls = _fake_db(monkeypatch, exists=True)

    prior = {c: "unchanged-hash" for c in db_mod.TOKENS_SUMMARY_COLUMNS}
    values = {"aggregates_24h": [{"a": 1}]}          # aggregates_all ABSENT

    changed = db_mod.write_tokens_summary(values, prior_hashes=prior)

    assert "aggregates_all" not in changed, (
        "absent must mean KEEP; writing it would blank the published column")
    update = " ".join(s for s, _ in calls if s.startswith("UPDATE"))
    assert "aggregates_all =" not in update, f"all-time column touched: {update}"

    # and the carried-forward hash must still be the prior one
    for sql, params in calls:
        if "col_hashes" in sql and params:
            stored = json.loads(params[-1])
            assert stored["aggregates_all"] == "unchanged-hash"
            break
    else:
        pytest.fail("col_hashes was never written")


def test_explicit_none_still_clears(monkeypatch):
    """Absent means keep; an explicit None must still be able to clear."""
    db_mod, calls = _fake_db(monkeypatch, exists=True)
    prior = {c: "unchanged-hash" for c in db_mod.TOKENS_SUMMARY_COLUMNS}
    changed = db_mod.write_tokens_summary({"aggregates_all": None}, prior_hashes=prior)
    assert "aggregates_all" in changed


def test_supplied_column_still_written(monkeypatch):
    db_mod, calls = _fake_db(monkeypatch, exists=True)
    prior = {c: "unchanged-hash" for c in db_mod.TOKENS_SUMMARY_COLUMNS}
    changed = db_mod.write_tokens_summary(
        {"aggregates_24h": [{"new": True}]}, prior_hashes=prior)
    assert changed == ["aggregates_24h"]


def test_fresh_row_inserts_only_supplied_columns(monkeypatch):
    """On a fresh row only supplied columns can be inserted; the walker's
    never-computed guard is what guarantees all-time is among them."""
    db_mod, calls = _fake_db(monkeypatch, exists=False)
    changed = db_mod.write_tokens_summary({"aggregates_24h": [1]}, prior_hashes={})
    assert changed == ["aggregates_24h"]
    insert = " ".join(s for s, _ in calls if s.startswith("INSERT"))
    assert "aggregates_all" not in insert
