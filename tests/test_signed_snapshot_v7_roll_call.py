"""Schema 7: the signed leaf carries a recorder-derived roll-call tally with
an honest denominator, plus per-family RWA supply units.

WHY THIS EXISTS
---------------
The vote numbers in `amendments_block` come from a live rippled `feature`
reply: one node's view at one instant, `count` out of `validations`. The
recorder (scripts/roll_call_recorder.py) instead watches the validations
stream across a whole flag-ledger round and records what each trusted
validator actually signed. Schema 7 attaches that to the leaf.

THE DENOMINATOR IS THE WHOLE POINT. `trusted_available` -- the number of
trusted validators that actually validated in the round -- is what rippled
divides by, so it is what the leaf divides by. `unl_size` (35, the published
list size) is recorded ALONGSIDE, for display only. Dividing by unl_size
would understate support whenever a listed validator is offline. That is the
same class of defect as the "28/35" bug, which published the 80% LINE as the
activation BAR and shipped green in 54 consecutive leaves: a plausible
fraction with the wrong bottom half reads as authoritative.

STALENESS. Flag ledgers land every 256 ledgers (~4s each, so ~17 min/round).
The cap allows two rounds plus ten minutes, so one missed round -- the
recorder restarting, as it did on 2026-12-05 at 18:18 ET -- does not block a
leaf, while a genuinely dead recorder does.

UNITS ARE NOT SUMMABLE. Each RWA family's supply is denominated in its own
share/token, so `rwa_onledger_supply_units` carries NO total. A single
top-line number is exactly what a careless citation would quote.

Hermetic: no DB, no network, no signing. Postgres is faked.
"""
from __future__ import annotations

import datetime as dt
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import roll_call  # noqa: E402
import signed_snapshot as ss  # noqa: E402

OBSERVED = "2026-12-06T01:01:23Z"
OBSERVED_DT = dt.datetime(2026, 12, 6, 1, 1, 23, tzinfo=dt.timezone.utc)
HASH_A = "ab" * 32
HASH_B = "cd" * 32


# ── fake Postgres ────────────────────────────────────────────────────────

