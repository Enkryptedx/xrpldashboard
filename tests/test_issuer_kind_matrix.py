"""issuer_kind x blackholed: the full matrix, plus the one-call signer lookup.

AMM pools are protocol-created pseudo-accounts: master key disabled, no
RegularKey, no SignerList, BY DESIGN. That is indistinguishable from a
maximally blackholed account unless you read AMMID -- which is how all 255
rows the 2026-09-06 load marked blackholed=TRUE turned out to be AMM pools,
every one of them, with nothing else in the table marked at all.

`blackholed` means "supply cannot change". An LP token's supply changes on
every deposit and withdrawal, so for a pool neither TRUE nor FALSE is honest
and NULL is the only correct value. I argued these pools were "maximally
locked, therefore blackholed" -- reasoning about signing authority when the
field is about supply.

The lookup is now ONE account_info with signer_lists=true. The old two-call
version used account_objects with a type filter and no pagination; verified
three ways it agreed 10/10 on the sample, so it was not returning wrong
answers -- but a SignerList on a busy account can sit beyond the first page,
so it was one unlucky account away from flipping blackholed to true.
"""

import pytest

import issuer_facts_writer as W

ZERO = "rrrrrrrrrrrrrrrrrrrrrhoLvTp"
ONE = "rrrrrrrrrrrrrrrrrrrrBZbvji"
DM = W.LSF_DISABLE_MASTER


# ── classification ──────────────────────────────────────────────────

@pytest.mark.parametrize("ad,want", [
    ({"Account": "r1"}, W.KIND_ACCOUNT),
    ({"Account": "r1", "AMMID": "ABC"}, W.KIND_AMM),
    # VaultID moved from other_protocol to its own kind on 2026-11-29, so
    # /wallet can show a plain "VAULT ACCOUNT" badge instead of a generic one.
    # This expectation is the one the full replay caught contradicting the
    # shared module.
    ({"Account": "r1", "VaultID": "ABC"}, W.KIND_VAULT),
    # A named protocol object with no badge of its own. Without at least one
    # of these, KIND_OTHER_PROTOCOL became UNREACHABLE the moment VaultID got
    # its own kind -- a dead branch still handled by both the template and the
    # writer.
    ({"Account": "r1", "XChainBridge": "B"}, W.KIND_OTHER),
    ({"Account": "r1", "BridgeID": "B"}, W.KIND_OTHER),
])
def test_classify_issuer(ad, want):
    assert W.classify_issuer(ad) == want


def test_amm_wins_over_other_markers():
    """A pool carrying both must classify as the pool, not generic."""
    assert W.classify_issuer({"AMMID": "A", "VaultID": "B"}) == W.KIND_AMM


def test_an_unknown_marker_still_classifies_as_account():
    """Deliberate: a NEW pseudo-account marker must fail LOUDLY here as
    `account` rather than silently acquiring a blackholed verdict. If XRPL
    adds one, this test is the thing that should be updated."""
    assert W.classify_issuer({"SomeFutureID": "X"}) == W.KIND_ACCOUNT


# ── the rule matrix, for issuer_kind=account ────────────────────────

@pytest.mark.parametrize("regkey,signers,want", [
    (ONE,    False, True),    # sink key, no signer list
    (ZERO,   False, True),    # the other sink
    (None,   False, True),    # NO key at all -> no signing path
    (ONE,    True,  False),   # signers can still sign
    (ZERO,   True,  False),
    (None,   True,  False),
    ("rLive", False, False),  # a live regular key signs
    ("rLive", True,  False),
])
def test_account_rule_with_master_disabled(regkey, signers, want):
    got = W.derive_flags(DM, regkey, signers, W.KIND_ACCOUNT)["blackholed"]
    assert got is want, (regkey, signers, got)


@pytest.mark.parametrize("regkey", [ONE, ZERO, None, "rLive"])
@pytest.mark.parametrize("signers", [False, True])
def test_master_enabled_is_never_blackholed(regkey, signers):
    """The master key still signs, whatever else is set."""
    assert W.derive_flags(0, regkey, signers, W.KIND_ACCOUNT)["blackholed"] is False


# ── NULL for non-account kinds, unconditionally ─────────────────────

@pytest.mark.parametrize("kind", [W.KIND_AMM, W.KIND_VAULT, W.KIND_OTHER])
@pytest.mark.parametrize("flags", [0, DM])
@pytest.mark.parametrize("regkey", [None, ONE, "rLive"])
@pytest.mark.parametrize("signers", [False, True])
def test_non_account_kinds_are_always_null(kind, flags, regkey, signers):
    """Not False -- NULL. False would read as "this issuer can mint more",
    which is true of a pool but makes the field meaningless. 24 combinations;
    none may produce a boolean."""
    assert W.derive_flags(flags, regkey, signers, kind)["blackholed"] is None


def test_other_flags_still_decode_for_a_pool():
    """Only blackholed is suppressed; the rest are real observations."""
    f = W.derive_flags(DM | W.LSF_DEFAULT_RIPPLE, None, False, W.KIND_AMM)
    assert f["default_ripple"] is True
    assert f["blackholed"] is None


# ── the one-call lookup, incl. beyond-first-page ────────────────────

def _info(ad, signer_lists=None, top_level=None):
    out = {"account_data": dict(ad)}
    if signer_lists is not None:
        out["account_data"]["signer_lists"] = signer_lists
    if top_level is not None:
        out["signer_lists"] = top_level
    return out


