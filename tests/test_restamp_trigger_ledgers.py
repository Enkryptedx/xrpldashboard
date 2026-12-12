"""All three re-stamp triggers are plan-scoped, ledgered, and independent.

WHAT BROKE, TWICE IN ONE DAY (2026-12-12).

  01:38-05:24 ET  section 5c (bot-hashes re-stamp) hit the 25s
                  statement_timeout on 40 consecutive ticks. #285 fixed the
                  plan (work_mem inside a real txn); #286 fixed the retry
                  loop (attempt ledger written before the UPDATE).
  06:43 ET        the walker was resumed and tick 1 died at 46.7s in the
                  section 5 COHORT re-stamp -- `_restamp_true_only`, which had
                  neither fix. It raised through run(), so the forward pass
                  never ran and `last_classified_ts` stayed frozen, and
                  `last_cohort_version` was never written, so the next tick
                  would have rebuilt the identical statement. The same two
                  defects as section 5c, one trigger upstream, because both
                  fixes were applied at ONE call site of a three-site class.

So this file does not test a statement; it tests the CLASS. Read-only EXPLAIN
against production, cohort window 2026-05-12->2026-12-11 over 1,449,747 rows:

    4MB  work_mem: cost 6,870,818,498   (1 Materialize, 1 of 4 subplans hashed)
    32MB work_mem: cost    12,896,671   (0 Materialize, all 4 hashed)

WHAT IS PINNED

 1. STRUCTURE, for every re-stamp statement there is or will be: each
    `UPDATE page_views ... SET is_bot = TRUE` sits inside a
    `conn.transaction()` with BOTH `SET LOCAL`s issued before it. A fourth
    trigger added without the wrapper fails here, which is the whole point --
    section 5c's sibling blocks were invisible to the #285/#286 tests.
 2. INDEPENDENCE: each trigger keeps its own ledger keys, so one sick trigger
    neither mutes nor backs off a healthy one. On 06:43 the cohort trigger was
    failing while the bot-hashes one would have succeeded; a shared counter
    would have deferred both.
 3. CONTAINMENT: no trigger's failure aborts the tick. The forward pass runs
    and `last_classified_ts` advances even with all three failing.
 4. HONESTY: a trigger's version marker is never advanced on failure, and the
    walker reports ok=False naming every trigger that failed or deferred.
 5. The cohort window is the cohort-days that ACTUALLY advanced, not MIN..MAX
    of the whole table, with a conservative fallback to the full range.

HERMETIC: `run()` is driven against a fake `db` module and a fake connection
that records every statement in order and can time out any chosen trigger. No
DATABASE_URL, no sockets, no real queries.
"""
from __future__ import annotations

import ast
import contextlib
import datetime
import importlib.util
import os

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "scripts", "is_bot_writer.py")

EXPECTED_SETS = [
    "SET LOCAL work_mem = '32MB'",
    "SET LOCAL max_parallel_workers_per_gather = 0",
]

COHORT_FULL = (datetime.date(2026, 5, 12), datetime.date(2026, 12, 11))
COHORT_ADVANCED = (datetime.date(2026, 9, 14), datetime.date(2026, 12, 11))


class SimulatedTimeout(Exception):
    """Stands in for psycopg.errors.QueryCanceled (statement_timeout)."""


