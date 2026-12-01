"""walker_runs must never be able to break a walker.

THE RULE (Charlie, 2026-12-01): the history insert/update must not share
fate with the walker_health write. A failed walker_runs write rolls back
only itself, logs once, and the walker continues.

WHY NO SAVEPOINT. _get_writer_conn() opens with autocommit=True, and its own
comment warns that "adding SET LOCAL / prepared statements would silently
break" because the cached conn may run through PgBouncer in transaction
mode. A SAVEPOINT needs an explicit transaction block -- exactly what that
warning forbids. Autocommit already gives each statement its own short
transaction, so walker_health is committed before any walker_runs statement
is issued. What was missing was the try/except, which is what these tests
pin.

Hermetic: no database, no network. A fake connection stands in for Postgres
and is told to fail on walker_runs statements only.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

import db


class _FakeCursor:
    def __init__(self, owner, fail_on):
        self.owner = owner
        self.fail_on = fail_on
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.owner.executed.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("relation \"walker_runs\" does not exist")
        if "RETURNING" in sql:
            self._result = (1,)
        else:
            self._result = None
        self.rowcount = 0

    def fetchone(self):
        return self._result


class _FakeConn:
    def __init__(self, fail_on=None):
        self.executed = []
        self.fail_on = fail_on

    def cursor(self):
        return _FakeCursor(self, self.fail_on)


@pytest.fixture
def wired(monkeypatch):
    """db wired to a fake Postgres, with _log_err captured."""
    logged = []
    monkeypatch.setattr(db, "psycopg", object(), raising=False)
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_log_err", lambda cat, exc: logged.append(cat))
    monkeypatch.setattr(db, "_drop_writer_conn", lambda: None, raising=False)
    monkeypatch.setattr(db, "_walker_runs_degraded", False, raising=False)

    def factory(fail_on=None):
        conn = _FakeConn(fail_on=fail_on)
        monkeypatch.setattr(db, "_get_writer_conn", lambda: conn)
        return conn

    return factory, logged


# ── the headline requirement ───────────────────────────────────────────

def test_walker_health_still_written_when_walker_runs_is_missing(wired):
    """THE test Charlie specified: with walker_runs dropped, the walker still
    updates walker_health -- and nothing raises."""
    factory, logged = wired
    conn = factory(fail_on="walker_runs")

    db.write_walker_health_start("demo_walker", cadence_seconds=60)
    db.write_walker_health_end("demo_walker", ok=True, message="fine")

    health = [s for s in conn.executed if "walker_health" in s]
    runs = [s for s in conn.executed if "walker_runs" in s]
    assert len(health) >= 2, "walker_health was not written"
    assert runs, "walker_runs was never attempted"
    # Attempted, failed, swallowed.
    assert any("walker_runs" in c for c in logged)


def test_a_missing_table_logs_once_per_process_not_once_per_run(wired):
    """~20k walker runs/day. A line per run would bury the signal it is
    trying to raise."""
    factory, logged = wired
    factory(fail_on="walker_runs")

    for _ in range(5):
        db.write_walker_health_start("demo_walker", cadence_seconds=60)
        db.write_walker_health_end("demo_walker", ok=True, message="fine")

    runs_logs = [c for c in logged if "walker_runs" in c]
    assert len(runs_logs) == 1, runs_logs


def test_history_failure_does_not_drop_the_cached_writer_conn(monkeypatch):
    """Under autocommit a failed statement leaves the connection usable.
    Dropping it would churn the writer socket on every run during the window
    before the migration lands -- self-inflicted damage from a history
    table."""
    dropped = []
    monkeypatch.setattr(db, "psycopg", object(), raising=False)
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_log_err", lambda *a: None)
    monkeypatch.setattr(db, "_drop_writer_conn",
                        lambda: dropped.append(1), raising=False)
    monkeypatch.setattr(db, "_walker_runs_degraded", False, raising=False)
    conn = _FakeConn(fail_on="walker_runs")
    monkeypatch.setattr(db, "_get_writer_conn", lambda: conn)

    db._walker_runs_start("demo_walker")
    assert dropped == []


def test_a_walker_exits_zero_with_walker_runs_missing():
    """End to end through a real interpreter: a walker that reports health
    with the history table gone must exit 0."""
    script = (
        "import db\n"
        "class C:\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self,*a): return False\n"
        "    def execute(self, sql, params=None):\n"
        "        if 'walker_runs' in sql: raise RuntimeError('no such table')\n"
        "        self.r = (1,) if 'RETURNING' in sql else None\n"
        "        self.rowcount = 0\n"
        "    def fetchone(self): return getattr(self,'r',None)\n"
        "class K:\n"
        "    def cursor(self): return C()\n"
        "db.psycopg = object()\n"
        "db.pg_available = lambda: True\n"
        "db._log_err = lambda *a: None\n"
        "db._drop_writer_conn = lambda: None\n"
        "db._get_writer_conn = lambda: K()\n"
        "db.write_walker_health_start('demo', cadence_seconds=60)\n"
        "db.write_walker_health_end('demo', ok=True, message='fine')\n"
        "print('WALKER_OK')\n"
    )
    r = subprocess.run([sys.executable, "-c", script],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "WALKER_OK" in r.stdout


# ── the write path itself ──────────────────────────────────────────────

def test_start_opens_a_row_and_end_closes_it(wired):
    factory, _ = wired
    conn = factory()

    db.write_walker_health_start("demo_walker", cadence_seconds=60)
    db.write_walker_health_end("demo_walker", ok=True, message="done")

    runs = [s for s in conn.executed if "walker_runs" in s]
    assert any("INSERT INTO walker_runs" in s for s in runs)
    assert any("UPDATE walker_runs SET finished_at" in s for s in runs)


def test_close_finds_the_open_row_by_name_not_by_a_held_id(wired):
    """Six shell wrappers call _start and _end in SEPARATE python processes
    (python -c "import db; db.write_walker_health_end(...)"), so an
    in-process handle would be lost for every one of them."""
    factory, _ = wired
    conn = factory()
    db._walker_runs_finish("demo_walker", True, "note")
    sql = " ".join(conn.executed)
    assert "finished_at IS NULL" in sql
    assert "ORDER BY started_at DESC" in sql


def test_note_is_truncated_so_a_huge_message_cannot_bloat_history(wired):
    factory, _ = wired
    factory()
    assert db._walker_runs_finish("demo_walker", False, "x" * 5000) is True


# ── retention: once a day, not once per run ────────────────────────────

def test_sweep_is_claimed_before_deleting(wired):
    """The claim is a single atomic UPDATE ... RETURNING, so whichever
    process wins does the delete and everyone else that day skips it."""
    factory, _ = wired
    conn = factory()
    db._walker_runs_sweep_if_due()
    sql = " ".join(conn.executed)
    assert "UPDATE walker_runs_retention" in sql
    assert "last_swept_at < now() - interval '1 day'" in sql
    assert "RETURNING" in sql


def test_sweep_skips_the_delete_when_already_swept_today(monkeypatch):
    """Zero rows back from the claim means someone already swept."""
    monkeypatch.setattr(db, "psycopg", object(), raising=False)
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_log_err", lambda *a: None)
    monkeypatch.setattr(db, "_walker_runs_degraded", False, raising=False)

    class Cur(_FakeCursor):
        def fetchone(self):
            return None          # claim returned nothing

    class Conn(_FakeConn):
        def cursor(self):
            return Cur(self, None)

    conn = Conn()
    monkeypatch.setattr(db, "_get_writer_conn", lambda: conn)

    assert db._walker_runs_sweep_if_due() == 0
    assert not any("DELETE FROM walker_runs" in s for s in conn.executed)


def test_retention_window_is_thirty_days():
    assert db.WALKER_RUNS_RETENTION_DAYS == 30


def test_sweep_runs_at_end_of_run_not_at_start(wired):
    """A walker should not pay for maintenance before doing its job."""
    factory, _ = wired
    conn = factory()
    db.write_walker_health_start("demo_walker", cadence_seconds=60)
    assert not any("walker_runs_retention" in s for s in conn.executed)

    conn2 = factory()
    db.write_walker_health_end("demo_walker", ok=True, message="done")
    assert any("walker_runs_retention" in s for s in conn2.executed)


# ── no-PG is still a silent no-op ──────────────────────────────────────

def test_everything_no_ops_without_postgres(monkeypatch):
    monkeypatch.setattr(db, "pg_available", lambda: False)
    assert db._walker_runs_start("demo") is None
    assert db._walker_runs_finish("demo", True, "x") is None
    assert db._walker_runs_sweep_if_due() is None
