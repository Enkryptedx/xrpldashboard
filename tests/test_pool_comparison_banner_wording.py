"""Pool-comparison banner wording (Charlie ruling 2026-09-20 late-late).

On a ticker-collision token detail page the banner reads the CANONICAL
ISSUER'S name in possessive form, not the token's brand name.
- RLUSD is issued by "Ripple" → the banner reads "Ripple's RLUSD",
  NOT "Ripple USD's RLUSD" (Ripple USD is the token brand, not the org).
- USDC is issued by "Circle" → "Circle's USDC", not "Circle USDC's USDC".

Data lives in `ticker_canonical_issuers.json` as `issuer_name`; if
absent the pool_comparison dict falls back to `brand`. Adding a new
canonical ticker without `issuer_name` won't fail this test — this
test asserts the shape for the tickers we have annotated today.

HERMETIC (2026-12-11). Until today this file was in no ci.yml step and
the banner test could not have passed anywhere: with no DB the pools
list comes back empty, `_canonical_pool_comparison` returns None, and
the template gates the whole box on that dict — so the page rendered
200 with no banner and the assertion failed identically on unmodified
main. It also drove the route against the LIVE node (8x POST
s1.ripple.com:51234 per run), which CI must never depend on.

The fix stubs `_canonical_pool_comparison`'s INPUTS per call site —
`_amm_pools_holding` and `_amm_reserves_cached` — with a canned
impostor/canonical pool shape, so the REAL comparison builder and the
REAL template run and this test locks the actual call site rather than
a copy of the f-string. The four node/UNL call sites are stubbed to
their total-failure shapes and a fail-closed socket sentinel sits
BEHIND them, so a new network call site reds this test instead of
hiding. `test_the_hermetic_guard_is_not_vacuous` is the sentinel's
positive control: a guard that failed to install also reports zero
attempts.
"""
from __future__ import annotations

import socket

import pytest

import app as app_module
import network_state
import price_oracle
import sovereign_tunnel_client
import token_data
import xrpl_client


RLUSD_HEX = "524C555344000000000000000000000000000000"
IMPOSTOR_ISSUER = "rLUSDtykL2NVz3HJe1Jqoc7dsxWFVcsmuK"
# ticker_canonical_issuers.json: RLUSD -> issuer_name "Ripple",
# brand "Ripple USD". The banner must use the former.
CANONICAL_ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"

IMPOSTOR_RLUSD = f"/token/{RLUSD_HEX}/{IMPOSTOR_ISSUER}"

IMPOSTOR_AMM = "rImpostorPooL1111111111111111111"
CANONICAL_AMM = "rCanonicalPooL222222222222222222"

_FETCHED_AT = "2026-12-11T10:00:00Z"

# Deliberately lopsided: the canonical pool dwarfs the impostor's, which
# is the whole point of the comparison box.
_RESERVES = {
    IMPOSTOR_AMM: {
        "xrp_drops": 412_500_000,
        "xrp": 412.5,
        "other_amount": "118.4",
        "other_currency": RLUSD_HEX,
        "other_issuer": IMPOSTOR_ISSUER,
        "fetched_at_iso": _FETCHED_AT,
    },
    CANONICAL_AMM: {
        "xrp_drops": 2_151_573_250_000,
        "xrp": 2_151_573.25,
        "other_amount": "1563247",
        "other_currency": RLUSD_HEX,
        "other_issuer": CANONICAL_ISSUER,
        "fetched_at_iso": _FETCHED_AT,
    },
}

_NET_ATTEMPTS: list = []


def _pool(account, lp_balance):
    """One row in the shape `_amm_pools_holding` returns."""
    return {
        "account": account,
        "account_short": token_data._short_addr(account),
        "other_display": "XRP",
        "other_issuer_short": None,
        "fee_pct": 0.5,
        "lp_balance": lp_balance,
    }


def _fake_amm_pools_holding(currency, issuer):
    """Canned index lookup. Both call sites go through here: the route
    fetches the impostor's pools, and `_canonical_pool_comparison`
    fetches the canonical issuer's."""
    if currency != RLUSD_HEX:
        return []
    if issuer == IMPOSTOR_ISSUER:
        return [_pool(IMPOSTOR_AMM, "1000000")]
    if issuer == CANONICAL_ISSUER:
        return [_pool(CANONICAL_AMM, "9000000")]
    return []


def _fake_amm_reserves_cached(amm_account):
    """Canned amm_info reserves; None for anything unexpected, which is
    the real function's fail-open shape."""
    return _RESERVES.get(amm_account)


def _blocked(kind):
    def _raise(*args, **kwargs):
        _NET_ATTEMPTS.append((kind, args[:1]))
        raise OSError(f"hermetic CI guard: {kind} attempted {args[:1]!r}")

    return _raise