def _load_module():
    spec = importlib.util.spec_from_file_location("ibw_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── 1. structural: every re-stamp UPDATE is plan-scoped ────────────────
def _tree():
    with open(SRC, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def _execute_literals(node):
    """Every string literal passed to a .execute(...) under `node`, in order.

    Concatenated literals are joined, so an f-string-built predicate shows up
    as the leading constant part -- enough to identify the statement.
    """
    out = []
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "execute"
                and sub.args):
            continue
        arg = sub.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            out.append(arg.value)
        elif isinstance(arg, ast.JoinedStr):
            out.append("".join(
                v.value for v in arg.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            ))
    return out


def _is_transaction_with(node):
    if not isinstance(node, ast.With):
        return False
    return any(
        isinstance(i.context_expr, ast.Call)
        and isinstance(i.context_expr.func, ast.Attribute)
        and i.context_expr.func.attr == "transaction"
        for i in node.items
    )


def _restamp_update_stmts(stmts):
    return [s for s in stmts
            if s.startswith("UPDATE page_views p SET is_bot = TRUE")]


def test_every_restamp_update_is_inside_a_transaction_block():
    tree = _tree()
    in_txn = []
    for node in ast.walk(tree):
        if _is_transaction_with(node):
            in_txn.extend(_restamp_update_stmts(_execute_literals(node)))
    everywhere = _restamp_update_stmts(_execute_literals(tree))

    assert len(everywhere) >= 3, (
        f"expected the 3 TRUE-only re-stamp UPDATEs (cohort, scanner, "
        f"bot_hashes), found {len(everywhere)}"
    )
    unwrapped = [s for s in everywhere if s not in in_txn]
    assert not unwrapped, (
        "these TRUE-only re-stamp UPDATEs are NOT inside a "
        "conn.transaction() block, so their SET LOCALs would be a silent "
        "no-op on the autocommit connection and the 4MB plan that timed out "
        f"on 2026-12-12 comes back: {unwrapped}"
    )


def test_both_set_locals_precede_every_restamp_update():
    for node in ast.walk(_tree()):
        if not _is_transaction_with(node):
            continue
        stmts = _execute_literals(node)
        updates = _restamp_update_stmts(stmts)
        if not updates:
            continue
        idx = stmts.index(updates[0])
        assert stmts[:idx] == EXPECTED_SETS, (
            f"expected exactly {EXPECTED_SETS} before {updates[0][:60]!r}, "
            f"got {stmts[:idx]}"
        )


def test_the_three_triggers_are_named_and_keyed_apart():
    mod = _load_module()
    assert set(mod.RESTAMP_TRIGGERS) == {"cohort", "scanner", "bot_hashes"}
    keysets = [frozenset(mod._ledger_keys(t).values())
               for t in mod.RESTAMP_TRIGGERS]
    assert len(set(keysets)) == 3, "two triggers share ledger keys"
    # #286's live keys must carry over rather than restart at zero.
    assert mod._ledger_keys("bot_hashes")["streak"] == \
        "bot_hashes_restamp_fail_streak"


# ── fake harness ───────────────────────────────────────────────────────
def _classify(sql):
    """Which statement is this? Order matters: the cohort predicate mentions
    every other trigger's table."""
    if "SET is_bot = CASE WHEN" in sql:
        return "forward"
    if "SET is_bot = TRUE" in sql:
        if "p.ts >= %s" in sql:
            return "cohort"
        if "(p.path, p.user_agent) IN" in sql:
            return "scanner"
        return "bot_hashes"
    if "MAX(classified_at)" in sql:
        return "read_cohort_version"
    if "MAX(confirmed_at)" in sql:
        return "read_scanner_version"
    if "MD5(" in sql:
        return "read_hashes_version"
    if "MIN(burst_day)" in sql:
        return ("read_cohort_window_narrow" if "classified_at >" in sql
                else "read_cohort_window_full")
    return "other"


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        flat = " ".join(str(sql).split())
        kind = _classify(flat)
        self.conn.events.append((kind, flat, list(params or [])))
        if kind in self.conn.fails:
            raise SimulatedTimeout(
                "canceling statement due to statement timeout")
        if kind == "read_cohort_version":
            self._row = (self.conn.cohort_version,)
        elif kind == "read_scanner_version":
            self._row = (self.conn.scanner_version,)
        elif kind == "read_hashes_version":
            self._row = (self.conn.hashes_version,)
        elif kind == "read_cohort_window_narrow":
            self._row = self.conn.cohort_narrow
        elif kind == "read_cohort_window_full":
            self._row = COHORT_FULL
        elif kind in ("cohort", "scanner", "bot_hashes", "forward"):
            self.rowcount = 5
        elif "MIN(ts) FROM page_views WHERE is_bot IS NULL" in flat:
            self._row = (None,)
        elif "SELECT COUNT(*)" in flat:
            self._row = (0,)
        else:
            self._row = (None,)

    def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, events, versions, fails, cohort_narrow):
        self.events = events
        self.fails = set(fails)
        self.cohort_version, self.scanner_version, self.hashes_version = versions
        self.cohort_narrow = cohort_narrow
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        self.events.append(("txn", "BEGIN", []))
        yield self

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeDb:
    BOT_CLASSIFIER_VERSION = 6
    BOT_PATH_PATTERNS = ("%/.env%",)
    BOT_UA_PATTERNS = ("%bingbot%",)

    def __init__(self, events, meta, versions, fails, cohort_narrow):
        self.events = events
        self.meta = {k: str(v) for k, v in meta.items()}
        self.versions = versions
        self.fails = fails
        self.cohort_narrow = cohort_narrow
        self.health = []

    def pg_available(self):
        return True

    def write_walker_health_start(self, name, cadence_seconds=None):
        pass

    def write_walker_health_end(self, name, ok=None, message=None):
        self.health.append({"ok": ok, "message": message})

    def ensure_is_bot_schema(self):
        pass

    def refresh_bot_hash_tables(self):
        pass

    def get_classification_meta(self, keys=None):
        return dict(self.meta)

    def set_classification_meta(self, updates):
        self.events.append(("meta", ",".join(sorted(updates)), []))
        self.meta.update({k: str(v) for k, v in updates.items()})

    def write_heartbeat(self, name):
        pass

    def rpc_loop_safe_pg_connect(self):
        return FakeConn(self.events, self.versions, self.fails,
                        self.cohort_narrow)


