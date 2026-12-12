"""No statement in the bot-hash refresh escapes a timer.

WHY THIS EXISTS. `refresh_bot_hash_tables` costs ~23-27s of every 5-minute
`is_bot_writer` tick -- 21s measured at 06:43 ET on 2026-12-12 and 23.9-27.9s
across the eight catch-up ticks at 08:05-08:44, against ~0.6s of re-stamp work
and ~2s of actual forward-pass classification. Read-only EXPLAIN ANALYZE
accounts for only ~4.7s of it (growth arm 549ms, contact 3,583ms, claims
355ms, combos 235ms). The other ~16s is in the diff/sync WRITE path, which
EXPLAIN cannot see because it plans without executing, and which has no test
database to reproduce on. The attribution therefore has to come from
production, so every statement is timed where it actually runs.

WHAT IS PINNED. Coverage is STRUCTURAL, not a list of hand-placed timers:
`refresh_bot_hash_tables` wraps its cursor in `_TimedCursor` and uses only
that proxy, so a statement added later is timed because it cannot reach the
database any other way. `_sync_key_table` opens no cursor of its own, so its
SELECT/INSERT/DELETE arms are timed by the caller's proxy. These tests fail if
either property is broken -- which is the failure mode that let section 5c's
sibling triggers go unprotected through #285 and #286: a fix applied at one
site, with nothing asserting the class.

HERMETIC: pure AST read of db.py plus a fake cursor. No DB, no network, and no
statement is ever executed.
"""
from __future__ import annotations

import ast
import os

import pytest

import db

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "db.py")

REFRESH_FN = "refresh_bot_hash_tables"
SYNC_FN = "_sync_key_table"


def _fndef(name):
    with open(SRC, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name}() not found in db.py")


def _execute_calls(fn):
    """Every `<something>.execute(...)` call inside `fn`, with its receiver."""
    out = []
    for node in ast.walk(fn):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"):
            recv = node.func.value
            name = recv.id if isinstance(recv, ast.Name) else ast.dump(recv)
            out.append((name, node.lineno))
    return out


# ── structural: the refresh cannot execute anything untimed ────────────
def test_refresh_enters_a_step_timer():
    fn = _fndef(REFRESH_FN)
    entered = [
        item.context_expr.func.id
        for node in ast.walk(fn) if isinstance(node, ast.With)
        for item in node.items
        if isinstance(item.context_expr, ast.Call)
        and isinstance(item.context_expr.func, ast.Name)
    ]
    assert "_StepTimer" in entered, (
        f"{REFRESH_FN}() must enter a _StepTimer so the per-statement "
        "breakdown and the unmeasured_ms residual are emitted; found "
        f"context managers: {entered}"
    )


def test_refresh_binds_its_cursor_through_timed_cursor():
    fn = _fndef(REFRESH_FN)
    wrapped = [
        t.id
        for node in ast.walk(fn) if isinstance(node, ast.Assign)
        if isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "_TimedCursor"
        for t in node.targets if isinstance(t, ast.Name)
    ]
    assert wrapped, (
        f"{REFRESH_FN}() must bind its cursor through _TimedCursor(...); "
        "without the proxy every statement below it runs untimed"
    )


def test_no_statement_in_the_refresh_runs_on_the_raw_cursor():
    """THE no-escape assertion."""
    fn = _fndef(REFRESH_FN)
    timed_names = {
        t.id
        for node in ast.walk(fn) if isinstance(node, ast.Assign)
        if isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "_TimedCursor"
        for t in node.targets if isinstance(t, ast.Name)
    }
    calls = _execute_calls(fn)
    assert calls, "expected statements in the refresh"
    offenders = [(n, ln) for n, ln in calls if n not in timed_names]
    assert not offenders, (
        "these statements execute on something other than the timed cursor "
        f"{sorted(timed_names)}, so they would not be measured: {offenders}"
    )


def test_every_raw_cursor_binding_is_only_used_to_build_the_proxy():
    """A second `with conn.cursor() as x` would be a silent bypass."""
    fn = _fndef(REFRESH_FN)
    raw_names = {
        item.optional_vars.id
        for node in ast.walk(fn) if isinstance(node, ast.With)
        for item in node.items
        if isinstance(item.context_expr, ast.Call)
        and isinstance(item.context_expr.func, ast.Attribute)
        and item.context_expr.func.attr == "cursor"
        and isinstance(item.optional_vars, ast.Name)
    }
    assert raw_names, "expected a raw cursor binding in the refresh"
    used = {n for n, _ln in _execute_calls(fn)}
    leaked = raw_names & used
    assert not leaked, (
        f"raw cursor(s) {sorted(leaked)} execute statements directly, "
        "bypassing the timer"
    )


def test_sync_key_table_opens_no_cursor_of_its_own():
    fn = _fndef(SYNC_FN)
    own = [
        node.lineno for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "cursor"
    ]
    assert not own, (
        f"{SYNC_FN}() must use only the cursor it is given, or its "
        f"SELECT/INSERT/DELETE arms escape the caller's timer (lines {own})"
    )
    receivers = {n for n, _ln in _execute_calls(fn)}
    assert receivers == {"cur"}, (
        f"{SYNC_FN}() should execute solely on its `cur` parameter, got "
        f"{receivers}"
    )


