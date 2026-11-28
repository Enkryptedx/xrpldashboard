"""token_facts_writer: the inserter token_facts never had.

Measured 2026-11-28: token_facts held 16,742 rows sharing ONE
microsecond-identical observed_at of 2026-09-07 00:19:40 UTC, and
`git log -S"token_facts"` across all branches finds no commit that ever
wrote it -- the Sep 7 load came from an out-of-band script that was never
committed. A table populated by something absent from the repo has nobody
to re-run it, and it sat 82 days stale while /tokens ranked on its numbers.

Phase 1 only: trades_30d/trades_90d as rollups over token_volume, insert
pairs newly seen there, recompute decoded_name/ticker_collision. Non-trading
discovery via issuer account_lines is phase 2 and deliberately absent.

The two properties worth protecting here:

  * "no longer exists" is NOT claimable. With phase 2 deferred the writer
    can only prove "no trades inside the window". A real RWA token can hold
    supply for years without a single trade, so those rows are marked
    no_recent_trades, keep their history, and are never deleted.
  * decode and collision behaviour must stay IDENTICAL to /whales, /check
    and /tokens, so the writer delegates to token_naming.decode_currency
    rather than reimplementing a second truth that drifts.

Pure: plan_changes and the fact helpers take their inputs as arguments.
No DB, no network.
"""

import pytest

import token_facts_writer as W


CANON = {
    "_doc": "a non-dict top-level key, which the real registry has",
    "RLUSD": {"brand": "Ripple USD", "canonical_issuers": ["rCANON"]},
    "BTC": {"brand": "Bitcoin", "no_official_xrpl_issuer": True,
            "canonical_issuers": []},
}

RLUSD_HEX = "524C555344000000000000000000000000000000"
JUNK_HEX = "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF"


# ── decode facts delegate to the shared decoder ──────────────────────

def test_a_clean_40hex_decodes_to_its_ticker():
    f = W.decode_facts(RLUSD_HEX)
    assert f["decoded_name"] == "RLUSD"
    assert f["decode_kind"] == "decoded"
    assert f["non_standard_code"] is False


def test_a_short_code_is_not_flagged_non_standard():
    f = W.decode_facts("USD")
    assert f["decode_kind"] == "short"
    assert f["non_standard_code"] is False
    assert f["decoded_name"] is None


def test_an_undecodable_40hex_is_non_standard():
    f = W.decode_facts(JUNK_HEX)
    assert f["non_standard_code"] is True
    assert f["decoded_name"] is None


# ── collisions ───────────────────────────────────────────────────────

def test_a_borrowed_ticker_on_a_foreign_issuer_collides():
    f = W.collision_facts("RLUSD", "rIMPOSTOR", CANON)
    assert f["ticker_collision"] is True
    assert f["ticker_collision_of"] == "Ripple USD"


def test_the_canonical_issuer_does_not_collide_with_itself():
    assert W.collision_facts("RLUSD", "rCANON", CANON)["ticker_collision"] is False


def test_a_brand_with_no_official_issuer_cannot_collide():
    """There is no official XRPL Bitcoin issuer to mismatch against, so
    flagging every BTC holder would be noise, not a finding."""
    assert W.collision_facts("BTC", "rANYONE", CANON)["ticker_collision"] is False


def test_an_unknown_ticker_does_not_collide():
    assert W.collision_facts("WOOF", "rANY", CANON)["ticker_collision"] is False


def test_no_decoded_name_cannot_collide():
    assert W.collision_facts(None, "rANY", CANON)["ticker_collision"] is False


def test_non_dict_registry_entries_are_survived():
    """The real ticker_canonical_issuers.json carries _doc/_source_of_truth
    string keys; an unguarded .get() crashes on them."""
    assert W.collision_facts("_doc", "rANY", CANON)["ticker_collision"] is False


# ── the plan ─────────────────────────────────────────────────────────

def test_a_pair_new_to_volume_is_added():
    plan = W.plan_changes({}, {(RLUSD_HEX, "rX"): {"d30": 5, "d90": 9}}, CANON)
    assert len(plan["added"]) == 1
    key, facts = plan["added"][0]
    assert facts["trades_30d"] == 5 and facts["trades_90d"] == 9
    assert facts["decoded_name"] == "RLUSD"


