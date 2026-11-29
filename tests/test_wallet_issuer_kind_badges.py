"""Rendered /wallet HTML for each issuer kind, plus cross-module agreement.

Two code paths decided "is this blackholed" from the same AccountRoot:

    wallet_data.py   _master_disabled and not _regular_key
    issuer_facts     DisableMaster AND no SignerList
                     AND (RegularKey in sinks OR absent)

So a master-disabled account WITH a SignerList read blackholed on the public
page and False in the table. Those signers can still sign, which makes
"supply is frozen" a false statement rendered to visitors.

The AMM defect was narrower than I first claimed: the identity-greeting
already tested is_amm first, so a pool read "AMM Pool" correctly. The BADGE
ROW did not test it at all, so a pool rendered a blackhole badge under an
"AMM Pool" heading.

These assert the RENDERED MARKUP, not the helper return values, because the
two bugs this change fixes were both template-level: a flags-derived label
shadowed by an earlier branch, and a `{% else %}` fallback catching an
account it was never meant to describe. Unit-testing the verdict would have
missed both.
"""

import pytest
from jinja2 import Environment, FileSystemLoader

import issuer_kind as K

DM = K.LSF_DISABLE_MASTER
BADGE_ROW = "identity-badges-row"


def _render(**over):
    """Render just the identity card with a minimal data dict."""
    env = Environment(loader=FileSystemLoader("templates"),
                      extensions=["jinja2.ext.i18n"])
    env.install_null_translations()
    src = open("templates/wallet.html", encoding="utf-8").read()
    start = src.index('{% if data.is_protocol_account')
    end = src.index("{% if data.whale_flag %}", start)
    tpl = env.from_string(src[start:end])
    data = {"issuer_kind": K.KIND_ACCOUNT, "is_protocol_account": False,
            "is_blackholed": False, "is_blackholed_via_regular_key": False,
            "is_zero_account": False, "blackhole_regular_key": None}
    data.update(over)
    return tpl.render(data=data)


def _from_account(account_data, signer_list_present):
    """Build the render inputs the way wallet_data now does."""
    kind = K.classify(account_data)
    verdict = K.blackholed_verdict(account_data, signer_list_present, kind)
    return {
        "issuer_kind": kind,
        "is_protocol_account": K.is_protocol_account(kind),
        "is_blackholed": verdict is True,
        "is_blackholed_via_regular_key": K.blackholed_via_sink_key(
            account_data, signer_list_present, kind),
        "blackhole_regular_key": account_data.get("RegularKey"),
    }


# ── 1. AMM pool ─────────────────────────────────────────────────────

# A bare `"BLACKHOLED" not in html.upper()` is the WRONG assertion for the
# pool and vault cases: the approved hover text itself ends "...so it is not
# blackholed", so the substring legitimately appears. Assert on the BADGE --
# the blackhole CSS class and the badge labels -- not on the word.
NO_BLACKHOLE_BADGE = ("identity-badge-blackhole", "BLACKHOLED \u00b7 via",
                      "supply is frozen")


def _assert_no_blackhole_badge(html):
    up = html.upper()
    assert "IDENTITY-BADGE-BLACKHOLE" not in up, "blackhole badge rendered"
    assert "BLACKHOLED \u00b7 VIA" not in up
    assert "</SPAN> BLACKHOLED" not in up, "plain BLACKHOLED label rendered"
    assert "supply is frozen" not in html.lower()


def test_amm_pool_renders_pool_badge_and_never_blackholed():
    html = _render(**_from_account({"AMMID": "ABC", "Flags": DM}, False))
    assert "POOL ACCOUNT" in html
    _assert_no_blackhole_badge(html)
    # the only mention of the word is the reassuring hover text
    assert "not blackholed" in html.lower()


def test_amm_pool_hover_text_is_the_approved_wording():
    html = _render(**_from_account({"AMMID": "ABC", "Flags": DM}, False))
    assert ("Liquidity pool account created by the ledger itself. No one "
            "holds its keys, and its LP token supply changes with every "
            "deposit and withdrawal, so it is not blackholed.") in html