class FakeTime:
    def __init__(self, now, real):
        self._now, self._real = now, real

    def time(self):
        return self._now

    def monotonic(self):
        return self._real.monotonic()


LAST_COHORT = "2026-12-12 01:27:11.596887+00"
NEW_COHORT = "2026-12-12 11:26:06.468721+00"
LAST_SCANNER = "2026-12-11 22:37:07.857743+00"
NEW_SCANNER = "2026-12-12 11:30:00.000000+00"
OLD_HASHES = "dec149a4f0a6d3b1917ed65a0f50a969"
NEW_HASHES = "ffff49a4f0a6d3b1917ed65a0f50a969"

BASE_META = {
    "last_classified_ts": 1_765_000_000,
    "last_classifier_version": 6,
    "last_cohort_version": LAST_COHORT,
    "last_scanner_version": LAST_SCANNER,
    "last_bot_hashes_version": OLD_HASHES,
    "backfill_complete": "true",
}
NOW = 1_765_000_300


class Tick:
    def __init__(self, db, events):
        self.db, self.events = db, events

    def kinds(self):
        return [k for k, _s, _p in self.events]

    def ran(self, kind):
        return kind in self.kinds()

    def params(self, kind):
        for k, _s, p in self.events:
            if k == kind:
                return p
        return None

    def index(self, kind):
        return self.kinds().index(kind) if kind in self.kinds() else -1

    def meta_index(self, key):
        for i, (k, label, _p) in enumerate(self.events):
            if k == "meta" and key in label:
                return i
        return -1

    @property
    def health(self):
        return self.db.health[-1]


def _tick(mod, monkeypatch, *, now=NOW, meta=None, fails=(),
          versions=(NEW_COHORT, NEW_SCANNER, NEW_HASHES),
          cohort_narrow=COHORT_ADVANCED):
    import time as real_time
    events = []
    fake = FakeDb(events, dict(BASE_META if meta is None else meta),
                  versions, fails, cohort_narrow)
    monkeypatch.setattr(mod, "db", fake)
    monkeypatch.setattr(mod, "time", FakeTime(now, real_time))
    mod.run()
    return Tick(fake, events)


@pytest.fixture
def mod():
    return _load_module()