def test_fetch_issuer_makes_exactly_one_rpc_call(monkeypatch):
    """The whole point of signer_lists=true: no second call, so no
    pagination to get wrong. Halves 28,735 RPC to ~14,400."""
    calls = []

    def fake(method, params, tries=3):
        calls.append((method, params))
        return _info({"Account": "rA", "Flags": 0})

    monkeypatch.setattr(W, "rpc", fake)
    W.fetch_issuer("rA", 1)
    assert len(calls) == 1, calls
    assert calls[0][0] == "account_info"
    assert calls[0][1].get("signer_lists") is True


def test_a_signer_list_beyond_the_first_page_is_still_seen(monkeypatch):
    """THE regression the old lookup risked.

    Simulates an account with ~900 objects whose SignerList would land on
    page 3 of account_objects. signer_lists=true returns it inline, so the
    page it *would* have occupied is irrelevant -- and crucially blackholed
    must come out False, not True.
    """
    big = [{"SignerEntries": [{"Account": "rS1"}, {"Account": "rS2"}]}]

    def fake(method, params, tries=3):
        assert method == "account_info", "must not fall back to pagination"
        return _info({"Account": "rA", "Flags": DM, "RegularKey": ONE,
                      "OwnerCount": 900}, signer_lists=big)

    monkeypatch.setattr(W, "rpc", fake)
    row = W.fetch_issuer("rA", 1)
    assert row["has_signer_list"] is True
    assert row["blackholed"] is False, (
        "a signer list anywhere defeats blackholed; the old first-page-only "
        "lookup would have missed this one and reported True"
    )


def test_signer_list_at_top_level_v1_shape_is_also_read(monkeypatch):
    """API v1 puts signer_lists beside account_data, v2 inside it. Reading
    only one shape would turn "has a signer list" into "has none" on a
    server-version change, flipping blackholed to true."""
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: _info(
        {"Account": "rA", "Flags": DM, "RegularKey": ONE},
        top_level=[{"SignerEntries": [{"Account": "rS"}]}]))
    row = W.fetch_issuer("rA", 1)
    assert row["has_signer_list"] is True
    assert row["blackholed"] is False


def test_a_pool_fetches_as_amm_with_null_blackholed(monkeypatch):
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: _info(
        {"Account": "rP", "Flags": DM | W.LSF_DEFAULT_RIPPLE, "AMMID": "X"}))
    row = W.fetch_issuer("rP", 1)
    assert row["issuer_kind"] == W.KIND_AMM
    assert row["blackholed"] is None
    assert row["has_signer_list"] is False


# ── error capture for unresolved issuers ───────────────────────────

def test_an_rpc_error_is_recorded_with_its_reason(monkeypatch):
    """The first full dry run said "unresolved: 60" with no identities and no
    reasons, so "why did those fail" was unanswerable afterwards."""
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "error": "actNotFound", "error_message": "Account not found."})
    errs = {}
    assert W.fetch_issuer("rGone", 1, errs) is None
    assert "rGone" in errs and "not found" in errs["rGone"].lower()


def test_empty_account_data_is_recorded_distinctly(monkeypatch):
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {"account_data": {}})
    errs = {}
    assert W.fetch_issuer("rX", 1, errs) is None
    assert errs["rX"] == "empty_account_data"


# ── flip counting: NULL is a third state ───────────────────────────

def _plan_for(old_bh, new_bh, kind):
    old = {"rA": {"blackholed": old_bh, "domain": "x",
                  "domain_two_way_proof": "pass"}}
    new = {"rA": {"issuer": "rA", "issuer_kind": kind, "domain": "x",
                  "account_flags": 0, "blackholed": new_bh,
                  "default_ripple": False, "transfer_rate": None,
                  "require_auth": False, "has_signer_list": False,
                  "regular_key": None, "observed_ledger_idx": 1}}
    return W.plan_changes(["rA"], old, new)["blackholed_transitions"]


def test_tri_state_helper():
    assert (W._tri(True), W._tri(False), W._tri(None)) == ("true", "false", "null")


def test_true_to_null_is_never_counted_as_true_to_false():
    """THE regression. The old counter did bool(old), bool(new), and
    bool(None) is False, so every true->NULL was filed as true->false. The
    2026-11-29 dry run reported "True->False 254" when all 254 were AMM pools
    going to NULL -- right behaviour, wrong label, which reads as correct and
    is therefore the worse of the two failures."""
    t = _plan_for(True, None, W.KIND_AMM)
    assert t == {"true->null": ["rA"]}, t
    assert "true->false" not in t


@pytest.mark.parametrize("old_bh,new_bh,kind,key", [
    (False, True, W.KIND_ACCOUNT, "false->true"),
    (True, False, W.KIND_ACCOUNT, "true->false"),
    (None, True, W.KIND_ACCOUNT, "null->true"),
    (None, False, W.KIND_ACCOUNT, "null->false"),
    (False, None, W.KIND_AMM, "false->null"),
])
def test_each_transition_gets_its_own_key(old_bh, new_bh, kind, key):
    t = _plan_for(old_bh, new_bh, kind)
    assert list(t) == [key], t


@pytest.mark.parametrize("bh,kind", [
    (True, W.KIND_ACCOUNT), (False, W.KIND_ACCOUNT), (None, W.KIND_AMM)])
def test_no_change_records_no_transition(bh, kind):
    """Including null->null, which bool() comparison would also have hidden."""
    assert _plan_for(bh, bh, kind) == {}


def test_upsert_never_writes_the_protected_columns():
    for col in ("first_ledger_seen", "trustline_count", "first_seen_at"):
        assert col not in W._UPSERT_COLS
    assert "issuer_kind" in W._UPSERT_COLS