# ── 2. Vault ────────────────────────────────────────────────────────

def test_vault_renders_vault_badge_and_never_blackholed():
    html = _render(**_from_account({"VaultID": "V1", "Flags": DM}, False))
    assert "VAULT ACCOUNT" in html
    _assert_no_blackhole_badge(html)
    assert ("Vault account created by the ledger itself. No one holds its "
            "keys, and its balances change as deposits and withdrawals are "
            "processed, so it is not blackholed.") in html


# ── 3. Blackholed via sink key ──────────────────────────────────────

def test_blackholed_via_sink_key_renders_the_existing_badge():
    html = _render(**_from_account(
        {"Flags": DM, "RegularKey": K.ACCOUNT_ONE}, False))
    assert "BLACKHOLED · via RegularKey" in html
    assert "supply is frozen" in html.lower()
    assert "POOL ACCOUNT" not in html and "VAULT ACCOUNT" not in html


# ── 4. Master disabled WITH a signer list ───────────────────────────

def test_signer_list_account_says_blackholed_nowhere_on_the_page():
    """THE public-facing fix. Those signers can still sign, so 'supply is
    frozen' would be false. Before this change /wallet said blackholed."""
    html = _render(**_from_account(
        {"Flags": DM, "RegularKey": K.ACCOUNT_ONE}, True))
    assert "BLACKHOLED" not in html.upper()
    assert "blackholed" not in html.lower()
    assert "supply is frozen" not in html.lower()
    assert BADGE_ROW not in html, "no badge row should render at all"


def test_signer_list_with_absent_key_also_not_blackholed():
    html = _render(**_from_account({"Flags": DM}, True))
    assert "BLACKHOLED" not in html.upper()


# ── 5. Normal account ───────────────────────────────────────────────

def test_normal_account_renders_no_badge_row():
    html = _render(**_from_account({"Flags": 0}, False))
    assert BADGE_ROW not in html
    assert "BLACKHOLED" not in html.upper()
    assert "POOL ACCOUNT" not in html


# ── 6. Cross-module agreement ───────────────────────────────────────

CASES = [
    ({"AMMID": "A", "Flags": DM}, False),
    ({"VaultID": "V", "Flags": DM}, False),
    ({"Flags": DM, "RegularKey": K.ACCOUNT_ONE}, False),
    ({"Flags": DM, "RegularKey": K.ACCOUNT_ZERO}, False),
    ({"Flags": DM}, False),
    ({"Flags": DM, "RegularKey": K.ACCOUNT_ONE}, True),
    ({"Flags": DM, "RegularKey": "rLiveKey"}, False),
    ({"Flags": 0}, False),
    ({"Flags": 0, "RegularKey": K.ACCOUNT_ONE}, True),
]


@pytest.mark.parametrize("account_data,signers", CASES)
def test_writer_and_wallet_agree_on_the_same_account(account_data, signers):
    """The disagreement this whole change exists to remove. issuer_facts and
    /wallet must derive the SAME verdict from the same AccountRoot."""
    import issuer_facts_writer as W

    kind = K.classify(account_data)
    wallet_verdict = K.blackholed_verdict(account_data, signers, kind)
    writer_verdict = W.derive_flags(
        account_data.get("Flags", 0),
        account_data.get("RegularKey"),
        signers,
        kind)["blackholed"]
    assert wallet_verdict is writer_verdict, (
        f"{account_data} signers={signers}: "
        f"wallet={wallet_verdict!r} writer={writer_verdict!r}")


def test_writer_kind_constants_are_the_shared_ones():
    import issuer_facts_writer as W
    assert (W.KIND_ACCOUNT, W.KIND_AMM, W.KIND_VAULT, W.KIND_OTHER) == (
        K.KIND_ACCOUNT, K.KIND_AMM_POOL, K.KIND_VAULT, K.KIND_OTHER_PROTOCOL)
