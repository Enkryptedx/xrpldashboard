"""Tests for walker_health.last_progress_at (2026-12-03).

Why this column exists: rank_amms' daily full re-rank is a DESIGNED
~157-minute pass (run_rank_amms.sh passes --reset once amm_ranked.json is
older than 20h, then ~31,496 pools are re-ranked). Between
write_walker_health_start and write_walker_health_end the health row
carried NO liveness, so a correct long pass was indistinguishable from a
wedged one and the generic staleness rule reported it STALE.

Pins, each one a mistake that would survive a green run otherwise:

  * the writer touches last_progress_at and last_run_message ONLY -- never
    last_success_at / last_run_ok / consecutive_failures, because a
    half-rebuilt dataset must not read as fresh;
  * NO runtime DDL in the writer: `ALTER ... ADD COLUMN IF NOT EXISTS`
    takes a brief ACCESS EXCLUSIVE lock on walker_health, the table every
    walker writes on every tick (Charlie ruling 2026-12-03);
  * a missing column latches, logs ONCE and no-ops, so a rolled-back
    migration cannot break a walker and rollback stays order-independent;
  * _walker_run_state matches the sentinel by PREFIX -- an exact-equality
    test would read a correctly-progressing walker as 'failed' the moment
    it stamped its first checkpoint;
  * an in-progress run is only credible while its heartbeat is fresh; a
    heartbeat stopped longer than one cadence is genuinely wedged and must
    still surface (the 17.5h supply_escrow_walker incident).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os

import pytest


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name,
                                                  os.path.join(REPO, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


db = _load("db_under_test", "db.py")
dv = _load("dv_under_test", "dockvault_mirror_freshness_canary.py")


def _ago(seconds):
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds)


# ------------------------------------------------- the writer's SQL shape ---

class _Cur:
    def __init__(self, raise_exc=None):
        self.sql = []
        self.params = []
        self._raise = raise_exc

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)
        if self._raise is not None:
            raise self._raise

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, cur):
        self._cur = cur
        self.rolled_back = 0

    def cursor(self):
        return self._cur

    def rollback(self):
        self.rolled_back += 1


def _run_writer(monkeypatch, cur, walker="rank_amms", message="run_in_progress x"):
    conn = _Conn(cur)
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_PROGRESS_COLUMN_PRESENT", None, raising=False)
    monkeypatch.setattr(db, "_writer_execute_with_retry",
                        lambda category, do_write: do_write(conn))
    db.write_walker_health_progress(walker, message=message)
    return conn


PROTECTED = ("last_success_at", "last_run_ok", "last_failure_at",
             "consecutive_failures", "findings_count")


def test_writer_touches_only_the_two_permitted_columns(monkeypatch):
    cur = _Cur()
    _run_writer(monkeypatch, cur)
    assert len(cur.sql) == 1
    sql = cur.sql[0]
    assert "last_progress_at = now()" in sql
    assert "last_run_message" in sql
    for col in PROTECTED:
        assert col not in sql, f"writer must never touch {col}"


def test_writer_is_an_update_not_an_upsert(monkeypatch):
    """An INSERT would resurrect a walker that was deliberately removed."""
    cur = _Cur()
    _run_writer(monkeypatch, cur)
    sql = cur.sql[0].upper()
    assert sql.strip().startswith("UPDATE")
    assert "INSERT" not in sql


def test_writer_passes_message_and_name_as_params(monkeypatch):
    cur = _Cur()
    _run_writer(monkeypatch, cur, walker="rank_amms", message="run_in_progress c=1/2")
    assert cur.params[0] == ("run_in_progress c=1/2", "rank_amms")


def test_writer_contains_no_runtime_ddl(monkeypatch):
    cur = _Cur()
    _run_writer(monkeypatch, cur)
    sql = cur.sql[0].upper()
    for forbidden in ("ALTER TABLE", "ADD COLUMN", "CREATE "):
        assert forbidden not in sql, (
            "no runtime DDL: it would take ACCESS EXCLUSIVE on walker_health")


def _func_code(filename: str, funcname: str) -> str:
    """Executable source of one function: no comments, NO docstring.

    A plain substring scan is wrong here and produced two false failures
    on the first run: both the writer's docstring and the rank_amms
    comment deliberately NAME the forbidden things while explaining why
    they must not be present. ast.unparse drops comments, and the module
    and function docstrings are popped explicitly, so this compares code.
    """
    import ast
    src = open(os.path.join(REPO, filename), encoding="utf-8").read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == funcname:
            body = list(node.body)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body.pop(0)
            return "\n".join(ast.unparse(n) for n in body)
    raise AssertionError(f"{funcname} not found in {filename}")


def test_source_has_no_add_column_in_the_writer():
    code = _func_code("db.py", "write_walker_health_progress").upper()
    assert "ADD COLUMN" not in code
    assert "ALTER TABLE" not in code
    assert "CREATE TABLE" not in code


def test_the_writer_docstring_still_explains_the_no_ddl_rule():
    """The explanation must survive; only the STATEMENT is forbidden."""
    src = open(os.path.join(REPO, "db.py"), encoding="utf-8").read()
    start = src.index("def write_walker_health_progress(")
    doc = src[start:start + 3000]
    assert "ACCESS EXCLUSIVE" in doc, "keep the why on record"
    assert "ADD COLUMN IF NOT EXISTS" in doc


def test_no_pg_is_a_silent_noop(monkeypatch):
    cur = _Cur()
    conn = _Conn(cur)
    monkeypatch.setattr(db, "pg_available", lambda: False)
    monkeypatch.setattr(db, "_writer_execute_with_retry",
                        lambda c, w: w(conn))
    db.write_walker_health_progress("rank_amms", message="x")
    assert cur.sql == []


# --------------------------------------- missing column: latch + log once ---

class _Undef(Exception):
    pass


def _undef_exc():
    class _Diag:
        sqlstate = "42703"
    e = _Undef("column \"last_progress_at\" does not exist")
    e.diag = _Diag()
    return e


def test_is_undefined_column_detects_sqlstate_and_classname():
    assert db._is_undefined_column(_undef_exc()) is True

    class UndefinedColumn(Exception):
        pass
    assert db._is_undefined_column(UndefinedColumn()) is True
    assert db._is_undefined_column(ValueError("nope")) is False


def test_missing_column_latches_logs_once_and_noops(monkeypatch):
    logged = []
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_PROGRESS_COLUMN_PRESENT", None, raising=False)
    monkeypatch.setattr(db, "_log_err",
                        lambda cat, msg: logged.append((cat, msg)))

    cur = _Cur(raise_exc=_undef_exc())
    conn = _Conn(cur)
    monkeypatch.setattr(db, "_writer_execute_with_retry",
                        lambda c, w: w(conn))

    db.write_walker_health_progress("rank_amms", message="run_in_progress a")
    assert len(logged) == 1, "must log exactly once"
    assert conn.rolled_back == 1, "aborted transaction must be cleared"
    assert db._PROGRESS_COLUMN_PRESENT is False

    # three more checkpoints: no further SQL, no further logging
    before = len(cur.sql)
    for _ in range(3):
        db.write_walker_health_progress("rank_amms", message="run_in_progress b")
    assert len(cur.sql) == before, "must no-op after latching"
    assert len(logged) == 1, "must not log again on every checkpoint"


def test_a_real_error_still_propagates(monkeypatch):
    monkeypatch.setattr(db, "pg_available", lambda: True)
    monkeypatch.setattr(db, "_PROGRESS_COLUMN_PRESENT", None, raising=False)
    cur = _Cur(raise_exc=ValueError("something else"))
    conn = _Conn(cur)
    monkeypatch.setattr(db, "_writer_execute_with_retry",
                        lambda c, w: w(conn))
    with pytest.raises(ValueError):
        db.write_walker_health_progress("rank_amms", message="x")


# --------------------------------------------- run_state sentinel by PREFIX ---

def test_run_state_matches_the_sentinel_by_prefix():
    """THE REGRESSION: progress detail is appended to the sentinel."""
    assert db._walker_run_state(False, None, "run_in_progress") == "running"
    assert db._walker_run_state(
        False, None, "run_in_progress cursor=900/31496 pct=2.9") == "running"


def test_run_state_still_reports_real_failures():
    assert db._walker_run_state(False, None, "boom") == "failed"
    assert db._walker_run_state(True, _ago(1), "ok") == "ok"


# ------------------------------------------- the generic staleness rule (d) ---

CADENCE = 3600


def _row(**kw):
    row = {
        "walker_name": "rank_amms",
        "cadence_seconds": CADENCE,
        "last_success_age_seconds": 9 * CADENCE,   # well past 2x cadence
        "last_run_started": _ago(5000),
        "last_run_completed": None,
        "last_run_message": "run_in_progress cursor=900/31496 pct=2.9",
        "last_progress_at": _ago(30),
        "consecutive_failures": 0,
        "findings_count": 0,
    }
    row.update(kw)
    return row


def _declare(rows):
    out = dv.evaluate_walker_declarations(rows)
    return [r for r in out if r["label"] == "declare:rank_amms"][0]


def test_in_progress_with_a_fresh_heartbeat_is_not_stale():
    r = _declare([_row()])
    assert r["ok"] is True
    assert "in_flight_progressing" in r["reason"]


def test_in_progress_but_heartbeat_stopped_is_still_stale():
    """A wedged run stops stamping; that must still surface."""
    r = _declare([_row(last_progress_at=_ago(5 * CADENCE))])
    assert r["ok"] is False
    assert "STALE" in r["reason"]


def test_a_completed_run_ignores_last_progress_at():
    """Once the run closes, only last_success_at decides freshness."""
    r = _declare([_row(last_run_completed=_ago(10),
                       last_run_message="rc=0 cursor=31496",
                       last_progress_at=_ago(5))])
    assert r["ok"] is False
    assert "STALE" in r["reason"]


def test_no_progress_column_preserves_pre_migration_behaviour():
    r = _declare([_row(last_progress_at=None)])
    assert r["ok"] is False
    assert "STALE" in r["reason"]


def test_a_fresh_success_is_unaffected():
    r = _declare([_row(last_success_age_seconds=60,
                       last_run_completed=_ago(60),
                       last_run_message="rc=0")])
    assert r["ok"] is True
    assert r["reason"] == "fresh"


def test_the_honest_last_success_age_is_still_reported():
    """last_progress_at is liveness, not freshness -- don't hide the age."""
    r = _declare([_row()])
    assert r["age_seconds"] == pytest.approx(9 * CADENCE, rel=0.01)
    assert "9.0h" in r["reason"]


# ---------------------------------------- rank_amms calls it at a checkpoint ---

def test_rank_amms_stamps_progress_inside_the_mirror():
    code = _func_code("rank_amms.py", "_mirror_to_postgres")
    assert "write_walker_health_progress" in code, (
        "the heartbeat must ride the existing SAVE_EVERY checkpoint")
    assert "run_in_progress" in code, "must keep the sentinel prefix"
    for forbidden in ("write_walker_health_end", "last_success_at",
                      "last_run_ok", "consecutive_failures"):
        assert forbidden not in code, (
            f"the checkpoint must not touch {forbidden}")
