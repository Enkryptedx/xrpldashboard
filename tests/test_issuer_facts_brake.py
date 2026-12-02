"""The issuer_facts change-volume brake.

WHY IT EXISTS. On 2026-11-29 a blackholed-rule fix legitimately rewrote
8,322 of 10,663 rows in one night. That was intended -- but nothing in the
writer could tell that run apart from a bug that flips every verdict, and
the write is a single ON CONFLICT DO UPDATE across the whole table. A wrong
rule, a bad ledger or a half-empty fetch would overwrite 14k rows of curated
facts with no way back except the dated backup.

THRESHOLDS WERE CALIBRATED AGAINST THAT HISTORY, not chosen:

    Nov-29 rebuild   3,709 added / 8,322 changed / 0 removed  -> TRIPS
    normal night        17 added /     3 changed              -> passes
    quiet night          0 added /     0 changed              -> passes

Two orders of magnitude of daylight between an intended rebuild and a normal
night, which is what makes these numbers safe rather than arbitrary. The
measured limits at the live row count (14,372) are changed=143, added=718,
removed=50.

Hermetic: no database, no network, no clock. brake_check() takes `today` and
`override_value` as arguments precisely so these tests need neither a frozen
clock nor a mutated os.environ.
"""
from __future__ import annotations

import datetime as dt

import pytest

import issuer_facts_writer as W

# The live row count when the brake was calibrated.
ROWS = 14_372
TODAY = dt.date(2026, 12, 1)


def _check(added=0, changed=0, removed=0, rows=ROWS, today=TODAY, override=None):
    return W.brake_check(added=added, changed=changed, removed=removed,
                         existing_rows=rows, today=today,
                         override_value=override)


# ── the six specified scenarios ────────────────────────────────────────

def test_a_normal_night_passes():
    """17 added, 3 changed -- the shape of an ordinary run."""
    v = _check(added=17, changed=3)
    assert v["tripped"] is False
    assert v["reasons"] == []
    assert v["override_used"] is False


def test_the_nov_29_shape_trips():
    """The real rebuild. Trips on BOTH limbs, which is the point of adding
    the added limb: 3,709 added / 0 removed would otherwise sail through a
    changed+removed brake."""
    v = _check(added=3709, changed=8322, removed=0)
    assert v["tripped"] is True
    assert any("changed=8322>143" in r for r in v["reasons"])
    assert any("added=3709>718" in r for r in v["reasons"])


def test_mass_removal_trips():
    v = _check(removed=60)
    assert v["tripped"] is True
    assert v["reasons"] == ["removed=60>50"]


def test_eight_hundred_added_trips():
    """800 is under the 5% of 14,372 (=718)? No -- it is over. This pins the
    boundary that matters: the floor of 500 is NOT what fires here."""
    v = _check(added=800)
    assert v["tripped"] is True
    assert v["reasons"] == ["added=800>718"]


def test_the_override_date_allows_a_large_change():
    v = _check(added=3709, changed=8322, override="2026-12-01")
    assert v["tripped"] is False
    assert v["override_used"] is True
    # The reasons are RETAINED so the log and the walker_health row record
    # what was waved through. An override that goes quiet is worse than no
    # override.
    assert v["reasons"], "override erased the reasons it bypassed"


def test_a_wrong_override_date_is_ignored():
    """Yesterday's date must not work today -- that is the whole reason the
    flag is date-scoped rather than a boolean left set in an env file."""
    v = _check(added=3709, changed=8322, override="2026-11-29")
    assert v["tripped"] is True
    assert v["override_used"] is False


# ── nothing is written whenever the brake trips ────────────────────────

@pytest.mark.parametrize("dry_run,tripped,expected", [
    (False, False, True),    # normal apply run -> writes
    (False, True, False),    # brake tripped    -> MUST NOT write
    (True, False, False),    # dry run          -> never writes
    (True, True, False),     # dry run + trip   -> never writes
])
def test_should_apply_truth_table(dry_run, tripped, expected):
    """Extracted from the if/elif that sits directly in front of a
    whole-table upsert, so this is a test rather than an eyeball."""
    assert W.should_apply(dry_run, tripped) is expected


def test_a_tripped_brake_never_permits_a_write_at_any_volume():
    for added, changed, removed in [(3709, 8322, 0), (0, 0, 60), (800, 0, 0)]:
        v = _check(added=added, changed=changed, removed=removed)
        assert v["tripped"] is True
        assert W.should_apply(False, v["tripped"]) is False