class _FakeCursor:
    def __init__(self, round_row, tally_rows):
        self._round_row = round_row
        self._tally_rows = tally_rows
        self._last = None

    def execute(self, sql, params=None):
        self._last = "rounds" if "amendment_roll_call_rounds" in sql else "tallies"

    def fetchone(self):
        return self._round_row

    def fetchall(self):
        return list(self._tally_rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur

    def cursor(self):
        return self._cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install_fake_db(monkeypatch, round_row, tally_rows=()):
    import types
    mod = types.ModuleType("db")
    mod.pg_connect = lambda: _FakeConn(_FakeCursor(round_row, tally_rows))
    monkeypatch.setitem(sys.modules, "db", mod)


def _round_row(observed_iso=OBSERVED, unl_size=35, trusted_available=35,
               validations_seen=35, votes_needed=29):
    # Column order mirrors the SELECT in _collect_roll_call_round.
    return (
        108792831,                  # voting_ledger_index
        108792832,                  # flag_ledger_index
        "A1B2",                     # voting_ledger_hash
        observed_iso,               # observed_iso
        "own-node validators RPC",  # unl_source
        12345,                      # unl_sequence
        unl_size,                   # unl_size
        validations_seen,           # validations_seen
        trusted_available,          # trusted_available
        28,                         # threshold_rippled
        votes_needed,               # votes_needed
        "roll_call_recorder/1.0",   # recorder_version
        "own-node validations stream (Lenovo loopback ws)",
        1796519000,                 # signing_time_max
    )


# ── 1. the schema marker and the key set ─────────────────────────────────

def test_schema_version_is_7():
    assert ss.SCHEMA_VERSION == 7


def test_units_metric_is_required_and_non_scalar():
    assert "rwa_onledger_supply_units" in ss.EXPECTED_METRIC_KEYS_SCHEMA_5
    assert "rwa_onledger_supply_units" in ss.PRE_SIGN_NON_SCALAR_SCHEMA_5
    # The USD metric keeps its own scalar identity; the units block is extra,
    # never a replacement.
    assert "rwa_onledger_supply_usd" in ss.EXPECTED_METRIC_KEYS_SCHEMA_5


# ── 2. the staleness bound is tuned to the flag-ledger cycle ─────────────

def test_round_seconds_is_the_flag_ledger_cycle():
    assert ss.ROLL_CALL_ROUND_SECONDS == 256 * 4


def test_cap_tolerates_one_missed_round_but_not_a_dead_recorder():
    """The bound must sit strictly between 'one round late' (a restart) and
    'three rounds late' (the recorder is gone)."""
    r = ss.ROLL_CALL_ROUND_SECONDS
    assert ss.ROLL_CALL_MAX_STALE_SECONDS > 2 * r, "a single gap must pass"
    assert ss.ROLL_CALL_MAX_STALE_SECONDS < 3 * r, "a dead recorder must block"


# ── 3. reading a round ───────────────────────────────────────────────────

def test_fresh_round_uses_trusted_available_as_the_denominator(monkeypatch):
    _install_fake_db(monkeypatch, _round_row(),
                     [(HASH_A, 21, 23, False), (HASH_B, 30, 31, True)])
    meta, tallies = ss._collect_roll_call_round(
        OBSERVED_DT + dt.timedelta(seconds=600))

    assert meta["denominator_field"] == "trusted_available"
    assert meta["trusted_available"] == 35
    # unl_size recorded ALONGSIDE, never as the divisor.
    assert meta["unl_size"] == 35
    assert meta["votes_needed"] == roll_call.votes_needed(35) == 29
    assert meta["age_seconds"] == 600
    assert meta["max_stale_seconds"] == ss.ROLL_CALL_MAX_STALE_SECONDS
    assert meta["voting_ledger_index"] == 108792831
    assert meta["flag_ledger_index"] == 108792832
    assert meta["amendments_tallied"] == 2

    t = tallies[HASH_A.upper()]
    assert t["yes_votes"] == 21
    assert t["yes_votes_carried"] == 23
    assert t["denominator"] == 35
    assert t["unl_size"] == 35
    assert t["passes_rippled"] is False
    assert tallies[HASH_B.upper()]["passes_rippled"] is True


def test_denominator_follows_the_round_not_the_published_list(monkeypatch):
    """Three listed validators offline: the denominator drops to 32 while
    unl_size stays 35. Dividing by 35 would understate every amendment."""
    _install_fake_db(
        monkeypatch,
        _round_row(unl_size=35, trusted_available=32, validations_seen=32,
                   votes_needed=roll_call.votes_needed(32)),
        [(HASH_A, 26, 26, True)])
    meta, tallies = ss._collect_roll_call_round(
        OBSERVED_DT + dt.timedelta(seconds=60))

    assert meta["trusted_available"] == 32
    assert meta["unl_size"] == 35
    assert tallies[HASH_A.upper()]["denominator"] == 32
    # 26 of 32 passes; 26 of 35 would not have.
    assert meta["votes_needed"] == roll_call.votes_needed(32)
    assert 26 >= meta["votes_needed"]
    assert 26 < roll_call.votes_needed(35)


def test_one_missed_round_still_signs(monkeypatch):
    """The recorder restarting cost exactly one round on 2026-12-05."""
    _install_fake_db(monkeypatch, _round_row(), [(HASH_A, 21, 21, False)])
    meta, _ = ss._collect_roll_call_round(
        OBSERVED_DT + dt.timedelta(seconds=2 * ss.ROLL_CALL_ROUND_SECONDS))
    assert meta["age_seconds"] == 2 * ss.ROLL_CALL_ROUND_SECONDS


def test_dead_recorder_fails_loud(monkeypatch):
    _install_fake_db(monkeypatch, _round_row(), [(HASH_A, 21, 21, False)])
    with pytest.raises(RuntimeError) as e:
        ss._collect_roll_call_round(
            OBSERVED_DT + dt.timedelta(
                seconds=ss.ROLL_CALL_MAX_STALE_SECONDS + 1))
    assert "stale" in str(e.value)
    assert "telemetry_fail_loud" in str(e.value)


def test_empty_table_fails_loud(monkeypatch):
    _install_fake_db(monkeypatch, None, [])
    with pytest.raises(RuntimeError) as e:
        ss._collect_roll_call_round(OBSERVED_DT)
    assert "never written a round" in str(e.value)


def test_zero_denominator_is_never_signed(monkeypatch):
    _install_fake_db(monkeypatch, _round_row(trusted_available=0), [])
    with pytest.raises(RuntimeError) as e:
        ss._collect_roll_call_round(OBSERVED_DT + dt.timedelta(seconds=30))
    assert "denominator" in str(e.value)


def test_unparseable_observed_iso_is_never_signed(monkeypatch):
    _install_fake_db(monkeypatch, _round_row(observed_iso="not-a-date"), [])
    with pytest.raises(RuntimeError) as e:
        ss._collect_roll_call_round(OBSERVED_DT)
    assert "observed_iso" in str(e.value)


# ── 4. the pre-sign gate ─────────────────────────────────────────────────

def _rc(denominator_field="trusted_available", trusted_available=35,
        unl_size=35, age_seconds=600, votes_needed=29):
    return {
        "voting_ledger_index": 108792831,
        "observed_iso": OBSERVED,
        "age_seconds": age_seconds,
        "denominator_field": denominator_field,
        "trusted_available": trusted_available,
        "unl_size": unl_size,
        "votes_needed": votes_needed,
    }


def _tally(denominator=35, unl_size=35, yes_votes=21):
    return {"yes_votes": yes_votes, "yes_votes_carried": yes_votes,
            "denominator": denominator, "unl_size": unl_size,
            "votes_needed": 29, "passes_rippled": False}


def _gate(rc, per_amendment=None):
    block = {"name": "amendments_block", "value": {
        "threshold_display": "29/35",
        "roll_call_round": rc,
        "per_amendment": per_amendment if per_amendment is not None else {
            "LendingProtocol": {
                "network_votes": {"count": 21, "validations": 35,
                                  "threshold": 28, "votes_needed": 29},
                "roll_call": _tally()}}}}
    return [r for r in ss._pre_sign_gate({"metrics": [block]})
            if r.startswith("roll_call") or "roll_call" in r]


def test_gate_passes_a_correct_round():
    assert _gate(_rc()) == []


def test_gate_blocks_a_missing_round():
    assert "amendments_block_roll_call_round_missing" in _gate(None)


def test_gate_blocks_unl_size_used_as_the_denominator_field():
    """The defect this gate exists to stop: silently renaming the divisor."""
    out = _gate(_rc(denominator_field="unl_size"))
    assert "roll_call_denominator_field_wrong:unl_size" in out


def test_gate_blocks_a_stale_round():
    out = _gate(_rc(age_seconds=ss.ROLL_CALL_MAX_STALE_SECONDS + 1))
    assert any(r.startswith("roll_call_round_stale") for r in out)


def test_gate_blocks_a_missing_unl_size():
    assert "roll_call_unl_size_missing" in _gate(_rc(unl_size=None))


def test_gate_blocks_votes_needed_that_does_not_match_the_denominator():
    # 35 available needs 29; claiming 28 is the old off-by-one, one layer up.
    out = _gate(_rc(votes_needed=28))
    assert "roll_call_votes_needed_wrong:28!=29" in out


def test_gate_blocks_a_per_amendment_denominator_that_disagrees():
    out = _gate(_rc(), {"LendingProtocol": {"roll_call": _tally(denominator=35)},
                        "Bad": {"roll_call": _tally(denominator=29)}})
    assert "roll_call_denominator_mismatch:Bad:29!=35" in out


def test_gate_blocks_a_per_amendment_unl_size_that_disagrees():
    out = _gate(_rc(), {"Bad": {"roll_call": _tally(unl_size=29)}})
    assert "roll_call_unl_size_mismatch:Bad" in out


def test_gate_blocks_missing_yes_votes():
    out = _gate(_rc(), {"Bad": {"roll_call": _tally(yes_votes=None)}})
    assert "roll_call_yes_votes_missing:Bad" in out


def test_enabled_rows_without_a_tally_are_not_flagged():
    """Enabled / superseded entries legitimately carry no round tally."""
    assert _gate(_rc(), {"fixAMMv1_3": {"enabled": True,
                                        "network_votes": None}}) == []


# ── 5. the units block ───────────────────────────────────────────────────

def _units(tokens=None, with_units=None, summable_flag=True,
           as_of_date="2026-12-05", named=None, extra=None):
    if tokens is None:
        tokens = [{"family_slug": "ondo_finance", "xrpl_issuer": "rHui",
                   "token": "OUSG", "currency_code": "4F55534700",
                   "supply_units": 1602438.208830341, "reason": None}]
    if with_units is None:
        with_units = sum(1 for t in tokens
                         if isinstance(t, dict)
                         and t.get("supply_units") is not None)
    value = {"as_of_date": as_of_date, "source_ledger_index": 108793477,
             "node_source": "own-node (LAN)", "node_is_own": True,
             "registry_tokens_named": (named if named is not None
                                       else len(tokens)),
             "tokens": tokens, "tokens_with_units": with_units}
    if summable_flag:
        value["units_are_not_summable"] = True
    if extra:
        value.update(extra)
    return {"name": "rwa_onledger_supply_units", "value": value}


def _units_gate(metric):
    return [r for r in ss._pre_sign_gate({"metrics": [metric]})
            if r.startswith("rwa_onledger_supply_units")]


def test_units_gate_passes_a_correct_block():
    assert _units_gate(_units()) == []


def test_units_gate_blocks_no_tokens():
    assert "rwa_onledger_supply_units_no_tokens" in _units_gate(
        _units(tokens=[], named=0))


def test_units_gate_blocks_an_all_null_block():
    """Every token reporting no units is the zero-value bug of 2026-09-24
    wearing a different hat: a present key carrying nothing.

    This is also what a broken RPC call looks like: the first run of the
    per-token collector called .result on a dict and wrote
    reason=rpc_AttributeError on all four tokens while still labelling the
    source 'own-node (LAN)'."""
    assert "rwa_onledger_supply_units_all_null" in _units_gate(
        _units(tokens=[{"family_slug": "midas", "token": "mTBILL",
                        "supply_units": None,
                        "reason": "rpc_AttributeError"}]))


def test_units_gate_requires_the_not_summable_disclosure():
    assert "rwa_onledger_supply_units_summable_flag_missing" in _units_gate(
        _units(summable_flag=False))


def test_units_gate_blocks_a_token_missing_the_units_field():
    out = _units_gate(_units(tokens=[{"family_slug": "ondo_finance",
                                      "token": "OUSG"}], with_units=1))
    assert "rwa_onledger_supply_units_field_missing:OUSG" in out


def test_units_gate_blocks_a_nameless_token():
    assert "rwa_onledger_supply_units_token_name_missing" in _units_gate(
        _units(tokens=[{"family_slug": "ondo_finance",
                        "supply_units": 1.0}]))


def test_units_gate_blocks_a_family_slug_missing():
    assert "rwa_onledger_supply_units_family_slug_missing" in _units_gate(
        _units(tokens=[{"token": "OUSG", "supply_units": 1.0}]))


# ── 5b. option (a): one entry per token, never a basket ──────────────────

def test_units_gate_blocks_a_basket_label_in_one_entry():
    """THE 2026-12-05 midas DEFECT. A single row labelled 'mTBILL, mBASIS'
    carrying 640.772425532506 -- the sum of two distinct funds with distinct
    NAVs. It verified exactly against the ledger and was still meaningless.
    A comma in a token name means the basket was never split."""
    out = _units_gate(_units(tokens=[{
        "family_slug": "midas", "token": "mTBILL, mBASIS",
        "supply_units": 640.772425532506, "reason": None}]))
    assert "rwa_onledger_supply_units_basket_not_split:mTBILL, mBASIS" in out


def test_units_gate_blocks_fewer_entries_than_the_registry_names():
    """Registry names 2 midas tokens; folding them into 1 entry must block
    even if the label looks innocent."""
    out = _units_gate(_units(tokens=[{
        "family_slug": "midas", "token": "mTBILL",
        "supply_units": 640.77, "reason": None}], named=2))
    assert "rwa_onledger_supply_units_token_count_mismatch:1!=2" in out


def test_units_gate_blocks_a_duplicate_token_for_one_issuer():
    out = _units_gate(_units(tokens=[
        {"family_slug": "midas", "xrpl_issuer": "rfmS", "token": "mTBILL",
         "supply_units": 614.95, "reason": None},
        {"family_slug": "midas", "xrpl_issuer": "rfmS", "token": "mTBILL",
         "supply_units": 25.82, "reason": None}]))
    assert "rwa_onledger_supply_units_duplicate_token:mTBILL" in out


@pytest.mark.parametrize("aggregate", ["total", "total_units", "sum",
                                       "families"])
def test_units_gate_blocks_any_aggregate_key(aggregate):
    """No summed figure may appear anywhere in the block -- including a
    per-family subtotal, which is what option (a) removed."""
    out = _units_gate(_units(extra={aggregate: 640.77}))
    assert f"rwa_onledger_supply_units_aggregate_present:{aggregate}" in out


def test_the_two_midas_tokens_are_separate_entries_and_are_never_added():
    """The shipped shape: mTBILL and mBASIS side by side, each with its own
    on-ledger figure, and no field anywhere holding their sum."""
    toks = [
        {"family_slug": "midas", "xrpl_issuer": "rfmS", "token": "mTBILL",
         "currency_code": "6D5442494C4C" + "0" * 28,
         "supply_units": 614.9524255325059, "reason": None},
        {"family_slug": "midas", "xrpl_issuer": "rfmS", "token": "mBASIS",
         "currency_code": "6D42415349530" + "0" * 27,
         "supply_units": 25.82, "reason": None},
    ]
    m = _units(tokens=toks)
    assert _units_gate(m) == []
    v = m["value"]
    assert len(v["tokens"]) == 2
    assert {t["token"] for t in v["tokens"]} == {"mTBILL", "mBASIS"}
    total = 640.772425532506
    for key, val in v.items():
        assert val != total, f"{key} holds the forbidden basket sum"


def test_units_gate_passes_a_token_absent_from_obligations():
    """A registry-named token with nothing outstanding is honest absence,
    not a block -- provided at least one token does carry units."""
    out = _units_gate(_units(tokens=[
        {"family_slug": "ondo_finance", "token": "OUSG",
         "supply_units": 1602438.2, "reason": None},
        {"family_slug": "midas", "token": "mBASIS", "supply_units": None,
         "reason": "not_in_issuer_obligations"}]))
    assert out == []


def test_units_gate_blocks_a_missing_as_of_date():
    assert "rwa_onledger_supply_units_as_of_date_missing" in _units_gate(
        _units(as_of_date=None))


def test_units_block_carries_no_total():
    """A per-asset total would be a category error, and a single number is
    what a careless citation quotes. Assert the shape has no total."""
    v = _units()["value"]
    for forbidden in ("total", "total_units", "value", "sum", "families"):
        assert forbidden not in v
    assert v["units_are_not_summable"] is True


def test_units_collector_reads_our_own_node_and_says_which():
    """Units come from gateway_balances on OUR node (Aug 30 rule), and the
    block must label the resolved node so a public fallback cannot pass as
    sovereign. The ledger index is recorded so the read is re-executable."""
    import inspect
    src = inspect.getsource(ss._collect_rwa_supply_units)
    assert "_resolve_signing_node" in src
    assert "GatewayBalances" in src
    assert "node_is_own" in src
    assert "source_ledger_index" in src
    # The walker's basket-summing helper must not be CALLED here. Assert on
    # the call, not the bare name: this function's own docstring explains why
    # that helper is wrong, so a bare scan flags the very prose that
    # documents the fix -- the same count-your-own-matches trap that
    # test_no_code_path_defaults_the_display_to_a_literal_bar warns about.
    assert "_obligations_sum_for_symbol(" not in src


# ── 5c. the parser surfaces the tally, and absence as absence ────────────

def _v7_block():
    return {
        "roll_call_round": {
            "voting_ledger_index": 108793343,
            "observed_iso": OBSERVED,
            "denominator_field": "trusted_available",
            "trusted_available": 35, "unl_size": 35,
            "age_seconds": 892, "votes_needed": 29,
        },
        "per_amendment": {"ConfidentialTransfer": {
            "hash": HASH_A, "enabled": False,
            "network_votes": {"count": 21, "validations": 35,
                              "threshold": 28, "votes_needed": 29},
            "roll_call": {"yes_votes": 21, "yes_votes_carried": 21,
                          "denominator": 35, "unl_size": 35,
                          "votes_needed": 29, "passes_rippled": False},
        }},
    }


def test_parser_surfaces_the_tally_with_the_trusted_denominator():
    import amendments_permalink as ap
    row = ap.signed_rows(_v7_block())[0]
    assert row["roll_call_recorded"] is True
    assert row["roll_call_yes"] == 21
    assert row["roll_call_denominator"] == 35
    assert row["roll_call_unl_size"] == 35
    assert row["roll_call_votes_needed"] == 29
    assert row["roll_call_passes"] is False
    # Spelled out so a citation cannot mistake the divisor for the list size.
    assert row["roll_call_display"] == "21 of 35 trusted validators"


def test_parser_exposes_the_round_provenance():
    import amendments_permalink as ap
    rc = ap.signed_roll_call_round(_v7_block())
    assert rc["denominator_field"] == "trusted_available"
    assert rc["voting_ledger_index"] == 108793343
    assert ap.signed_roll_call_round({"per_amendment": {}}) is None
    assert ap.signed_roll_call_round(None) is None


def test_parser_renders_a_pre_v7_leaf_as_not_measured_never_zero():
    """THE TRAP. The 200+ leaves before schema 7 never recorded a round. A 0
    there would read as 'no validator voted yes' rather than 'not measured',
    which is a stronger and false claim -- the same shape of error as
    publishing the 80% line as the activation bar."""
    import amendments_permalink as ap
    old = {"per_amendment": {"LendingProtocol": {
        "hash": HASH_B, "enabled": False,
        "network_votes": {"count": 21, "validations": 35,
                          "threshold": 28}}}}
    row = ap.signed_rows(old)[0]
    assert row["roll_call_recorded"] is False
    for f in ("roll_call_yes", "roll_call_yes_carried",
              "roll_call_denominator", "roll_call_unl_size",
              "roll_call_votes_needed", "roll_call_passes",
              "roll_call_display"):
        assert row[f] is None, f"{f} must be None, not a zero"
    # The pre-schema-6 derivation of the activation bar is untouched.
    assert row["votes_needed"] == 29
    assert row["threshold_note"] and "28 of 35" in row["threshold_note"]


def test_parser_marks_enabled_rows_in_a_v7_leaf_as_not_measured():
    """An enabled/superseded entry inside a v7 leaf legitimately carries no
    tally; it must read as absent rather than as a lost vote."""
    import amendments_permalink as ap
    blk = _v7_block()
    blk["per_amendment"]["fixAMMv1_3"] = {
        "hash": "EE", "enabled": True, "network_votes": None}
    rows = {r["name"]: r for r in ap.signed_rows(blk)}
    assert rows["fixAMMv1_3"]["roll_call_recorded"] is False
    assert rows["fixAMMv1_3"]["roll_call_yes"] is None
    assert rows["ConfidentialTransfer"]["roll_call_recorded"] is True


# ── 5d. /methodology states the version from the signer, not a literal ────

def test_methodology_renders_schema_version_from_the_signer():
    """The page read "Envelope schema_version is 5" while production had been
    stamping 6 since 2026-11-16 -- a public trust surface documenting a
    version it no longer signed. A stale number there is worse than none,
    because a verifier reads it as the contract.

    So the template must INTERPOLATE and the route must source the value from
    signed_snapshot.SCHEMA_VERSION. Charlie ruling 2026-12-05.
    """
    import re
    tpl = open(os.path.join(_REPO, "templates", "methodology.html"),
               encoding="utf-8").read()
    assert ("Envelope <code>schema_version</code> is "
            "<strong>{{ version }}</strong>") in tpl, "must interpolate"
    # No hardcoded version claim may survive anywhere on the page.
    assert not re.search(
        r"Envelope <code>schema_version</code> is <strong>\d+</strong>", tpl)
    assert "{% trans version=snapshot_schema_version" in tpl

    app_src = open(os.path.join(_REPO, "app.py"), encoding="utf-8").read()
    assert "snapshot_schema_version=_schema_version" in app_src
    assert "str(_ss.SCHEMA_VERSION)" in app_src
    # The failure path must say so, never substitute a literal version.
    assert '_schema_version = "unavailable"' in app_src


# ── 6. the assembler stays free of the database ──────────────────────────

def test_assembler_reads_no_database():
    """_assemble_amendments_block is driven directly by tests with no
    Postgres. The round is attached in build_snapshot instead -- putting the
    read inside the assembler broke 14 existing tests on 2026-12-05."""
    import inspect
    src = inspect.getsource(ss._assemble_amendments_block)
    assert "_collect_roll_call_round" not in src
    assert "pg_connect" not in src
    build = inspect.getsource(ss.build_snapshot)
    assert "_collect_roll_call_round" in build
    # A failure there must record an error, never crash the signer.
    assert 'snap["errors"].append' in build
