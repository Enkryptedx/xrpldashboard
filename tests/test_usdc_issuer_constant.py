"""Circle's USDC issuer is pinned in code and must match our verified record.

USDC is the ONLY cross-check that can qualify a price for the site. Every
other source -- GateHub, Bitstamp, as pool or as book -- may fail the check
but can never green-light a number. So the single address that decides
whether a price is servable deserves to be stated in code and changed only
by a reviewed edit.

token_names.json is written by a walker. A data file is far easier to change
than a constant, and a silently swapped issuer would let the wrong token
vouch for the site's price while every test still passed. These tests fail
the moment the two disagree.

Hermetic: no database, no network, no XRPL.
"""
from __future__ import annotations

import json
import os

import pytest

import price_health as H


def _usdc_records(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return [r for r in data.values()
            if isinstance(r, dict)
            and str(r.get("currency_display", "")).upper() == "USDC"]


def test_the_pinned_constant_matches_token_names_json():
    """The whole point of the pin."""
    records = _usdc_records(H._TOKEN_NAMES)
    assert records, "no USDC record in token_names.json"
    assert [r["issuer"] for r in records] == [H.USDC_ISSUER]


def test_the_verified_record_is_toml_verified_against_circle():
    """A tier downgrade is as dangerous as an address swap: an issuer that is
    no longer toml-verified against circle.com has not proven it is Circle."""
    rec = _usdc_records(H._TOKEN_NAMES)[0]
    assert rec.get("tier") == "toml"
    assert "circle.com" in str(rec.get("verified_via") or "")


def test_verified_usdc_issuer_returns_the_pinned_address():
    assert H.verified_usdc_issuer() == H.USDC_ISSUER


def test_a_swapped_issuer_raises_rather_than_being_trusted(tmp_path):
    """The failure mode this pin exists to stop.

    An attacker-controlled or merely mistaken edit to token_names.json must
    NOT silently become the address the price check trusts.
    """
    rec = dict(_usdc_records(H._TOKEN_NAMES)[0])
    rec["issuer"] = "rAttackerControlledAddressDoesNotMatchThePin"
    p = tmp_path / "token_names.json"
    p.write_text(json.dumps({"fake": rec}), encoding="utf-8")

    with pytest.raises(ValueError) as err:
        H.verified_usdc_issuer(str(p))
    assert "does not match the pinned" in str(err.value)


def test_an_unverified_tier_still_raises(tmp_path):
    """Pre-existing guard, kept under test: the pin must not become the only
    check and quietly let a self-attested record through."""
    rec = dict(_usdc_records(H._TOKEN_NAMES)[0])
    rec["tier"] = "self"
    rec["verified_via"] = "https://example.invalid/token.toml"
    p = tmp_path / "token_names.json"
    p.write_text(json.dumps({"fake": rec}), encoding="utf-8")

    with pytest.raises(ValueError) as err:
        H.verified_usdc_issuer(str(p))
    assert "not toml-verified" in str(err.value)


def test_the_constant_is_not_an_absolute_path_or_placeholder():
    """Cheap shape check: an XRPL classic address, not a leftover stub."""
    assert H.USDC_ISSUER.startswith("r")
    assert 25 <= len(H.USDC_ISSUER) <= 35
    assert not os.path.isabs(H.USDC_ISSUER)


def test_token_names_path_is_module_relative_not_machine_specific():
    """The bug GitHub CI caught on the #222 branch: _TOKEN_NAMES was
    hardcoded to /Users/charliebruce/..., which exists on exactly one
    machine, so it raised on Render and the Lenovo.

    NOTE ON HOW THIS IS CHECKED -- two wrong versions preceded this one.

    1. `assert "/Users/" not in H._TOKEN_NAMES` is useless: the RESOLVED
       path legitimately contains /Users/ on this Mac because the checkout
       lives there. It failed against perfectly correct code.
    2. Grepping the raw SOURCE for '"/Users/' then matched the COMMENT in
       price_health.py that documents the original bug -- the test flagged
       its own explanatory note.

    So: parse the AST and inspect real string CONSTANTS. Comments do not
    appear in an AST, which is exactly the distinction that matters here.
    """
    import ast

    tree = ast.parse(open(H.__file__, encoding="utf-8").read())
    bad = [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value.startswith(("/Users/", "/home/", "/opt/render"))
    ]
    assert not bad, f"machine-specific path literal in price_health.py: {bad}"

    # ...and that it resolves next to the module, wherever that module is.
    assert H._TOKEN_NAMES.endswith("token_names.json")
    assert os.path.dirname(os.path.abspath(H.__file__)) == \
        os.path.dirname(H._TOKEN_NAMES)