def test_the_refresh_still_has_the_statements_we_think_it_has():
    """Guard against statements being moved somewhere unmeasured."""
    assert len(_execute_calls(_fndef(REFRESH_FN))) >= 20
    assert len(_execute_calls(_fndef(SYNC_FN))) == 3


# ── behavioural: the proxy actually times, label, and delegate ─────────
class FakeRawCursor:
    def __init__(self, select_rows=()):
        self.executed = []
        self._rows = list(select_rows)
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.executed.append((" ".join(str(sql).split()), params))
        self.rowcount = 1
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _timed(raw, label="probe"):
    timer = db._StepTimer(label)
    timer.__enter__()
    return db._TimedCursor(raw, timer), timer


def test_every_execute_records_exactly_one_step():
    raw = FakeRawCursor()
    cur, timer = _timed(raw)
    cur.execute("SELECT 1 FROM page_view_bot_hashes")
    cur.execute("DELETE FROM page_view_bot_hashes WHERE hash = %s", ["x"])
    assert len(timer.steps) == 2 == len(raw.executed)
    assert [n.split(".", 1)[1] for n, _ms in timer.steps] == [
        "select.page_view_bot_hashes", "delete.page_view_bot_hashes",
    ]
    # sequence numbers keep colliding labels distinguishable, in order
    assert [n.split(".", 1)[0] for n, _ms in timer.steps] == ["01", "02"]


def test_params_and_results_pass_straight_through():
    raw = FakeRawCursor(select_rows=[("a", "b")])
    cur, _timer = _timed(raw)
    cur.execute("SELECT a, b FROM t WHERE a = %s", ["a"])
    assert raw.executed[-1] == ("SELECT a, b FROM t WHERE a = %s", ["a"])
    assert cur.fetchall() == [("a", "b")]      # delegated
    assert cur.rowcount == 1                    # delegated
    cur.execute("SELECT 1")
    assert raw.executed[-1] == ("SELECT 1", None), (
        "a no-params execute must not pass params=None through to psycopg, "
        "which treats it differently from omitting the argument"
    )


def test_an_explicit_step_label_wins():
    raw = FakeRawCursor()
    cur, timer = _timed(raw)
    cur.execute("SELECT 1", step="ratchet_upsert")
    assert timer.steps[0][0].endswith("ratchet_upsert")


def test_a_failing_statement_is_still_timed_and_still_raises():
    class Boom(FakeRawCursor):
        def execute(self, sql, params=None):
            raise RuntimeError("canceling statement due to statement timeout")

    cur, timer = _timed(Boom())
    with pytest.raises(RuntimeError):
        cur.execute("DELETE FROM page_view_bot_hashes")
    assert len(timer.steps) == 1, (
        "a statement that times out is exactly the one worth measuring"
    )


def test_sync_key_table_arms_are_timed_through_the_proxy():
    """The diff/sync write path -- the ~16s EXPLAIN could not see."""
    raw = FakeRawCursor(select_rows=[("/old", "UA-old")])
    cur, timer = _timed(raw)
    added, removed = db._sync_key_table(
        cur, "page_view_scanner_combos", ("path", "user_agent"),
        {("/new", "UA-new")},
    )
    assert (added, removed) == (1, 1)
    labels = [n.split(".", 1)[1] for n, _ms in timer.steps]
    assert labels == [
        "select.page_view_scanner_combos",
        "insert.page_view_scanner_combos",
        "delete.page_view_scanner_combos",
    ], f"all three arms must be timed, got {labels}"


def test_summary_reports_the_unmeasured_residual(capsys):
    raw = FakeRawCursor()
    timer = db._StepTimer("probe")
    with timer:
        db._TimedCursor(raw, timer).execute("SELECT 1 FROM t")
    err = capsys.readouterr().err
    assert "probe_step 01 select.t ms=" in err
    for field in ("statements=1", "wall_ms=", "measured_ms=", "unmeasured_ms="):
        assert field in err, (
            f"summary must carry {field!r}: unmeasured_ms is the whole point, "
            "being the wall-clock no statement accounted for"
        )


def test_timer_does_not_swallow_exceptions():
    timer = db._StepTimer("probe")
    with pytest.raises(ValueError):
        with timer:
            raise ValueError("boom")


@pytest.mark.parametrize("sql,expected", [
    ("CREATE TABLE IF NOT EXISTS page_view_bot_hashes (a TEXT)",
     "create_table.page_view_bot_hashes"),
    ("CREATE TEMP TABLE IF NOT EXISTS _desired_bot_hashes (a TEXT)",
     "create_temp._desired_bot_hashes"),
    ("INSERT INTO page_view_bot_hashes (hash_type) SELECT DISTINCT %s",
     "insert.page_view_bot_hashes"),
    ("DELETE FROM page_view_bot_hashes p WHERE window_owned", 
     "delete.page_view_bot_hashes"),
    ("SELECT column_name FROM information_schema.columns",
     "select.information_schema"),
    ("SET LOCAL lock_timeout = '2s'", "set"),
    ("ALTER TABLE page_view_bot_hashes ADD COLUMN IF NOT EXISTS x BOOLEAN",
     "alter.page_view_bot_hashes"),
])
def test_label_derivation(sql, expected):
    assert db._derive_step_label(sql) == expected
