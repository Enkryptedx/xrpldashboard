"""One rolling pre-write backup, replaceable every run.

The previous design named a DATE-STAMPED backup table in a constant and
refused to clobber it. That was right for a single owner-approved run and
fatal for a scheduled one: the table now exists, so every 6-hourly run
would have raised "already exists; refusing to clobber", driving
walker_health to ok=False with climbing consecutive_failures and paging
forever. Caught by reading the merged code before installing the plist,
not by watching it fail overnight.

Charlie decision 2026-11-28, option 3: ONE table, `token_facts_backup_prev`,
replaced inside the SAME transaction as the write, so it always holds the
state immediately before the latest write.

Two separate guarantees are pinned here:

  IDEMPOTENCE  run N+1 must succeed exactly like run N. This is the bug
               that would have bricked the schedule.
  ATOMICITY    a failed write must leave BOTH the live table and the
               previous backup untouched. DROP + CREATE are DDL, which
               Postgres makes transactional, so the rollback covers the
               backup swap too -- but only if the swap happens inside the
               write transaction and nothing commits in between.

And the one thing the writer must never do: touch the hand-taken dated
snapshot of the original pre-first-refresh rows. That is the only record of
the state before token_facts was ever written, and the rolling table cannot
serve the purpose because it is overwritten every run.

Hermetic: a recording fake cursor. The real COPY/temp-table/ON CONFLICT path
needs Postgres and CI runs with DATABASE_URL="", so the SQL CONTRACT is
asserted here and live behaviour was verified separately.
"""

import re

import pytest

import token_facts_writer as W


DATED_PREFIX = "token_facts_backup_2"


class FakeCur:
    """Records SQL in order; answers count queries with a fixed number."""

    def __init__(self, count=16742):
        self.sql = []
        self._count = count

    def execute(self, sql, params=None):
        self.sql.append(" ".join(str(sql).split()))
        return None

    def fetchone(self):
        return (self._count,)

    def joined(self):
        return " | ".join(self.sql)


# ── the dated snapshot must be unreachable from this module ──────────

def test_the_writer_never_references_the_dated_snapshot():
    """Not as a constant, not in a comment, not as a concatenation.

    A first draft defined it as "token_facts_backup_" + the date, which
    would have passed a naive source grep while leaving the module able to
    reference the table. The guarantee is only real if the identifier is
    absent from the source entirely.
    """
    src = open(W.__file__, encoding="utf-8").read()
    hits = re.findall(DATED_PREFIX, src)
    assert hits == [], f"module references a dated backup table: {len(hits)} hit(s)"


def test_no_dated_table_name_is_constructed_at_runtime():
    """Catches reassembly from fragments."""
    for name, val in vars(W).items():
        if isinstance(val, str) and DATED_PREFIX in val:
            pytest.fail(f"{name} contains a dated backup name: {val!r}")


def test_the_rolling_table_is_the_only_backup_the_writer_knows():
    assert W.ROLLING_BACKUP_TABLE == "token_facts_backup_prev"
    assert not re.search(r"\d{8}", W.ROLLING_BACKUP_TABLE)


# ── idempotence: two consecutive runs both succeed ───────────────────

def test_two_consecutive_runs_both_succeed():
    """THE bug this PR fixes. The old guard made run 2 impossible."""
    cur = FakeCur()
    first = W.roll_backup(cur)
    second = W.roll_backup(cur)
    assert first == second == 16742


def test_roll_backup_drops_before_creating_every_time():
    """DROP IF EXISTS is what makes it repeatable; without it the second
    CREATE raises 'relation already exists'."""
    cur = FakeCur()
    W.roll_backup(cur)
    W.roll_backup(cur)
    drops = [s for s in cur.sql if s.startswith("DROP TABLE IF EXISTS")]
    creates = [s for s in cur.sql if s.startswith("CREATE TABLE")]
    assert len(drops) == 2 and len(creates) == 2
    assert cur.sql.index(drops[0]) < cur.sql.index(creates[0])