def test_a_changed_count_is_an_update_not_an_insert():
    existing = {(RLUSD_HEX, "rX"): {"decoded_name": "RLUSD",
                                    "decode_kind": "decoded",
                                    "non_standard_code": False,
                                    "ticker_collision": True,
                                    "ticker_collision_of": "Ripple USD",
                                    "trades_30d": 1, "trades_90d": 1}}
    plan = W.plan_changes(existing, {(RLUSD_HEX, "rX"): {"d30": 7, "d90": 8}}, CANON)
    assert plan["added"] == []
    assert len(plan["changed"]) == 1


def test_an_identical_row_is_left_alone():
    facts = {"decoded_name": "RLUSD", "decode_kind": "decoded",
             "non_standard_code": False, "ticker_collision": True,
             "ticker_collision_of": "Ripple USD",
             "trades_30d": 7, "trades_90d": 8}
    plan = W.plan_changes({(RLUSD_HEX, "rX"): facts},
                          {(RLUSD_HEX, "rX"): {"d30": 7, "d90": 8}}, CANON)
    assert plan["changed"] == [] and plan["added"] == []


# ── "dead" is not claimable in phase 1 ───────────────────────────────

def test_a_pair_absent_from_volume_is_marked_not_deleted():
    existing = {("AAA", "rX"): {"trades_30d": 10, "trades_90d": 10}}
    plan = W.plan_changes(existing, {}, CANON)
    assert len(plan["no_recent_trades"]) == 1
    key, facts, old = plan["no_recent_trades"][0]
    assert facts == {"trades_30d": 0, "trades_90d": 0}
    assert "delete" not in plan


def test_an_already_zero_row_is_not_rewritten_every_run():
    """Otherwise every run churns thousands of rows and observed_at stops
    meaning 'when this last changed'."""
    existing = {("AAA", "rX"): {"trades_30d": 0, "trades_90d": 0}}
    assert W.plan_changes(existing, {}, CANON)["no_recent_trades"] == []


def test_the_marker_is_named_for_what_it_proves():
    """Phase 2 is deferred, so the writer cannot know a currency ceased to
    exist -- only that it has no trades in the window."""
    plan = W.plan_changes({("A", "r"): {"trades_30d": 1, "trades_90d": 1}}, {}, CANON)
    assert "no_recent_trades" in plan
    assert "dead" not in plan and "deleted" not in plan


# ── projected top-20 must not need a write ───────────────────────────

def test_projection_merges_added_and_changed_without_writing():
    existing = {("OLD", "r1"): {"decoded_name": None, "trades_30d": 100}}
    plan = W.plan_changes(existing, {(RLUSD_HEX, "r2"): {"d30": 500, "d90": 500}},
                          CANON)
    top = W.projected_top20(existing, plan)
    assert top[0][3] == 500
    assert top[0][2] == "RLUSD"
    # the pre-existing row survives in the projection
    assert any(r[0] == "OLD" for r in top)


def test_projection_applies_the_no_recent_zeroing():
    existing = {("A", "r"): {"decoded_name": None, "trades_30d": 999, "trades_90d": 999}}
    plan = W.plan_changes(existing, {}, CANON)
    assert W.projected_top20(existing, plan)[0][3] == 0


# ── wiring ───────────────────────────────────────────────────────────

def test_cadence_is_six_hours():
    """trades_30d is a 30-DAY window; it cannot move in 30 minutes, which
    is why the old '<= 30min' advertisement was wrong on its own terms."""
    assert W.WALKER_CADENCE_SECONDS == 21600


def test_the_backup_table_is_rolling_not_dated():
    """Superseded 2026-11-28. This test previously asserted a DATE-STAMPED
    BACKUP_TABLE constant, which was right for the one-shot owner-approved
    run and fatal for a scheduled one: the name was fixed, the table now
    exists, and the refuse-to-clobber guard would have failed every 6-hourly
    run forever. The backup is now a single rolling table replaced inside the
    write transaction.
    """
    assert W.ROLLING_BACKUP_TABLE == "token_facts_backup_prev"
    assert not hasattr(W, "BACKUP_TABLE"), \
        "the dated one-shot constant must not come back"
    import re
    assert not re.search(r"\d{8}", W.ROLLING_BACKUP_TABLE)


def test_windows_are_thirty_and_ninety_days_in_hours():
    assert W.WINDOW_30D_HOURS == 720
    assert W.WINDOW_90D_HOURS == 2160