# ── 2/3/4. one sick trigger neither aborts the tick nor mutes the others ──
def test_cohort_timeout_does_not_abort_the_tick_or_stop_the_siblings(
        mod, monkeypatch):
    """The 06:43 ET failure, as a test."""
    t = _tick(mod, monkeypatch, fails=("cohort",))

    assert t.ran("cohort"), "the cohort re-stamp was attempted"
    assert t.ran("scanner"), "a failing cohort must not skip the scanner"
    assert t.ran("bot_hashes"), "a failing cohort must not skip bot_hashes"
    assert t.ran("forward"), (
        "the forward pass must still run -- this is the progress that froze "
        "at 01:32:32 ET and stayed frozen through the 06:43 resume"
    )
    assert t.db.meta["last_classified_ts"] == str(NOW)

    # the sick trigger backed off and recorded it...
    assert t.db.meta["cohort_restamp_fail_streak"] == "1"
    assert t.db.meta["cohort_restamp_next_attempt_ts"] == str(NOW + 300)
    assert t.db.meta["last_cohort_version"] == LAST_COHORT, (
        "a failed cohort re-stamp must NOT advance its version marker"
    )
    # ...while the healthy ones completed and advanced theirs
    assert t.db.meta["last_scanner_version"] == NEW_SCANNER
    assert t.db.meta["last_bot_hashes_version"] == NEW_HASHES
    assert t.db.meta["scanner_restamp_fail_streak"] == "0"
    assert t.db.meta["bot_hashes_restamp_fail_streak"] == "0"

    assert t.health["ok"] is False
    assert "cohort_restamp FAILED" in t.health["message"]
    assert "scanner_restamp" not in t.health["message"]


def test_scanner_timeout_is_recorded_independently(mod, monkeypatch):
    t = _tick(mod, monkeypatch, fails=("scanner",))
    assert t.db.meta["scanner_restamp_fail_streak"] == "1"
    assert t.db.meta["last_scanner_version"] == LAST_SCANNER
    assert t.db.meta["cohort_restamp_fail_streak"] == "0"
    assert t.db.meta["last_cohort_version"] == NEW_COHORT
    assert t.db.meta["last_bot_hashes_version"] == NEW_HASHES
    assert t.ran("forward")
    assert "scanner_restamp FAILED" in t.health["message"]


def test_all_three_failing_still_advances_the_forward_pass(mod, monkeypatch):
    t = _tick(mod, monkeypatch, fails=("cohort", "scanner", "bot_hashes"))
    for trigger in ("cohort", "scanner", "bot_hashes"):
        assert t.db.meta[f"{trigger}_restamp_fail_streak"] == "1"
        assert f"{trigger}_restamp FAILED" in t.health["message"], (
            "walker_health must name every failing trigger; 'one of them is "
            "sick' is not actionable"
        )
    assert t.ran("forward")
    assert t.db.meta["last_classified_ts"] == str(NOW)
    assert t.db.meta["last_cohort_version"] == LAST_COHORT
    assert t.db.meta["last_scanner_version"] == LAST_SCANNER
    assert t.db.meta["last_bot_hashes_version"] == OLD_HASHES
    assert t.health["ok"] is False


def test_ledger_is_written_before_each_trigger_runs(mod, monkeypatch):
    t = _tick(mod, monkeypatch, fails=("cohort", "scanner", "bot_hashes"))
    for trigger in ("cohort", "scanner", "bot_hashes"):
        i_ledger = t.meta_index(f"{trigger}_restamp_fail_streak")
        i_work = t.index(trigger)
        assert i_ledger >= 0 and i_work >= 0
        assert i_ledger < i_work, (
            f"{trigger}: the attempt must be recorded BEFORE the UPDATE, or a "
            "statement_timeout or hard kill leaves no trace and the next tick "
            "repeats it"
        )


def test_deferral_is_per_trigger(mod, monkeypatch):
    meta = dict(BASE_META)
    meta["cohort_restamp_fail_streak"] = 2
    meta["cohort_restamp_next_attempt_ts"] = NOW + 420
    t = _tick(mod, monkeypatch, meta=meta, fails=("cohort",))

    assert not t.ran("cohort"), "inside its window the cohort UPDATE is skipped"
    assert t.ran("scanner") and t.ran("bot_hashes"), (
        "a deferred cohort must not defer its siblings"
    )
    assert t.db.meta["cohort_restamp_fail_streak"] == "2", "streak unchanged"
    assert "cohort_restamp DEFERRED" in t.health["message"]
    assert "retry_in=420s" in t.health["message"]
    assert t.health["ok"] is False


