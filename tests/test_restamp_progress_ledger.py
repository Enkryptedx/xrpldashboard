"""The bot-hashes re-stamp records progress BEFORE it works, and backs off.

WHAT BROKE (2026-12-12 01:38 ET). `is_bot_writer`'s TRUE-only bot-hashes
re-stamp (section 5c) published its progress only by writing
`last_bot_hashes_version` AFTER its UPDATE committed, and the UPDATE raised
through `run()` on failure. So a statement_timeout produced:

  * no `last_bot_hashes_version` advance  -> next tick rebuilt the identical
    statement from the identical `from` fingerprint (observed: dec149a4f0a6
    on all 40 consecutive failures),
  * no forward pass, because the exception aborted the whole tick -> no
    `last_classified_ts` advance either.

Forty ticks, three and a half hours, every one burning the full 25s
statement_timeout, and nothing anywhere recording that any of it happened.
The walker could not escape by itself and could not be slowed down.

WHAT THIS TEST PINS. The commit it guards separates "we are attempting this"
from "we completed this":

 1. The attempt ledger is written BEFORE the UPDATE is issued, on
    `set_classification_meta`'s own committed connection -- so a
    statement_timeout, an exception, or a hard kill mid-UPDATE (where no
    `except` branch ever runs) still leaves the attempt recorded.
 2. A failed re-stamp no longer aborts the tick: the forward pass runs and
    `last_classified_ts` advances, so a bad re-stamp costs coverage of one
    surface instead of all progress.
 3. `last_bot_hashes_version` is NOT advanced on failure -- the loop is broken
    by the ledger, never by pretending the rows got stamped.
 4. Consecutive failures back off (300, 600, 1200, 2400, 3600s, capped), and a
    tick inside the deferral window SKIPS the UPDATE instead of re-running it.
    Over twelve 5-minute ticks of a persistent failure that is 4 attempts, not
    12. This is the discriminating case: pre-change code attempts on every
    tick forever.
 5. The backoff is keyed on the consecutive-failure streak, NOT on the
    fingerprint. `page_view_bot_hashes` is day-scoped, so the `to` fingerprint
    changes nearly every cycle; a per-fingerprint counter would reset to 1
    every tick and back off never. The streak test feeds a DIFFERENT
    fingerprint on each failing tick on purpose.
 6. Success clears the whole ledger and advances the version; a tick that
    discovers the work is no longer owed clears it too, so a stale deferral
    cannot outlive its failure.
 7. The forward window is clamped to FORWARD_MAX_WINDOW_SECS after a long
    outage, and `last_classified_ts` is set to the end of what was actually
    classified rather than to `now` -- the advance stays honest and the
    catch-up is monotonic. Dormant in steady state.

HERMETIC. `run()` is driven against a fake `db` module and a fake connection
that records every statement in order; no DATABASE_URL, no sockets, no real
queries. The fake stores meta values as TEXT the way the real
`page_view_classification_meta` column does, so the reader is exercised
against the same types production hands it.

The fake connection also offers `transaction()`, so this test keeps working
once the sibling work_mem branch wraps the same UPDATE in `conn.transaction()`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "scripts", "is_bot_writer.py")

# Fragments that identify the statements this test reasons about.
RESTAMP_UPDATE = "SET is_bot = TRUE"
FORWARD_UPDATE = "SET is_bot = CASE WHEN"


class SimulatedTimeout(Exception):
    """Stands in for psycopg.errors.QueryCanceled (statement_timeout)."""


def _load_module():
    """Load scripts/is_bot_writer.py under a private module name."""
    spec = importlib.util.spec_from_file_location("is_bot_writer_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
        self.conn.events.append(("sql", flat, list(params or [])))

        if RESTAMP_UPDATE in flat and "page_view_bot_hashes" in flat:
            if self.conn.restamp_fails:
                raise SimulatedTimeout(
                    "canceling statement due to statement timeout"
                )
            self.rowcount = 7
            return
        if FORWARD_UPDATE in flat:
            self.rowcount = 3
            return
        if "MD5(" in flat:
            self._row = (self.conn.bot_hashes_fingerprint,)
            return
        if "MAX(classified_at)" in flat or "MAX(confirmed_at)" in flat:
            self._row = (None,)  # cohort / scanner triggers stay quiet
            return
        if "MIN(ts) FROM page_views WHERE is_bot IS NULL" in flat:
            self._row = (None,)
            return
        if "SELECT COUNT(*)" in flat:
            self._row = (0,)
            return
        self._row = (None,)

    def fetchone(self):
        return self._row


class FakeConn:
    """Autocommit-shaped connection: records statements, can fail the one."""

    def __init__(self, events, fingerprint, restamp_fails):
        self.events = events
        self.bot_hashes_fingerprint = fingerprint
        self.restamp_fails = restamp_fails
        self.closed = False
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    @contextlib.contextmanager
    def transaction(self):
        # Forward-compatibility with the sibling work_mem change.
        self.events.append(("txn", "BEGIN", []))
        yield self

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeDb:
    """Minimal stand-in for db.py. Meta values are stored as TEXT."""

    BOT_CLASSIFIER_VERSION = 6
    BOT_PATH_PATTERNS = ("%/.env%", "%wp-login%")
    BOT_UA_PATTERNS = ("%bingbot%",)

    def __init__(self, events, meta, fingerprint, restamp_fails):
        self.events = events
        self.meta = {k: str(v) for k, v in meta.items()}
        self.fingerprint = fingerprint
        self.restamp_fails = restamp_fails
        self.health = []
        self.heartbeats = 0
        self.conn = None

    # ── surface used by run() ──────────────────────────────────────────
    def pg_available(self):
        return True

    def write_walker_health_start(self, name, cadence_seconds=None):
        self.events.append(("health_start", name, []))

    def write_walker_health_end(self, name, ok=None, message=None):
        self.health.append({"ok": ok, "message": message})
        self.events.append(("health_end", f"ok={ok}", []))

    def ensure_is_bot_schema(self):
        pass

    def refresh_bot_hash_tables(self):
        pass

    def get_classification_meta(self, keys=None):
        return dict(self.meta)

    def set_classification_meta(self, updates):
        self.events.append(("meta", ",".join(sorted(updates)), []))
        for key, value in updates.items():
            self.meta[key] = str(value)

    def write_heartbeat(self, name):
        self.heartbeats += 1

    def rpc_loop_safe_pg_connect(self):
        self.conn = FakeConn(self.events, self.fingerprint, self.restamp_fails)
        return self.conn


class FakeTime:
    """Frozen wall clock; monotonic stays real so durations still log."""

    def __init__(self, now, real_time):
        self._now = now
        self._real = real_time

    def time(self):
        return self._now

    def monotonic(self):
        return self._real.monotonic()

    def sleep(self, _secs):  # never slept in these paths; guard anyway
        raise AssertionError("run() must not sleep in this test")


class Tick:
    """One driven run() with its recorded statements and resulting meta."""

    def __init__(self, db, events):
        self.db = db
        self.events = events

    @property
    def sql(self):
        return [e[1] for e in self.events if e[0] == "sql"]

    @property
    def meta_writes(self):
        return [e[1] for e in self.events if e[0] == "meta"]

    def sql_params(self, fragment):
        for kind, flat, params in self.events:
            if kind == "sql" and fragment in flat:
                return params
        return None

    def index_of_sql(self, fragment):
        for i, (kind, flat, _p) in enumerate(self.events):
            if kind == "sql" and fragment in flat:
                return i
        return -1

    def index_of_meta(self, key):
        for i, (kind, label, _p) in enumerate(self.events):
            if kind == "meta" and key in label:
                return i
        return -1

    def ran_restamp(self):
        return any(
            RESTAMP_UPDATE in s and "page_view_bot_hashes" in s for s in self.sql
        )

    def ran_forward_pass(self):
        return any(FORWARD_UPDATE in s for s in self.sql)

    @property
    def health(self):
        return self.db.health[-1]


def _tick(mod, monkeypatch, *, now, meta, fingerprint, restamp_fails):
    """Drive one run() with a frozen clock and the given starting meta."""
    import time as real_time

    events = []
    fake_db = FakeDb(events, meta, fingerprint, restamp_fails)
    monkeypatch.setattr(mod, "db", fake_db)
    monkeypatch.setattr(mod, "time", FakeTime(now, real_time))
    mod.run()
    return Tick(fake_db, events)


STEADY_META = {
    "last_classified_ts": 1_765_000_000,
    "last_classifier_version": 6,
    "last_cohort_version": "",
    "last_scanner_version": "",
    "last_bot_hashes_version": "dec149a4f0a6old",
    "backfill_complete": "true",
}
NOW = 1_765_000_300  # one cadence after last_classified_ts


@pytest.fixture
def mod():
    return _load_module()


# ── 1. the ledger is written before the work ───────────────────────────
def test_attempt_ledger_is_written_before_the_update(mod, monkeypatch):
    t = _tick(
        mod, monkeypatch, now=NOW, meta=STEADY_META,
        fingerprint="newfingerprint01", restamp_fails=True,
    )
    i_ledger = t.index_of_meta("bot_hashes_restamp_fail_streak")
    i_update = t.index_of_sql(RESTAMP_UPDATE)
    assert i_ledger >= 0, "no attempt ledger was written at all"
    assert i_update >= 0, "the re-stamp UPDATE was never issued"
    assert i_ledger < i_update, (
        "the attempt must be recorded BEFORE the UPDATE; recorded after, a "
        "statement_timeout or a hard kill leaves no trace and the next tick "
        "repeats the identical statement"
    )
    assert t.db.meta["bot_hashes_restamp_fail_streak"] == "1"
    assert t.db.meta["bot_hashes_restamp_next_attempt_ts"] == str(NOW + 300)
    assert t.db.meta["bot_hashes_restamp_attempt_version"] == "newfingerprint01"


# ── 2. a failed re-stamp no longer costs the whole tick ────────────────
def test_restamp_timeout_does_not_abort_the_tick(mod, monkeypatch):
    t = _tick(
        mod, monkeypatch, now=NOW, meta=STEADY_META,
        fingerprint="newfingerprint01", restamp_fails=True,
    )
    assert t.ran_forward_pass(), (
        "the forward pass must still run after a failed re-stamp -- this is "
        "the progress that froze for 40 ticks"
    )
    assert t.db.meta["last_classified_ts"] == str(NOW)
    assert t.db.heartbeats >= 1
    # Loud, not swallowed.
    assert t.health["ok"] is False
    assert "bot_hashes_restamp FAILED" in t.health["message"]


# ── 3. failure never advances the version ──────────────────────────────
def test_version_is_not_advanced_on_failure(mod, monkeypatch):
    t = _tick(
        mod, monkeypatch, now=NOW, meta=STEADY_META,
        fingerprint="newfingerprint01", restamp_fails=True,
    )
    assert t.db.meta["last_bot_hashes_version"] == "dec149a4f0a6old", (
        "advancing the version on failure would escape the loop by silently "
        "dropping bot coverage for those rows"
    )


# ── 4. backoff, and the deferred tick that does not re-run the work ────
def test_backoff_schedule_doubles_to_an_hourly_ceiling(mod, monkeypatch):
    assert [mod._restamp_backoff_secs(n) for n in range(1, 8)] == [
        300, 600, 1200, 2400, 3600, 3600, 3600,
    ]


def test_tick_inside_the_deferral_window_skips_the_update(mod, monkeypatch):
    meta = dict(STEADY_META)
    meta["bot_hashes_restamp_fail_streak"] = 1
    meta["bot_hashes_restamp_next_attempt_ts"] = NOW + 240
    t = _tick(
        mod, monkeypatch, now=NOW, meta=meta,
        fingerprint="newfingerprint02", restamp_fails=True,
    )
    assert not t.ran_restamp(), (
        "inside the deferral window the UPDATE must not be issued at all"
    )
    assert t.ran_forward_pass(), "the rest of the tick still has to run"
    assert t.db.meta["bot_hashes_restamp_fail_streak"] == "1", "streak unchanged"
    assert t.health["ok"] is False
    assert "bot_hashes_restamp DEFERRED" in t.health["message"]
    assert "retry_in=240s" in t.health["message"]


def test_persistent_failure_attempts_4_times_in_twelve_ticks(mod, monkeypatch):
    """The discriminating case: pre-change code attempts on all 12 ticks.

    A DIFFERENT fingerprint is fed on every tick on purpose -- that is what
    production does (ip_day_hash is day-scoped), and it is what a backoff
    keyed on the fingerprint instead of the streak would be defeated by.
    """
    meta = dict(STEADY_META)
    attempts = []
    for i in range(12):
        now = NOW + i * 300
        t = _tick(
            mod, monkeypatch, now=now, meta=meta,
            fingerprint=f"fingerprint{i:04d}", restamp_fails=True,
        )
        meta = dict(t.db.meta)
        if t.ran_restamp():
            attempts.append(now - NOW)
        # every single tick records forward progress regardless
        assert t.db.meta["last_classified_ts"] == str(now)

    assert attempts == [0, 300, 900, 2100], (
        f"expected attempts at 0/300/900/2100s, got {attempts}"
    )
    assert meta["bot_hashes_restamp_fail_streak"] == "4"
    assert meta["last_bot_hashes_version"] == "dec149a4f0a6old"


# ── 5/6. success clears the ledger; so does work no longer owed ─────────
def test_success_clears_the_ledger_and_advances_the_version(mod, monkeypatch):
    meta = dict(STEADY_META)
    meta["bot_hashes_restamp_fail_streak"] = 3
    meta["bot_hashes_restamp_next_attempt_ts"] = NOW - 1
    meta["bot_hashes_restamp_attempt_version"] = "stalefingerprint"
    t = _tick(
        mod, monkeypatch, now=NOW, meta=meta,
        fingerprint="freshfingerprint", restamp_fails=False,
    )
    assert t.ran_restamp()
    assert t.db.meta["last_bot_hashes_version"] == "freshfingerprint"
    assert t.db.meta["bot_hashes_restamp_fail_streak"] == "0"
    assert t.db.meta["bot_hashes_restamp_next_attempt_ts"] == "0"
    assert t.db.meta["bot_hashes_restamp_attempt_version"] == ""
    assert t.health["ok"] is True


def test_ledger_is_cleared_when_the_work_is_no_longer_owed(mod, monkeypatch):
    meta = dict(STEADY_META)
    meta["bot_hashes_restamp_fail_streak"] = 2
    meta["bot_hashes_restamp_next_attempt_ts"] = NOW + 900
    t = _tick(
        mod, monkeypatch, now=NOW, meta=meta,
        fingerprint=STEADY_META["last_bot_hashes_version"], restamp_fails=True,
    )
    assert not t.ran_restamp(), "nothing is owed when the fingerprint matches"
    assert t.db.meta["bot_hashes_restamp_fail_streak"] == "0"
    assert t.db.meta["bot_hashes_restamp_next_attempt_ts"] == "0"
    assert t.health["ok"] is True, "a cleared ledger is not a degraded state"


# ── 7. the forward window is clamped, and the advance is honest ────────
def test_forward_window_is_clamped_after_a_long_outage(mod, monkeypatch):
    meta = dict(STEADY_META)
    outage_secs = 5 * 3600
    now = int(STEADY_META["last_classified_ts"]) + outage_secs
    t = _tick(
        mod, monkeypatch, now=now, meta=meta,
        fingerprint=STEADY_META["last_bot_hashes_version"], restamp_fails=False,
    )
    params = t.sql_params(FORWARD_UPDATE)
    ts_start, ts_end = params[-2], params[-1]
    expected_start = int(STEADY_META["last_classified_ts"]) - mod.FORWARD_OVERLAP_SECS
    assert ts_start == expected_start
    assert ts_end - ts_start == mod.FORWARD_MAX_WINDOW_SECS, (
        "one tick must not run the bidirectional ELSE NULL arm across hours "
        "of history -- see the LANDMINE WARNING in run()"
    )
    assert ts_end < now
    assert t.db.meta["last_classified_ts"] == str(ts_end), (
        "last_classified_ts must name what was actually classified, never now"
    )
    assert "catching up" in t.health["message"]
    assert t.health["ok"] is True


def test_clamp_is_dormant_in_steady_state(mod, monkeypatch):
    t = _tick(
        mod, monkeypatch, now=NOW, meta=STEADY_META,
        fingerprint=STEADY_META["last_bot_hashes_version"], restamp_fails=False,
    )
    params = t.sql_params(FORWARD_UPDATE)
    assert params[-1] == NOW, "steady-state behaviour is unchanged"
    assert t.db.meta["last_classified_ts"] == str(NOW)
    assert "catching up" not in (t.health["message"] or "")
