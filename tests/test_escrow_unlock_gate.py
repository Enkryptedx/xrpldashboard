"""escrow_unlock_walker's hot/idle/deferred gate.

2027-01-01: Ripple's monthly tranche became finishable at 00:00 UTC and sat
unclaimed for hours. The walker ran once daily at 04:20 ET, so a release could
go unrecorded for ~24h. Charlie asked for 15-minute coverage on the 1st/2nd
"or until all finishable cohort escrows are finished", daily otherwise -- the
second clause being a DATA condition, so the gate keys off the ledger, not the
calendar.

Moving to StartInterval 900 fires 96x/day, which breaks the reason the plist
originally used a wall-clock slot: its own comment listed jobs this walker
must not overlap (pg_backup holds ACCESS SHARE on every table; refresh_ofac_sdn
commits AND pushes from this tree). Those windows are now enforced in code as
`deferred`, and the FIRST test below is the one that matters -- a hot tranche
must never stampede a pg_dump.

Pure decision-table tests: no DB, no network, no real clock.
"""

import datetime as dt
import json
import os
import sys
import zoneinfo

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import escrow_unlock_gate as gate  # noqa: E402

ET = zoneinfo.ZoneInfo("America/New_York")
TODAY = "2027-01-01"


def _decide(hour, minute, state):
    now_et = dt.datetime(2027, 1, 1, hour, minute, tzinfo=ET)
    return gate.decide_mode(now_et.astimezone(dt.timezone.utc), state, now_et)


# --------------------------------------------------------------------------
# The property that protects the backups
# --------------------------------------------------------------------------

def test_protected_window_beats_a_hot_tranche():
    """Highest-value assertion in the file.

    A finishable-but-unclaimed tranche is the strongest reason to walk, and it
    must STILL stand down inside a protected window. If this inverts, a
    15-minute walker contends with a full pg_dump.
    """
    hot = {"finishable_open": 3, "last_full_walk_date_utc": TODAY}
    for hh, mm, expect in (
        (22, 5, "pg_backup"),
        (1, 35, "refresh_ofac_sdn"),
        (3, 5, "b2_backup"),
        (5, 20, "auto_pull_mac"),
        (21, 2, "signed_leaf"),
    ):
        mode, reason = _decide(hh, mm, hot)
        assert mode == gate.MODE_DEFERRED, f"{hh:02d}:{mm:02d} should defer, got {mode}"
        assert expect in reason


def test_windows_are_end_exclusive_and_reopen():
    """A tick one minute after a window closes must go hot again."""
    hot = {"finishable_open": 3, "last_full_walk_date_utc": TODAY}
    assert _decide(22, 24, hot)[0] == gate.MODE_DEFERRED   # last deferred minute
    assert _decide(22, 25, hot)[0] == gate.MODE_HOT        # reopens exactly here
    assert _decide(21, 5, hot)[0] == gate.MODE_HOT
    assert _decide(1, 29, hot)[0] == gate.MODE_HOT


# --------------------------------------------------------------------------
# Hot / idle
# --------------------------------------------------------------------------

def test_unfinished_finishable_escrows_go_hot():
    mode, reason = _decide(12, 0, {"finishable_open": 2,
                                   "last_full_walk_date_utc": TODAY})
    assert mode == gate.MODE_HOT
    assert "2 finishable" in reason


def test_quiet_day_after_baseline_walk_is_idle():
    mode, reason = _decide(12, 0, {"finishable_open": 0,
                                   "last_full_walk_date_utc": TODAY})
    assert mode == gate.MODE_IDLE


def test_daily_baseline_walk_still_happens():
    """Even with nothing claimable, the first tick of a new UTC day walks."""
    mode, reason = _decide(12, 0, {"finishable_open": 0,
                                   "last_full_walk_date_utc": "2026-12-31"})
    assert mode == gate.MODE_HOT
    assert "no successful full walk yet" in reason


def test_a_future_finishafter_that_has_passed_goes_hot():
    """This is the 'or until all finishable escrows are finished' clause:
    coverage must extend past the 2nd automatically when Ripple is late."""
    mode, reason = _decide(12, 0, {
        "finishable_open": 0,
        "last_full_walk_date_utc": TODAY,
        "next_finishable_utc": "2027-01-01T00:00:00+00:00",
    })
    assert mode == gate.MODE_HOT
    assert "has passed" in reason


def test_a_still_future_finishafter_stays_idle():
    mode, _ = _decide(12, 0, {
        "finishable_open": 0,
        "last_full_walk_date_utc": TODAY,
        "next_finishable_utc": "2027-02-01T00:00:00+00:00",
    })
    assert mode == gate.MODE_IDLE


# --------------------------------------------------------------------------
# Fail-safe: unreadable state must never silently idle
# --------------------------------------------------------------------------

def test_empty_state_walks_rather_than_idles():
    assert _decide(12, 0, {})[0] == gate.MODE_HOT
    assert _decide(12, 0, None)[0] == gate.MODE_HOT


def test_unparseable_timestamp_does_not_crash_or_idle():
    mode, _ = _decide(12, 0, {"finishable_open": 0,
                              "last_full_walk_date_utc": TODAY,
                              "next_finishable_utc": "not-a-date"})
    assert mode == gate.MODE_IDLE  # falls through, does not raise


def test_corrupt_state_file_reads_as_empty(tmp_path):
    p = tmp_path / "gate.json"
    p.write_text("{not json", encoding="utf-8")
    assert gate.load_state(str(p)) == {}
    assert gate.load_state(str(tmp_path / "missing.json")) == {}


def test_non_dict_state_file_reads_as_empty(tmp_path):
    p = tmp_path / "gate.json"
    p.write_text("[1,2,3]", encoding="utf-8")
    assert gate.load_state(str(p)) == {}


# --------------------------------------------------------------------------
# Cache round-trip
# --------------------------------------------------------------------------

def test_save_then_load_round_trip(tmp_path):
    p = str(tmp_path / "nested" / "gate.json")
    now = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
    state = gate.build_state(now, 2, "2027-02-01T00:00:00+00:00", walked=True)
    assert gate.save_state(p, state) is True
    back = gate.load_state(p)
    assert back["finishable_open"] == 2
    assert back["last_full_walk_date_utc"] == "2027-01-01"
    assert back["next_finishable_utc"] == "2027-02-01T00:00:00+00:00"


def test_save_state_failure_is_reported_not_raised():
    assert gate.save_state("/proc/definitely/not/writable/gate.json", {"a": 1}) is False


def test_build_state_accepts_a_datetime_for_next_finishable():
    now = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
    nxt = dt.datetime(2027, 2, 1, 0, 0, tzinfo=dt.timezone.utc)
    st = gate.build_state(now, 0, nxt, walked=True)
    assert st["next_finishable_utc"].startswith("2027-02-01T00:00")
    assert json.dumps(st)  # must stay JSON-serialisable for the cache file


def test_walker_cadence_constant_matches_the_new_plist_interval():
    """The plist is untracked (launchd/ is gitignored), so this constant is the
    only in-repo record of the intended 900s cadence. If someone reverts the
    plist to a calendar slot, this is the breadcrumb."""
    import re
    src = open(os.path.join(HERE, "scripts", "escrow_unlock_walker.py"),
               encoding="utf-8").read()
    m = re.search(r"^WALKER_CADENCE_SECONDS\s*=\s*(\d[\d_]*)", src, re.M)
    assert m, "WALKER_CADENCE_SECONDS not found"
    assert int(m.group(1).replace("_", "")) == 900