def test_success_clears_only_that_triggers_ledger(mod, monkeypatch):
    meta = dict(BASE_META)
    meta["cohort_restamp_fail_streak"] = 3
    meta["cohort_restamp_next_attempt_ts"] = NOW - 1
    meta["scanner_restamp_fail_streak"] = 1
    meta["scanner_restamp_next_attempt_ts"] = NOW + 600
    t = _tick(mod, monkeypatch, meta=meta, fails=())

    assert t.ran("cohort")
    assert t.db.meta["cohort_restamp_fail_streak"] == "0"
    assert t.db.meta["cohort_restamp_next_attempt_ts"] == "0"
    assert t.db.meta["last_cohort_version"] == NEW_COHORT
    # the scanner's unrelated deferral is untouched
    assert t.db.meta["scanner_restamp_fail_streak"] == "1"
    assert not t.ran("scanner")


def test_backoff_schedule_is_shared_and_capped(mod, monkeypatch):
    assert [mod._restamp_backoff_secs(n) for n in range(1, 7)] == [
        300, 600, 1200, 2400, 3600, 3600,
    ]


def test_persistent_cohort_failure_attempts_4_times_in_twelve_ticks(
        mod, monkeypatch):
    """The 06:43 loop, bounded. Pre-change: 12 attempts, 12 dead ticks."""
    meta = dict(BASE_META)
    attempts = []
    for i in range(12):
        now = NOW + i * 300
        t = _tick(mod, monkeypatch, now=now, meta=meta, fails=("cohort",))
        meta = dict(t.db.meta)
        if t.ran("cohort"):
            attempts.append(now - NOW)
        assert t.ran("forward"), "every tick records forward progress"
        assert meta["last_classified_ts"] == str(now)
    assert attempts == [0, 300, 900, 2100], f"got {attempts}"
    assert meta["cohort_restamp_fail_streak"] == "4"
    assert meta["last_cohort_version"] == LAST_COHORT


# ── 5. the cohort window is the days that advanced ─────────────────────
def _ts(day, end=False):
    t = datetime.time.max if end else datetime.time.min
    return int(datetime.datetime.combine(day, t).timestamp())


def test_cohort_window_covers_only_the_advanced_days(mod, monkeypatch):
    t = _tick(mod, monkeypatch)
    assert t.ran("read_cohort_window_narrow"), (
        "the narrowed window query must be issued when a last version exists"
    )
    assert t.params("read_cohort_window_narrow") == [LAST_COHORT]
    assert not t.ran("read_cohort_window_full"), (
        "MIN..MAX of the whole table is what blew the 25s timeout at 06:43"
    )
    p = t.params("cohort")
    assert p[0] == _ts(COHORT_ADVANCED[0])
    assert p[1] == _ts(COHORT_ADVANCED[1], end=True)


def test_cohort_window_falls_back_to_full_range_on_first_run(
        mod, monkeypatch):
    meta = dict(BASE_META)
    meta["last_cohort_version"] = ""
    t = _tick(mod, monkeypatch, meta=meta)
    assert not t.ran("read_cohort_window_narrow")
    assert t.ran("read_cohort_window_full")
    p = t.params("cohort")
    assert p[0] == _ts(COHORT_FULL[0])
    assert p[1] == _ts(COHORT_FULL[1], end=True)


def test_cohort_window_falls_back_when_narrow_query_finds_nothing(
        mod, monkeypatch):
    """Conservative on purpose: missing a cohort-day leaves real bot rows
    unstamped, which is worse than re-stamping ones already done."""
    t = _tick(mod, monkeypatch, cohort_narrow=(None, None))
    assert t.ran("read_cohort_window_narrow")
    assert t.ran("read_cohort_window_full")
    p = t.params("cohort")
    assert p[0] == _ts(COHORT_FULL[0])


def test_healthy_tick_reports_ok_and_advances_everything(mod, monkeypatch):
    t = _tick(mod, monkeypatch, fails=())
    assert t.health["ok"] is True
    assert "FAILED" not in (t.health["message"] or "")
    assert "DEFERRED" not in (t.health["message"] or "")
    assert t.db.meta["last_cohort_version"] == NEW_COHORT
    assert t.db.meta["last_scanner_version"] == NEW_SCANNER
    assert t.db.meta["last_bot_hashes_version"] == NEW_HASHES
    assert t.db.meta["last_classified_ts"] == str(NOW)
