"""Tests for the public-number register and auditor (phase 1).

The most important test in this file is
test_gate_check_does_not_demand_two_times_the_period -- it pins the bug this
check shipped with for about ten minutes on 2027-01-02, where a blanket
`max_age >= 2 * updates_every` failed the CORRECT 26h escrow gate and would
have argued for a worse one. The check caught it on its own first run.
"""

import public_numbers as R
import public_number_audit as A


# ---------------------------------------------------------------- register

def test_register_is_non_empty_and_ids_unique():
    assert len(R.REGISTER) >= 8
    ids = R.ids()
    assert len(ids) == len(set(ids)), "duplicate register ids"


def test_every_entry_declares_meaning_source_and_formula():
    for n in R.REGISTER:
        assert n.meaning.strip(), f"{n.id} has no meaning"
        assert n.formula.strip(), f"{n.id} has no formula"
        assert n.source.locator.strip(), f"{n.id} has no source locator"


def test_every_named_check_is_implemented_or_explicitly_pending():
    """A check named in the register must either exist or be listed as pending.
    An unimplemented check must never silently read as a pass."""
    for n in R.REGISTER:
        for c in n.checks:
            assert c in A.CHECKS or c in A.NOT_YET_IMPLEMENTED, (
                f"{n.id} names unknown check {c!r}")


def test_constants_are_referenced_not_restated():
    """Rule 2: the register must resolve live values out of the code."""
    assert R.AMM_STALE_AFTER.resolve() == 7200
    assert R.DESIGN_SUPPLY.resolve() == 100_000_000_000.0
    assert R.ESCROW_STALE_AFTER.resolve() == 93_600
    assert "app.py" in R.AMM_STALE_AFTER.describe()


def test_unresolvable_reference_raises_rather_than_defaulting():
    bad = R.ref_ast("app.py", "THIS_CONSTANT_DOES_NOT_EXIST")
    try:
        bad.resolve()
    except R.Unresolved:
        return
    raise AssertionError("an unresolvable ref must raise, never default")


def test_non_literal_constant_is_unresolvable_by_ast():
    """ESCROW_CENSUS_STALE_AFTER_SECONDS is int(os.environ...), so ast cannot
    read it. That must raise, not guess -- the import ref is the right tool."""
    try:
        R.ref_ast("supply_block.py", "ESCROW_CENSUS_STALE_AFTER_SECONDS").resolve()
    except R.Unresolved:
        return
    raise AssertionError("a non-literal must not resolve via ast")


# ------------------------------------------------------------- gate family

def _snap():
    return A.Snapshot(ledger_index=1, node_url="http://localhost:5005",
                      is_own_node=True, opened_at=0.0)


def _verdicts(n):
    return [f.verdict for f in
            A.check_gate_sized_against_completion_period(n, _snap(), {})]


def test_gate_below_completion_period_fails():
    """Defect #5: a 2h gate on a 2.75h pass is structurally broken."""
    n = R.by_id("homepage.wallets_xrp")
    assert n.resolved_max_age() < n.resolved_updates_every()
    assert A.FAIL in _verdicts(n)


def test_gate_check_does_not_demand_two_times_the_period():
    """REGRESSION. The 26h escrow gate on a 24h census is CORRECT and ships
    with a page+API+canary parity test. A 2x rule failed it and would have
    licensed 48h of staleness on a reliable daily job."""
    n = R.by_id("homepage.escrowed_xrp")
    ma, upd = n.resolved_max_age(), n.resolved_updates_every()
    assert ma == 93_600 and upd == 86_400
    assert ma < 2 * upd, "fixture must sit between 1x and 2x to be meaningful"
    assert A.FAIL not in _verdicts(n), (
        "a gate ABOVE its completion period must not fail; the hard invariant "
        "is max_age >= updates_every, not >= 2x")


def test_thin_margin_is_advisory_not_failure():
    n = R.PublicNumber(
        id="t.thin", meaning="m", source=R.Source(R.SourceKind.DB, "x"),
        formula="f", updates_every=1000, max_age=1010,
    )
    assert _verdicts(n) == [A.ADVISORY]


def test_missing_period_is_undeclared_not_pass():
    n = R.PublicNumber(
        id="t.nogate", meaning="m", source=R.Source(R.SourceKind.DB, "x"),
        formula="f", updates_every=None, max_age=None,
    )
    assert _verdicts(n) == [A.UNDECLARED]


# ------------------------------------------------------- other seed checks

def test_cross_surface_disagreement_is_caught():
    """Defect #4: one figure, two descriptions, is a defect even when the
    arithmetic is right."""
    n = R.by_id("pools.total_tvl_usd")
    fs = A.check_cross_surface_agreement(n, _snap(), {})
    assert [f.verdict for f in fs] == [A.FAIL]
    assert "Total TVL across both sides" in fs[0].detail


def test_classifier_dependency_must_be_declared():
    n = R.by_id("analytics.human_pageviews_daily")
    assert [f.verdict for f in A.check_classifier_dependency(n, _snap(), {})] == [A.PASS]

    undeclared = R.PublicNumber(
        id="t.silent", meaning="m", source=R.Source(R.SourceKind.DB, "x"),
        formula="f", parts=["is_bot"],
    )
    assert [f.verdict for f in
            A.check_classifier_dependency(undeclared, _snap(), {})] == [A.FAIL]


def test_checks_without_a_db_reader_are_undeclared_never_pass():
    """'No data' must never read as a green light."""
    for nid, fn in (
        ("pools.tvl_status_exact_count", A.check_claim_vs_data_agreement),
        ("pools.usd_pegged_issuer_set", A.check_pegged_subset_of_allowlist),
        ("pools.total_tvl_usd", A.check_implied_price_variance),
    ):
        fs = fn(R.by_id(nid), _snap(), {})
        assert [f.verdict for f in fs] == [A.UNDECLARED], nid


def test_unusable_snapshot_degrades_to_undeclared():
    bad = A.Snapshot(None, "http://localhost:5005", True, 0.0, error="down")
    fs = A.audit([R.by_id("homepage.burned_since_genesis_xrp")], {}, bad)
    assert any(f.check == "open_snapshot" and f.verdict == A.UNDECLARED for f in fs)
    assert not any(f.verdict == A.PASS and f.check == "independent_node_recompute"
                   for f in fs)


def test_public_node_is_a_finding():
    """An audit that read s1 would be checking Ripple's view, not ours."""
    pub = A.Snapshot(99, "https://s1.ripple.com:51234", False, 0.0)
    fs = A.audit([R.by_id("homepage.escrowed_xrp")], {}, pub)
    assert any(f.check == "open_snapshot" and f.verdict == A.FAIL for f in fs)


def test_audit_is_report_only():
    """No check may mutate the register."""
    before = [n.id for n in R.REGISTER]
    A.audit(R.REGISTER, {}, _snap())
    assert [n.id for n in R.REGISTER] == before


def test_external_crosscheck_is_advisory_only():
    """A third party disagreeing with us is a question, never a defect, and
    must never be able to page anyone."""
    n = R.by_id("pools.total_tvl_usd")
    fs = A.check_external_crosscheck(n, _snap(), {"allow_network": False})
    assert fs[0].verdict in (A.UNCOMPARABLE, A.ADVISORY)
    assert fs[0].verdict not in A.TERMINAL_FINDINGS