# ── limits scale with the table ────────────────────────────────────────

def test_limits_at_the_live_row_count():
    assert _check()["limits"] == {"changed": 143, "added": 718, "removed": 50}


def test_floors_apply_on_a_small_table():
    """On a small table the percentages would be absurdly tight, so the
    floors take over: 1% of 900 is 9, but 50 is the minimum."""
    v = _check(rows=900)
    assert v["limits"]["changed"] == 50
    assert v["limits"]["added"] == 500


def test_percentages_take_over_on_a_large_table():
    v = _check(rows=100_000)
    assert v["limits"]["changed"] == 1000
    assert v["limits"]["added"] == 5000


@pytest.mark.parametrize("changed,tripped", [(143, False), (144, True)])
def test_changed_boundary_is_exclusive(changed, tripped):
    """`>` not `>=`: a run exactly at the limit is allowed. An off-by-one
    here either pages every night or never pages."""
    assert _check(changed=changed)["tripped"] is tripped


@pytest.mark.parametrize("removed,tripped", [(50, False), (51, True)])
def test_removed_boundary_is_exclusive(removed, tripped):
    assert _check(removed=removed)["tripped"] is tripped


# ── per-field counts ───────────────────────────────────────────────────

def test_field_change_counts_names_the_rule_that_fired():
    """A bare "changed=8322" does not say WHAT moved. These counts are what
    turn the walker_health message into a diagnosis."""
    existing = {
        "rA": {"blackholed": False, "issuer_kind": "account",
               "domain": "a.example", "default_ripple": True,
               "trustline_count": 10},
        "rB": {"blackholed": None, "issuer_kind": "account",
               "domain": None, "default_ripple": False,
               "trustline_count": 5},
    }
    fetched = {
        # blackholed flips, domain changes
        "rA": {"blackholed": True, "issuer_kind": "account",
               "domain": "b.example", "default_ripple": True,
               "trustline_count": 10},
        # issuer_kind flips only
        "rB": {"blackholed": None, "issuer_kind": "amm_pool",
               "domain": None, "default_ripple": False,
               "trustline_count": 5},
    }
    counts = W.field_change_counts(existing, fetched, ["rA", "rB"])
    assert counts["blackholed"] == 1
    assert counts["domain"] == 1
    assert counts["issuer_kind"] == 1
    assert counts["default_ripple"] == 0
    assert counts["trustline_count"] == 0


def test_field_change_counts_matches_plan_changes_on_none_vs_empty():
    """None -> "" IS counted as a change, and that is deliberate here.

    I first asserted the opposite, on the assumption that _norm collapses
    empty-ish values. It does not -- _norm only normalises bool and int
    ("compare ints and bools without 1 != True noise"); None stays None and
    "" stays "". The test failed and the assumption was wrong, not the code.

    The property that matters is AGREEMENT: plan_changes decides "changed"
    with _norm on the same fields, so field_change_counts must use the same
    comparison or the per-field tally would not add up to the `changed`
    count the brake is judging. Making _norm collapse None/"" would change
    the writer's change-detection semantics fleet-wide -- and could itself
    cause exactly the mass-change night this brake exists to stop. Out of
    scope for a safety brake; flagged rather than quietly altered.
    """
    existing = {"rA": {"domain": None}}
    fetched = {"rA": {"domain": ""}}
    assert W.field_change_counts(existing, fetched, ["rA"])["domain"] == 1
    # ...and the comparison is _norm's, not ==, for bool/int fields:
    assert W._norm(1) == W._norm(True)


def test_field_change_counts_does_not_count_bool_int_noise():
    """The case _norm DOES handle: 1 vs True must not read as churn."""
    existing = {"rA": {"default_ripple": 1, "trustline_count": True}}
    fetched = {"rA": {"default_ripple": True, "trustline_count": 1}}
    counts = W.field_change_counts(existing, fetched, ["rA"])
    assert counts["default_ripple"] == 0
    assert counts["trustline_count"] == 0


def test_every_counted_field_is_one_charlie_asked_for():
    assert set(W.BRAKE_FIELDS) == {
        "blackholed", "issuer_kind", "domain",
        "default_ripple", "trustline_count"}
