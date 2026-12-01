"""Sub-hourly walkers go stale at 5x cadence, not at the 24-hour floor.

THE WOUND (Charlie, 2026-12-01). book_health_walker runs every 60s and feeds
the site's XRP/USD price. Its consumer gives up on a measurement after 180s
(price_oracle.BOOK_MAX_AGE_SECONDS) -- but the pager's old formula,
max(cadence*3, 86400), waited 24 HOURS before calling it stale. The fastest
walker on the fleet was the least observable: the site would degrade to
pool-only within three minutes while the pager stayed silent for a day.

walker_failing (3 consecutive failures) still fires promptly, so a CRASHING
walker pages quickly. A STOPPED one did not.

The floor is kept at and above 1 hour, where scheduler jitter on a daily or
weekly walker is a real concern. Below an hour it is a blind spot.

Hermetic: no database, no network.
"""
from __future__ import annotations

import importlib

import pytest

P = importlib.import_module("tools.l1_pager")

MINUTE = 60
HOUR = 3600
DAY = 24 * HOUR


# ── the new rule ───────────────────────────────────────────────────────

@pytest.mark.parametrize("cadence,expected", [
    (60, 5 * MINUTE),              # book_health_walker, mcp_server_heartbeat
    (300, 25 * MINUTE),            # homepage_summary_walker, xrpl_stream, ...
    (600, 50 * MINUTE),            # cross_check_walker, ...
    (900, 75 * MINUTE),            # public_route_200_canary, ...
    (1200, 100 * MINUTE),          # roll_call_recorder
    (1800, 150 * MINUTE),          # escrow_walker, oracle_walker, ...
])
def test_sub_hourly_walkers_use_five_times_cadence(cadence, expected):
    assert P._stale_threshold_for(cadence) == expected


def test_book_health_walker_specifically():
    """The walker that prompted the change. 60s cadence, 180s consumer
    limit, so a 5-minute threshold is the first value that is not absurd."""
    threshold = P._stale_threshold_for(60)
    assert threshold == 300
    assert threshold < DAY / 100           # was 86400
    # Still comfortably above the consumer's own tolerance, so a single
    # missed tick cannot page.
    assert threshold > 180


# ── the floor is retained where it earns its place ─────────────────────

@pytest.mark.parametrize("cadence", [HOUR, 6 * HOUR, DAY])
def test_hourly_and_longer_walkers_keep_the_floor(cadence):
    """Unchanged: at an hour or more, 3x cadence floored at 24h."""
    assert P._stale_threshold_for(cadence) == max(
        cadence * P.STALE_CADENCE_MULTIPLIER, P.STALE_FLOOR_SECONDS)


def test_exactly_one_hour_is_on_the_floor_side_of_the_boundary():
    """The boundary is >= 1 hour keeps the floor, so 3600 must NOT become
    5x. An off-by-one here would silently tighten every hourly walker."""
    assert P.SUB_HOURLY_CADENCE_S == HOUR
    assert P._stale_threshold_for(HOUR) == DAY
    assert P._stale_threshold_for(HOUR - 1) == (HOUR - 1) * 5


def test_weekly_formula_is_untouched():
    week = 604800
    assert P._stale_threshold_for(week) == (
        week * P.WEEKLY_STALE_MULTIPLIER + P.WEEKLY_STALE_GRACE_S)
    assert P._stale_threshold_for(30 * DAY) == (
        30 * DAY * P.WEEKLY_STALE_MULTIPLIER + P.WEEKLY_STALE_GRACE_S)


# ── properties that must hold across the whole range ───────────────────

def test_threshold_always_exceeds_one_cadence():
    """A threshold at or below one cadence would page on every normal cycle."""
    for cadence in (1, 30, 60, 300, 900, 3599, HOUR, 6 * HOUR, DAY, 604800):
        assert P._stale_threshold_for(cadence) > cadence, cadence


def test_threshold_is_monotonic_in_cadence():
    """A slower walker must never be judged more harshly than a faster one.

    This is the property that catches a badly placed boundary: the old rule
    was flat at 86400 from 1s to 8h, and a careless fix can easily make a
    3599s walker tolerate LESS lateness than a 3600s one in absolute terms.
    """
    cadences = [1, 30, 60, 120, 300, 600, 900, 1800, 3599, HOUR,
                2 * HOUR, 6 * HOUR, DAY, 604800, 30 * DAY]
    thresholds = [P._stale_threshold_for(c) for c in cadences]
    assert thresholds == sorted(thresholds), list(zip(cadences, thresholds))


def test_no_sub_hourly_threshold_reaches_the_old_floor():
    """The entire point: nothing under an hour waits a day any more."""
    for cadence in (1, 60, 300, 900, 1800, 3599):
        assert P._stale_threshold_for(cadence) < P.STALE_FLOOR_SECONDS
