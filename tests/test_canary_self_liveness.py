"""A canary that reports findings has not failed; it has done its job.

The freshness canary's own walker_health row is judged by the generic
staleness rule, which reads last_success_at. The failure branch left
last_success_at untouched, so ANY finding froze this canary's own liveness
clock. Once the frozen clock passed its own 2h ceiling, the canary's own
staleness became a finding -- which kept fail_count >= 1, which kept
last_success_at frozen. A closed loop with no exit, regardless of how healthy
the rest of the fleet became.

Observed on 2026-11-28 (UTC ticks, hourly and ON TIME throughout -- the
schedule was never the problem):

    21:56:58  105 fresh, 0 stale  rc=0  -> advanced
    22:56:59  105 fresh, 1 stale  rc=1  -> frozen (declare:token_facts_writer)
    23:57:01  105 fresh, 1 stale  rc=1  -> frozen (ITSELF, 2.0h vs 2.0h)
    00:57:02  105 fresh, 1 stale  rc=1  -> frozen (ITSELF, 3.0h vs 2.0h)

One unrelated finding seeded it; within two ticks the only finding left WAS
the canary's own staleness.

Same mistake as disk_alert_canary's wrapper withholding its stamp on a
finding, one layer up. There the canary could never prove it was alive; here
it could not prove it after the first finding.

The two axes these tests pin apart:

    findings_count / consecutive_failures / last_run_ok -> what it FOUND (pages)
    last_success_at                                     -> that it RAN (liveness)

And the property that keeps the liveness signal honest: a run that CRASHES
never reaches the write at all, so a genuinely dead canary still goes stale.
Without that, this fix would just be a lie that always says "alive".

RETIRED EXPECTATIONS, 2026-12-02: the canary no longer hand-rolls its own
UPSERT -- it calls db.write_walker_health_start/_end(alive=True), so it also
gains walker_runs history. Every PROPERTY below is unchanged and still
asserted; only the SQL TEXT moved, because the statement now comes from the
shared writer ("last_success_at = now()" rather than
"last_success_at = EXCLUDED.last_success_at", and lowercase true/false).
These tests therefore drive the REAL db.write_walker_health_end with only its
retry/runs helpers stubbed, so they stay end-to-end over the actual SQL
instead of trusting that the writer was merely called.
"""

import datetime as dt

import pytest

import dockvault_mirror_freshness_canary as C


class Cur:
    """Records executed SQL and params."""

    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return (0,)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Conn:
    def __init__(self, cur):
        self._cur = cur
        self.commits = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _run_write(monkeypatch, fail_count, failures=None, writer_raises=False):
    """Drive C._write_walker_health over the REAL shared writer.

    Only _writer_execute_with_retry (so no DB is touched) and the walker_runs
    helpers are stubbed -- the SQL under assertion is the statement
    db.write_walker_health_end really builds.
    """
    import db as real_db

    cur = Cur()

    def _capture(category, do_write):
        if writer_raises:
            raise RuntimeError("canary died mid-write")
        do_write(Conn(cur))

    monkeypatch.setattr(real_db, "pg_available", lambda: True, raising=True)
    monkeypatch.setattr(real_db, "_writer_execute_with_retry", _capture,
                        raising=True)
    monkeypatch.setattr(real_db, "_walker_runs_finish",
                        lambda *a, **k: None, raising=True)
    monkeypatch.setattr(real_db, "_walker_runs_sweep_if_due",
                        lambda *a, **k: None, raising=True)
    failures = failures if failures is not None else (
        [{"label": "some_other_job", "reason": "stale", "age_seconds": 99}]
        if fail_count else []
    )
    C._write_walker_health(ok_count=105, fail_count=fail_count,
                           failures=failures,
                           all_results=[{"label": "x", "age_seconds": 1}])
    return cur


# ── the fix: findings still refresh liveness ─────────────────────────

def test_a_run_with_findings_still_refreshes_its_own_liveness(monkeypatch):
    """THE regression. A finding must not freeze the canary's own clock."""
    cur = _run_write(monkeypatch, fail_count=1)
    assert cur.calls, "no SQL executed"
    sql, params = cur.calls[-1]
    assert "INSERT INTO walker_health" in sql, sql
    assert "last_success_at" in sql, (
        "the failure branch must write last_success_at as a LIVENESS signal; "
        "withholding it is what created the self-sustaining loop"
    )
    assert "last_success_at = now()" in sql, sql
    assert "last_run_ok = false" in sql, sql


def test_a_clean_run_still_refreshes_liveness(monkeypatch):
    """The zero-finding path must keep working unchanged."""
    cur = _run_write(monkeypatch, fail_count=0)
    sql, _ = cur.calls[-1]
    assert "last_success_at = now()" in sql, sql


def test_findings_still_travel_on_the_findings_axis(monkeypatch):
    """Paging must be untouched: findings_count carries the count, failures
    still increment, last_run_ok is still FALSE. If this fix had quietly
    turned a finding into a success, the L1 pager would go blind."""
    cur = _run_write(monkeypatch, fail_count=3)
    sql, params = cur.calls[-1]
    assert "last_run_ok = false" in sql, sql
    assert "consecutive_failures = walker_health.consecutive_failures + 1" in sql, sql
    assert "findings_count = EXCLUDED.findings_count" in sql, sql
    assert "last_failure_at = now()" in sql, sql
    assert 3 in list(params), f"fail_count must reach the params: {params}"


def test_clean_run_resets_failures_and_findings(monkeypatch):
    cur = _run_write(monkeypatch, fail_count=0)
    sql, params = cur.calls[-1]
    assert "consecutive_failures = 0" in sql, sql
    assert "last_run_ok = true" in sql, sql
    # findings_count now travels as a bound param rather than a SQL literal
    assert "findings_count = EXCLUDED.findings_count" in sql, sql
    assert 0 in list(params), f"a clean run must bind 0 findings: {params}"


# ── the honesty guard: a crash must NOT refresh liveness ─────────────

def test_a_run_that_crashes_does_not_refresh_liveness(monkeypatch):
    """A canary that dies before completing must still go stale.

    Without this, advancing last_success_at on findings would make the signal
    meaningless -- it would always say "alive". The write happens only at the
    END of a completed run, so a crash on the way there leaves the clock
    frozen, which is exactly what we want to page on.
    """
    # Simulated by the shared writer raising mid-write. Before the 2026-12-02
    # reroute this patched pg_connect; that would now pass for the WRONG
    # reason (the stub simply lacking the new method), which is no proof.
    cur = _run_write(monkeypatch, fail_count=1, writer_raises=True)
    # _write_walker_health swallows its own exceptions by design (a DB blip
    # must not kill the check), so the proof is that NO SQL ran.
    assert cur.calls == [], "a crashed run must not write a liveness stamp"


def test_no_write_at_all_when_pg_unavailable(monkeypatch):
    """Same property via the other early exit."""
    import db as real_db

    cur = Cur()
    monkeypatch.setattr(real_db, "pg_available", lambda: False, raising=True)
    monkeypatch.setattr(real_db, "_writer_execute_with_retry",
                        lambda c, do: do(Conn(cur)), raising=True)
    C._write_walker_health(105, 1, [], [])
    assert cur.calls == []


def test_main_still_returns_nonzero_on_findings():
    """rc must keep reflecting findings. The wrapper and the pager both rely
    on it; this fix changes liveness bookkeeping, not the exit contract."""
    src = open(C.__file__, encoding="utf-8").read()
    assert "return 0 if fail_count == 0 else 1" in src, (
        "main() must still exit non-zero when there are findings"
    )
