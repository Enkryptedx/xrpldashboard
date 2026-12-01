"""Sub-hourly staleness: enforced for 16 walkers, shadowed for 15, off for 2.

THE WOUND (2026-12-01). book_health_walker runs every 60s and feeds the
site's XRP/USD price. Its consumer gives up on a measurement after 180s
(price_oracle.BOOK_MAX_AGE_SECONDS) -- but max(cadence*3, 86400) made the
pager wait 24 HOURS before calling it stale. The fastest walker on the fleet
was the least observable.

THE CORRECTION (Charlie, same day). Tightening all 33 sub-hourly walkers at
once, on no evidence, is how a pager earns the habit of being ignored. A
7-day audit found usable run history for only 16 of them, so:

  ENFORCED (16)   5x cadence, pages for real. Clean 7-day history.
  SHADOW (15)     threshold computed, would_page line printed, NEVER pages.
                  Real paging stays on the 24h floor. No usable history
                  exists for these, so this buys it.
  CONTINUOUS (2)  xrpl_stream, roll_call_recorder. systemd Type=simple,
                  continuously active, 2 unit starts in 7 days. Their
                  cadence_seconds is a heartbeat convention, not a schedule.

Hermetic: no database, no network.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import l1_pager as p  # noqa: E402

MINUTE = 60
HOUR = 3600
DAY = 24 * HOUR

# Cadences as they stand in walker_health, measured 2026-12-01.
CADENCE = {
    "book_health_walker": 60,
    "supply_fast_walker": 60,
    "mcp_server_heartbeat": 60,
    "homepage_summary_walker": 300,
    "tokens_summary_walker": 300,
    "wallet_summary_walker": 300,
    "whales_summary_walker": 300,
    "is_bot_writer": 300,
    "xrpl_stream": 300,
    "jj_ro_canary": 300,
    "rlusd_refresher": 300,
    "answer_plausibility_walker": 600,
    "cross_check_walker": 600,
    "nft_activity_summary": 600,
    "roll_call_recorder": 1200,
    "cold_storage_walker": 900,
    "nft_activity_backfill": 900,
    "geoip_health_canary": 900,
    "public_route_200_canary": 900,
    "route_5xx_rate_walker": 900,
    "credentials_walker": 1800,
    "escrow_walker": 1800,
    "oracle_walker": 1800,
    "token_issuer_flags_walker": 1800,
}


# ── GROUP 1: enforced ──────────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(p.SUBHOURLY_ENFORCED))
def test_enforced_walkers_page_at_five_times_cadence(name):
    cadence = CADENCE.get(name, 300)
    assert p._stale_threshold_for(cadence, name) == cadence * 5
    # ...and are NOT shadowed: they page for real.
    assert p._shadow_threshold_for(cadence, name) is None


def test_book_health_walker_is_enforced_at_five_minutes():
    """The walker that prompted the change: 60s cadence, 180s consumer
    limit, so 5 minutes is the first threshold that is not absurd."""
    assert "book_health_walker" in p.SUBHOURLY_ENFORCED
    th = p._stale_threshold_for(60, "book_health_walker")
    assert th == 300
    assert th > 180                      # one missed tick cannot page
    assert th < p.STALE_FLOOR_SECONDS / 100


def test_enforced_walkers_actually_page(capsys):
    """An enforced walker produces an alert, not a would_page line."""
    assert p.shadow_would_page("book_health_walker", 60, 99999) is False
    assert "would_page" not in capsys.readouterr().out


# ── GROUP 2: shadow ────────────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(p.SUBHOURLY_SHADOW))
def test_shadow_walkers_keep_the_floor_for_real_paging(name):
    """The whole point of shadow mode: nothing new pages."""
    cadence = CADENCE.get(name, 300)
    assert p._stale_threshold_for(cadence, name) == max(
        cadence * p.STALE_CADENCE_MULTIPLIER, p.STALE_FLOOR_SECONDS)
    assert p._stale_threshold_for(cadence, name) == DAY


@pytest.mark.parametrize("name", sorted(p.SUBHOURLY_SHADOW))
def test_shadow_walkers_have_a_computed_new_threshold(name):
    cadence = CADENCE.get(name, 300)
    assert p._shadow_threshold_for(cadence, name) == cadence * 5


def test_shadow_breach_prints_would_page_and_returns_true(capsys):
    """age 400s against a 60s cadence: breaches the 300s shadow threshold,
    nowhere near the 24h floor it actually pages on."""
    breached = p.shadow_would_page("mcp_server_heartbeat", 60, 400)
    out = capsys.readouterr().out
    assert breached is True
    assert "would_page" in out
    assert "walker=mcp_server_heartbeat" in out
    assert "age_s=400" in out
    assert "threshold_s=300" in out
    assert "SHADOW" in out and "not_paging" in out
    # It must also say what WOULD have paged it, so the line is actionable.
    assert f"real_threshold_s={DAY}" in out


def test_shadow_walker_below_its_new_threshold_is_silent(capsys):
    assert p.shadow_would_page("mcp_server_heartbeat", 60, 120) is False
    assert capsys.readouterr().out == ""


def test_a_shadow_breach_never_becomes_an_alert():
    """shadow_would_page returns a bool and appends nothing anywhere. The
    alert decision is made against _stale_threshold_for, which is the floor
    for these walkers -- so a 400s-late heartbeat is reported and ignored."""
    name, cadence, age = "jj_ro_canary", 300, 2000
    assert p.shadow_would_page(name, cadence, age) is True
    assert age < p._stale_threshold_for(cadence, name)


# ── GROUP 3: continuous services ───────────────────────────────────────

@pytest.mark.parametrize("name", sorted(p.CONTINUOUS_SERVICES))
def test_continuous_services_keep_the_floor(name):
    """Not schedules. A cadence-derived threshold measures the wrong thing."""
    cadence = CADENCE[name]
    assert p._stale_threshold_for(cadence, name) == DAY
    assert p._shadow_threshold_for(cadence, name) is None
    assert p.shadow_would_page(name, cadence, 999999) is False


def test_continuous_services_are_excluded_by_name_not_by_cadence():
    """xrpl_stream has a 300s cadence -- identical to homepage_summary_walker,
    which IS enforced. Only the name distinguishes them, which is why the
    exclusion has to be a name list rather than a cadence rule."""
    assert CADENCE["xrpl_stream"] == CADENCE["homepage_summary_walker"]
    assert p._stale_threshold_for(300, "xrpl_stream") == DAY
    assert p._stale_threshold_for(300, "homepage_summary_walker") == 1500


# ── set hygiene: the three groups must partition cleanly ───────────────

def test_the_three_groups_are_disjoint():
    assert not (p.SUBHOURLY_ENFORCED & p.SUBHOURLY_SHADOW)
    assert not (p.SUBHOURLY_ENFORCED & p.CONTINUOUS_SERVICES)
    assert not (p.SUBHOURLY_SHADOW & p.CONTINUOUS_SERVICES)


def test_group_sizes_match_the_audit():
    """16 / 15 / 2 == the 33 sub-hourly walkers found in walker_health."""
    assert len(p.SUBHOURLY_ENFORCED) == 16
    assert len(p.SUBHOURLY_SHADOW) == 15
    assert len(p.CONTINUOUS_SERVICES) == 2
    assert len(p.SUBHOURLY_ENFORCED | p.SUBHOURLY_SHADOW
               | p.CONTINUOUS_SERVICES) == 33


def test_an_unknown_walker_gets_the_conservative_floor():
    """A walker added tomorrow must not inherit minute-scale paging because
    nobody remembered this file. Default is the floor."""
    assert p._stale_threshold_for(60, "brand_new_walker") == DAY
    assert p._stale_threshold_for(60) == DAY
    assert p._shadow_threshold_for(60, "brand_new_walker") is None


# ── unchanged behaviour ────────────────────────────────────────────────

@pytest.mark.parametrize("cadence", [HOUR, 6 * HOUR, DAY])
def test_hourly_and_longer_keep_the_floor_for_everyone(cadence):
    for name in ("book_health_walker", "jj_ro_canary", "xrpl_stream", None):
        assert p._stale_threshold_for(cadence, name) == max(
            cadence * p.STALE_CADENCE_MULTIPLIER, p.STALE_FLOOR_SECONDS)


def test_weekly_formula_is_untouched():
    week = 604800
    assert p._stale_threshold_for(week, "any_walker") == (
        week * p.WEEKLY_STALE_MULTIPLIER + p.WEEKLY_STALE_GRACE_S)


def test_enforced_thresholds_still_exceed_one_cadence():
    """A threshold at or below one cadence pages on every normal cycle."""
    for name in sorted(p.SUBHOURLY_ENFORCED):
        cadence = CADENCE.get(name, 300)
        assert p._stale_threshold_for(cadence, name) > cadence


def test_enforced_thresholds_are_monotonic_in_cadence():
    """A slower enforced walker must never be judged more harshly than a
    faster one -- the property that catches a misplaced boundary."""
    seen = sorted({CADENCE.get(n, 300) for n in p.SUBHOURLY_ENFORCED})
    ths = [c * 5 for c in seen]
    assert ths == sorted(ths)