def test_roll_backup_never_emits_an_unguarded_drop():
    """A bare DROP would fail on the first ever run."""
    cur = FakeCur()
    W.roll_backup(cur)
    for s in cur.sql:
        if s.startswith("DROP"):
            assert "IF EXISTS" in s


def test_roll_backup_copies_from_the_live_table():
    cur = FakeCur()
    W.roll_backup(cur)
    assert any("AS SELECT * FROM token_facts" in s for s in cur.sql)


def test_roll_backup_touches_only_the_rolling_table():
    cur = FakeCur()
    W.roll_backup(cur)
    for s in cur.sql:
        if s.startswith(("DROP", "CREATE")):
            assert W.ROLLING_BACKUP_TABLE in s
            assert DATED_PREFIX not in s


# ── atomicity: a failed write changes nothing ────────────────────────

def test_the_backup_swap_carries_no_commit():
    """If roll_backup committed, a later failure would leave the live table
    old and the backup already replaced -- losing the only copy of the
    pre-write state. The swap must ride the caller's transaction."""
    cur = FakeCur()
    W.roll_backup(cur)
    joined = cur.joined().upper()
    assert "COMMIT" not in joined
    assert "BEGIN" not in joined


def test_a_failed_apply_prevents_the_commit(monkeypatch):
    """The atomicity guarantee, exercised through run(): if apply_plan
    raises, run() must propagate and never reach commit, so Postgres rolls
    back BOTH the backup swap and any partial write."""
    state = {"commits": 0, "rollbacks": 0}

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _CurCtx()
        def commit(self): state["commits"] += 1
        def rollback(self): state["rollbacks"] += 1

    class _CurCtx:
        def __enter__(self): return FakeCur()
        def __exit__(self, *a): return False

    fake_db = type("db", (), {"pg_connect": staticmethod(lambda: Conn())})
    monkeypatch.setitem(__import__("sys").modules, "db", fake_db)
    monkeypatch.setattr(W, "read_existing", lambda cur: {})
    monkeypatch.setattr(W, "read_volume_rollups",
                        lambda cur, now_hour=None: ({}, {"window_30d_start": "x",
                                                         "window_90d_start": "y",
                                                         "window_90d_truncated": False,
                                                         "table_first_hour": None,
                                                         "table_last_hour": None}))
    monkeypatch.setattr(W, "top20", lambda cur: [])
    monkeypatch.setattr(W, "roll_backup", lambda cur: 16742)

    def boom(cur, plan):
        raise RuntimeError("write failed")
    monkeypatch.setattr(W, "apply_plan", boom)

    with pytest.raises(RuntimeError, match="write failed"):
        W.run(dry_run=False)
    assert state["commits"] == 0, "commit reached despite a failed apply"


def test_a_dry_run_never_rolls_the_backup(monkeypatch):
    """--dry-run must not replace the backup: it writes nothing, so there is
    no pre-write state to capture, and swapping would destroy the existing
    copy for no reason."""
    called = {"n": 0}

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _CurCtx()
        def commit(self): pass
        def rollback(self): pass

    class _CurCtx:
        def __enter__(self): return FakeCur()
        def __exit__(self, *a): return False

    fake_db = type("db", (), {"pg_connect": staticmethod(lambda: Conn())})
    monkeypatch.setitem(__import__("sys").modules, "db", fake_db)
    monkeypatch.setattr(W, "read_existing", lambda cur: {})
    monkeypatch.setattr(W, "read_volume_rollups",
                        lambda cur, now_hour=None: ({}, {"window_30d_start": "x",
                                                         "window_90d_start": "y",
                                                         "window_90d_truncated": False,
                                                         "table_first_hour": None,
                                                         "table_last_hour": None}))
    monkeypatch.setattr(W, "top20", lambda cur: [])
    monkeypatch.setattr(W, "roll_backup",
                        lambda cur: called.__setitem__("n", called["n"] + 1))

    W.run(dry_run=True)
    assert called["n"] == 0
