"""write_walker_health_end(alive=True): liveness without claiming success.

last_success_at is what l1_pager's walker_stale reads (row age >
max(cadence*3, 24h)). For a canary whose JOB is to report findings, ok=False
on every run would freeze that column and page for a walker that is running
perfectly -- a loop that sustains itself. alive=True advances it on any run
that COMPLETED, while leaving consecutive_failures and findings_count alone
so paging on the findings axis is unchanged.

A run that CRASHES never reaches write_walker_health_end at all, so a
genuinely dead walker still goes stale. That is the property that makes the
signal worth having, and it is why alive defaults to False.
"""

import time

import pytest

import db
import dockvault_mirror_freshness_canary as canary


class _Cur:
    def __init__(self, sink):
        self._sink = sink

    def execute(self, sql, params=None):
        self._sink.append((" ".join(str(sql).split()), list(params or [])))

    def __enter__(self):
        return self

    def __exit__(self, *x):
        return False


class _Conn:
    def __init__(self, sink):
        self._sink = sink

    def cursor(self):
        return _Cur(self._sink)


@pytest.fixture
def sql(monkeypatch):
    """Capture the statement write_walker_health_end would run."""
    sink = []
    monkeypatch.setattr(db, "_writer_execute_with_retry",
                        lambda cat, do: do(_Conn(sink)), raising=True)
    monkeypatch.setattr(db, "_walker_runs_finish",
                        lambda *a, **k: None, raising=True)
    monkeypatch.setattr(db, "_walker_runs_sweep_if_due",
                        lambda *a, **k: None, raising=True)
    return sink


def _only(sink):
    assert len(sink) == 1, sink
    return sink[0][0]


# -- the flag itself --------------------------------------------------

def test_plain_failure_does_not_advance_last_success(sql):
    """DEFAULT. A real failure must not touch last_success_at, or the column
    would lie to walker_stale."""
    db.write_walker_health_end("w", ok=False, message="boom")
    assert "last_success_at" not in _only(sql)


def test_alive_failure_advances_last_success(sql):
    db.write_walker_health_end("w", ok=False, message="3 findings", alive=True)
    s = _only(sql)
    assert "last_success_at" in s
    assert "last_success_at = now()" in s, s


def test_alive_does_not_weaken_the_findings_axis(sql):
    """consecutive_failures still increments and findings_count is still
    written -- alive changes liveness only, never paging."""
    db.write_walker_health_end("w", ok=False, message="3 findings",
                               findings_count=3, alive=True)
    s = _only(sql)
    assert "consecutive_failures = walker_health.consecutive_failures + 1" in s
    assert "findings_count = EXCLUDED.findings_count" in s
    assert sql[0][1] == ["w", "3 findings", 3], sql[0][1]


def test_ok_runs_are_unaffected_by_alive(sql):
    db.write_walker_health_end("w", ok=True, message="clean", alive=True)
    s = _only(sql)
    assert "last_success_at = now()" in s
    assert "consecutive_failures = 0" in s


def test_alive_still_requires_a_non_blank_message():
    """The 2026-09-21 ruling is not weakened by alive."""
    with pytest.raises(ValueError):
        db.write_walker_health_end("w", ok=False, message="  ", alive=True)


# -- the canary is routed through the shared writers ------------------

def test_canary_end_write_passes_alive_true(monkeypatch):
    seen = {}
    monkeypatch.setattr(db, "pg_available", lambda: True, raising=True)
    monkeypatch.setattr(db, "write_walker_health_end",
                        lambda name, **kw: seen.update({"name": name, **kw}),
                        raising=True)
    failures = [{"label": "x", "reason": "stale", "age_seconds": 99}]
    canary._write_walker_health(2, 1, failures,
                                failures + [{"label": "y", "age_seconds": 1}])
    assert seen["name"] == canary.WALKER_NAME
    assert seen["alive"] is True
    assert seen["ok"] is False
    assert seen["findings_count"] == 1
    assert seen["message"], "a failure needs a non-blank message"


def test_canary_clean_run_reports_ok(monkeypatch):
    seen = {}
    monkeypatch.setattr(db, "pg_available", lambda: True, raising=True)
    monkeypatch.setattr(db, "write_walker_health_end",
                        lambda name, **kw: seen.update(kw), raising=True)
    canary._write_walker_health(3, 0, [], [{"label": "y", "age_seconds": 1}])
    assert seen["ok"] is True
    assert seen["findings_count"] == 0
    assert seen["alive"] is True


def test_canary_declares_its_cadence_at_start(monkeypatch):
    """Without a declared cadence the canary's own generic staleness rule
    would flag its row UNDECLARED-CADENCE."""
    seen = {}
    monkeypatch.setattr(db, "pg_available", lambda: True, raising=True)
    monkeypatch.setattr(db, "write_walker_health_start",
                        lambda name, cadence_seconds=None: seen.update(
                            {"name": name, "cadence": cadence_seconds}),
                        raising=True)
    monkeypatch.setattr(canary, "JOBS", (), raising=True)
    monkeypatch.setattr(canary, "MIRROR_TREES", (), raising=True)
    monkeypatch.setattr(canary, "GIT_MIRRORS", (), raising=True)
    monkeypatch.setattr(canary, "check_walker_declarations",
                        lambda: [], raising=True)
    monkeypatch.setattr(canary, "_write_walker_health",
                        lambda *a, **k: None, raising=True)
    assert canary.main() == 0
    assert seen == {"name": canary.WALKER_NAME, "cadence": 3600}


# -- and walker_stale stays quiet -------------------------------------

def _is_stale(res):
    return res["is_stale"] if isinstance(res, dict) else res.is_stale


def test_a_findings_run_keeps_walker_stale_quiet():
    """The whole point: findings advance last_success_at, so the generic
    staleness rule reads the row as fresh."""
    # epoch seconds: the params are *_ts, not datetimes
    now = time.time()
    res = db.compute_walker_staleness(
        canary.CADENCE_SECONDS, now, now,
        walker_name=canary.WALKER_NAME)
    assert _is_stale(res) is False


def test_a_frozen_last_success_would_have_paged():
    """Guard-the-guard: the same row goes stale once last_success_at stops
    advancing, which is what alive=True prevents."""
    now = time.time()
    old = now - (canary.CADENCE_SECONDS * 3 + 600)
    res = db.compute_walker_staleness(
        canary.CADENCE_SECONDS, old, now,
        walker_name=canary.WALKER_NAME)
    assert _is_stale(res) is True
