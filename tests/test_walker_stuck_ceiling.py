"""walker_stuck threshold ceiling (2026-12-26).

Wound: the Mac lost Wi-Fi at 04:19:55 ET on 2026-12-26. `mpt_snapshot`
(cadence 24h) had started at 03:54 ET and died mid-run with the network,
leaving `last_run_message='run_in_progress'` and `last_run_completed
NULL`. Under the old `max(cadence*3, STUCK_FLOOR_SECONDS)` rule its page
was due at 24h*3 = **72h**, so a daily walker could sit wedged for three
days with nothing saying so. The row's own fields read clean
(`last_run_ok=true`, `consecutive_failures=0`), which is exactly the
shape that reassures a reader, so the threshold was the only thing
standing between the outage and silence.

Fix: clamp the cadence-scaled threshold with STUCK_CEILING_SECONDS (8h).
The scaling stays for short cadences -- cadence*3 still absorbs a slow
tick on a sub-hourly walker -- but it can no longer grow past the point a
human would want to be told.

Locked here:
  1. A 24h-cadence walker's threshold is the ceiling, NOT cadence*3.
     This is the discriminating case: old code returns 259200, new
     returns 28800.
  2. Short cadences are unchanged (the floor still wins).
  3. cadence NULL still gets the bare floor (the paused convention).
  4. The ceiling is strictly below the old 24h value, so a regression
     that restores `max(...)` alone reds this file.
  5. The real mpt_snapshot row shape is stuck under the new rule at an
     age where the old rule still called it healthy.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import l1_pager as p  # noqa: E402


HOUR = 3600


# ── 1. the discriminating case: a daily walker ──────────────────────
def test_daily_cadence_is_capped_at_the_ceiling_not_cadence_times_three():
    """24h cadence: old rule 72h, new rule 8h."""
    daily = 24 * HOUR
    old_rule = max(daily * p.STALE_CADENCE_MULTIPLIER, p.STUCK_FLOOR_SECONDS)
    assert old_rule == 72 * HOUR, "old rule's value, pinned for contrast"

    got = p._stuck_threshold_for(daily)
    assert got == p.STUCK_CEILING_SECONDS
    assert got == 8 * HOUR
    assert got < old_rule, (
        "the whole point: a daily walker must page sooner than 72h"
    )


def test_weekly_cadence_also_capped():
    """A 168h walker would otherwise get a 21-day grace window."""
    weekly = 168 * HOUR
    assert p._stuck_threshold_for(weekly) == p.STUCK_CEILING_SECONDS


# ── 2. short cadences unchanged ─────────────────────────────────────
def test_short_cadences_keep_the_floor():
    """Anything at or below floor/3 still resolves to the bare floor."""
    for cadence_h in (0.02, 0.08, 0.25, 0.5, 1.0, 2.0):
        cadence_s = int(cadence_h * HOUR)
        assert p._stuck_threshold_for(cadence_s) == p.STUCK_FLOOR_SECONDS, (
            f"cadence {cadence_h}h should still use the floor"
        )


def test_mid_range_cadence_scales_until_it_hits_the_ceiling():
    """2.67h..8h/3 is the band where cadence*3 is between floor and ceiling."""
    # 3h cadence -> 9h scaled -> clamped to the 8h ceiling
    assert p._stuck_threshold_for(3 * HOUR) == p.STUCK_CEILING_SECONDS
    # 2.5h cadence -> 7.5h scaled, above the 6h floor, below the ceiling
    assert p._stuck_threshold_for(int(2.5 * HOUR)) == int(7.5 * HOUR)


# ── 3. the paused convention is untouched ───────────────────────────
def test_null_cadence_still_gets_the_bare_floor():
    assert p._stuck_threshold_for(None) == p.STUCK_FLOOR_SECONDS


# ── 4. guard the guard ──────────────────────────────────────────────
def test_ceiling_is_below_the_old_daily_threshold():
    """A regression restoring the bare max() would make this fail."""
    assert p.STUCK_CEILING_SECONDS < 24 * HOUR * p.STALE_CADENCE_MULTIPLIER
    assert p.STUCK_FLOOR_SECONDS <= p.STUCK_CEILING_SECONDS, (
        "a ceiling below the floor would silently disable the floor"
    )


def test_threshold_never_exceeds_the_ceiling_for_any_cadence():
    for cadence_h in (0.02, 1, 6, 24, 168, 720):
        got = p._stuck_threshold_for(int(cadence_h * HOUR))
        assert got <= p.STUCK_CEILING_SECONDS


# ── 5. the actual wounded row ───────────────────────────────────────
def test_mpt_snapshot_shape_is_stuck_under_the_new_rule():
    """mpt_snapshot on 2026-12-26: cadence 24h, run_in_progress, never closed.

    Age 9.6h is after the new 8h ceiling but far short of the old 72h,
    so this single row distinguishes the two rules.
    """
    cadence = 24 * HOUR
    age_s = int(9.6 * HOUR)

    assert p._is_stuck_row(None, "run_in_progress", cadence, age_s) is True

    old_threshold = max(cadence * p.STALE_CADENCE_MULTIPLIER,
                        p.STUCK_FLOOR_SECONDS)
    assert age_s < old_threshold, (
        "under the old rule this same row was still considered healthy"
    )


def test_a_closed_row_is_never_stuck_regardless_of_age():
    """The ceiling must not start flagging rows that completed."""
    import datetime as dt
    completed = dt.datetime(2026, 12, 26, 9, 12, tzinfo=dt.timezone.utc)
    assert p._is_stuck_row(completed, "run_in_progress", 24 * HOUR,
                           int(50 * HOUR)) is False


def test_fossil_rows_still_skipped():
    """>30d stays out, so a decommissioned walker cannot page forever."""
    assert p._is_stuck_row(None, "run_in_progress", 24 * HOUR,
                           int(31 * 24 * HOUR)) is False


def test_non_sentinel_message_is_not_stuck():
    assert p._is_stuck_row(None, "wrote 15198 rows", 24 * HOUR,
                           int(9.6 * HOUR)) is False