@pytest.fixture(scope="module")
def client():
    mp = pytest.MonkeyPatch()

    # The inputs to the function under test, per call site.
    mp.setattr(token_data, "_amm_pools_holding", _fake_amm_pools_holding,
               raising=True)
    mp.setattr(token_data, "_amm_reserves_cached", _fake_amm_reserves_cached,
               raising=True)

    # The four node/UNL call sites every rendered route can reach, each
    # stubbed to its total-failure shape (these routes degrade rather
    # than 500 when the node is unreachable, and that is the property
    # CI should hold).
    mp.setattr(sovereign_tunnel_client.SovereignFetcher, "_try_public",
               lambda *a, **k: None, raising=True)
    mp.setattr(sovereign_tunnel_client.SovereignFetcher, "_try_tunnel",
               lambda *a, **k: None, raising=True)
    mp.setattr(xrpl_client, "_post_rpc", lambda *a, **k: None, raising=True)
    mp.setattr(price_oracle, "_amm_fetch_blocking", lambda *a, **k: None,
               raising=True)
    mp.setattr(network_state, "_fetch_unl", lambda *a, **k: None, raising=True)
    # A cached "ok" from an earlier import skips the probe and changes
    # which branch runs.
    mp.setattr(xrpl_client, "_health",
               {"checked_at": 0.0, "ok": False, "reason": "uninitialized"},
               raising=True)

    # Fail-closed sentinel BEHIND the stubs: records and raises, never
    # returns canned data, so it cannot mask a regression.
    mp.setattr(socket, "create_connection", _blocked("create_connection"),
               raising=True)
    mp.setattr(socket, "getaddrinfo", _blocked("getaddrinfo"), raising=True)
    mp.setattr(socket.socket, "connect", _blocked("socket.connect"),
               raising=True)

    yield app_module.app.test_client()
    mp.undo()


def test_the_hermetic_guard_is_not_vacuous(client):
    """Positive control: a sentinel that failed to install would also
    report zero attempts, making every no-network assertion vacuous."""
    before = len(_NET_ATTEMPTS)
    with pytest.raises(OSError):
        socket.create_connection(("s1.ripple.com", 51234), timeout=1)
    assert len(_NET_ATTEMPTS) == before + 1
    del _NET_ATTEMPTS[before:]  # don't leave the control in the ledger


def test_rlusd_impostor_banner_uses_issuer_possessive(client):
    before = len(_NET_ATTEMPTS)
    r = client.get(IMPOSTOR_RLUSD)
    assert r.status_code == 200
    body = r.data.decode()

    # The comparison box must actually be on the page; without it the
    # wording assertions below would be vacuous (this is how the test
    # failed on main: 200, no banner).
    assert "ticker-collision-compare" in body, (
        "The impostor-vs-canonical comparison box did not render, so the "
        "wording assertions below prove nothing. _canonical_pool_comparison "
        "returned None — check the canned pool/reserve stubs still match "
        "the shapes _amm_pools_holding and _amm_reserves_cached return."
    )

    assert "not Ripple's RLUSD" in body, (
        "Expected banner to read 'not Ripple's RLUSD' (issuer-possessive). "
        "If it reads 'not Ripple USD's RLUSD', the template is still "
        "using canonical_brand (token brand) instead of "
        "canonical_issuer_name (issuer org)."
    )
    # The pool-holdings line uses the same possessive.
    assert "Ripple's RLUSD/XRP pool holds" in body, (
        "Expected 'Ripple's RLUSD/XRP pool holds …' — the second "
        "possessive form in the banner must also use the issuer name."
    )
    # Regression: the token brand string must NOT appear in the banner.
    # (Elsewhere on the page the token brand 'Ripple USD' may legitimately
    # render, e.g. the display header, so we anchor on the two banner
    # phrasings.)
    for wrong in ("not Ripple USD's RLUSD", "Ripple USD's RLUSD/XRP pool holds"):
        assert wrong not in body, (
            f"Regression: banner is using the token brand instead of the "
            f"issuer name — found {wrong!r} on {IMPOSTOR_RLUSD}."
        )

    assert _NET_ATTEMPTS[before:] == [], (
        f"Route reached the network despite the stubs: "
        f"{_NET_ATTEMPTS[before:]!r}. Add the new call site to the fixture."
    )


def test_registry_has_issuer_name_where_canonical_issuer_set():
    """Any ticker with a canonical_issuers list must expose an
    issuer_name so the possessive comparison reads as the org name.
    Fallback to brand still works — this test surfaces tickers we
    should annotate BEFORE they end up in the banner rendering.
    """
    from token_data import _load_canonical_registry
    reg = _load_canonical_registry()
    missing = []
    for ticker, entry in reg.items():
        if entry.get("canonical_issuers"):
            if not entry.get("issuer_name"):
                missing.append(ticker)
    assert not missing, (
        f"Tickers with canonical_issuers but no issuer_name: {missing}. "
        f"Add 'issuer_name' to the registry entry so the pool-comparison "
        f"banner reads as the issuer's org, not the token brand."
    )
