"""Token/token AMM pools must not invent an XRP side.

~7,887 pools are token/token. The old page assumed one side was always XRP:
it took holdings_token[0] (the LARGEST holding) as "the paired token" and
divided by balance_xrp, which on a token/token pool is just the account
reserve. A visitor saw, on rB3bK9PnHueTTabMVHedKuBzG5RSFYAUEH:

    Spot price   1 XRP = 0.0000 USD.Bitstamp
    XRP reserve  0 XRP
    "its XRP balance and top token holding above are the pool reserves"
    canvas       0 XRP in pool          (poolXrp = xrpReserve * 2 = 0)

All false. XRP pools must render exactly as before.

Hermetic: no database, no network, no RPC. The data layer is exercised
through its pure helpers; the template is rendered through the Flask test
client with fetch_wallet_data_cached patched, so the assertions are against
the HTML a visitor actually receives.
"""
from __future__ import annotations

import re

import pytest

import app as A
import wallet_data as wd


# ── the pool's own asset order ───────────────────────────────────────────

def test_amm_asset_spec_reads_both_shapes():
    """amm_info sends a drops STRING for XRP and a dict for an IOU; the
    local index sends {currency: "XRP"} and {currency, issuer}."""
    assert wd._amm_asset_spec("1000000") == {
        "is_xrp": True, "currency": "XRP", "issuer": None}
    assert wd._amm_asset_spec({"currency": "XRP"}) == {
        "is_xrp": True, "currency": "XRP", "issuer": None}
    iou = wd._amm_asset_spec(
        {"currency": "USD", "issuer": "rBitstamp", "value": "9.9"})
    assert iou == {"is_xrp": False, "currency": "USD", "issuer": "rBitstamp"}
    assert wd._amm_asset_spec(None) is None
    assert wd._amm_asset_spec({}) is None


def test_asset_order_is_the_pools_order_not_balance_size():
    """THE regression this guards. Asset/Asset2 is the pool's declared
    order; taking the larger holding could flip USD.Bitstamp/RLUSD to
    RLUSD/USD.Bitstamp whenever the second reserve happened to be bigger."""
    a = {"currency": "USD", "issuer": "rBitstamp", "value": "9.9"}
    b = {"currency": "RLUSD", "issuer": "rRipple", "value": "9.4"}
    assert [s["currency"] for s in wd._amm_ordered_assets(a, b)] == ["USD", "RLUSD"]
    # ...and the order does NOT change when the SECOND asset is larger.
    big_b = {"currency": "RLUSD", "issuer": "rRipple", "value": "9999999"}
    assert [s["currency"] for s in wd._amm_ordered_assets(a, big_b)] == ["USD", "RLUSD"]


def test_ordered_assets_marks_the_xrp_side_either_way_round():
    xrp_first = wd._amm_ordered_assets("5000000", {"currency": "RLUSD", "issuer": "r1"})
    assert [s["is_xrp"] for s in xrp_first] == [True, False]
    xrp_second = wd._amm_ordered_assets({"currency": "RLUSD", "issuer": "r1"}, "5000000")
    assert [s["is_xrp"] for s in xrp_second] == [False, True]
    tok_tok = wd._amm_ordered_assets(
        {"currency": "USD", "issuer": "r1"}, {"currency": "RLUSD", "issuer": "r2"})
    assert [s["is_xrp"] for s in tok_tok] == [False, False]


def test_ordered_assets_returns_none_when_a_side_is_unreadable():
    assert wd._amm_ordered_assets(None, {"currency": "USD", "issuer": "r1"}) is None
    assert wd._amm_ordered_assets({"currency": "USD", "issuer": "r1"}, {}) is None


# ── rendering ────────────────────────────────────────────────────────────

POOL_ADDR = "rB3bK9PnHueTTabMVHedKuBzG5RSFYAUEH"


def _pool_flow(has_xrp_side, **over):
    """pool_flow as the data layer builds it."""
    base = {
        "xrp_in": 0.0, "xrp_out": 0.0, "swap_count": 0,
        "xrp_in_24h": 0.0, "xrp_out_24h": 0.0, "swap_count_24h": 0,
        "volume_24h_xrp": 0.0, "window_seconds": 604800,
        "last_swap_age_s": None, "swaps": [],
        "has_xrp_side": has_xrp_side,
    }
    if has_xrp_side:
        base.update(
            current_price=0.9398, xrp_reserve=1900461.5,
            token_reserve=1786092.4, token_label="RLUSD",
            reserve_a=1900461.5, reserve_b=1786092.4,
            label_a="XRP", label_b="RLUSD",
            xrp_in=1000.0, xrp_out=400.0, swap_count=196)
    else:
        base.update(
            current_price=0.9546, xrp_reserve=0.0,
            token_reserve=9.4569, token_label="RLUSD",
            reserve_a=9.9070, reserve_b=9.4569,
            label_a="USD.Bitstamp \u00b7 informal source", label_b="RLUSD")
    base.update(over)
    return base


class _Loose(dict):
    """Wallet data with benign defaults for everything not under test.

    The wallet template reads dozens of fields (pct_locked, flags, sourcing
    rows...). Enumerating them here would be whack-a-mole and would break
    every time the page grows a stat. Jinja tries getattr before getitem, so
    one __getattr__ covers all of them and keeps the fixture focused on
    pool_flow, which is what these tests are actually about.
    """
    def __getattr__(self, key):
        return self.get(key, 0)


def _wallet_data(pool_flow, pair):
    return _Loose({
        "address": POOL_ADDR, "address_short": "rB3bK9\u2026AUEH",
        "is_amm": True, "is_vault": False, "amm_pair": pair,
        "pool_flow": pool_flow,
        "balance_xrp": pool_flow["xrp_reserve"],
        "holdings": [], "tokens_issued": [], "nodes": [], "counterparties": [],
        "tx_sample_size": 0, "lookback_days": 7,
        "sourcing": {"rows": []}, "error": None,
        "pct_locked": 0.0, "balance_locked": 0.0, "balance_available": 0.0,
    })


@pytest.fixture
def render(monkeypatch):
    """Render /wallet/<addr> with the data layer patched out."""
    def _render(pool_flow, pair="USD.Bitstamp/RLUSD"):
        monkeypatch.setattr(
            A, "fetch_wallet_data_cached",
            lambda addr, *a, **k: _wallet_data(pool_flow, pair))
        resp = A.app.test_client().get(f"/wallet/{POOL_ADDR}")
        return resp
    return _render


def _pool_region(html):
    """Just the pool widget + stat strip + reserves card.

    SCOPED ON PURPOSE: the nav carries an XRP/USD price chip on every page,
    so asserting "no XRP in the whole document" would fail on an unrelated
    element and tell us nothing about the pool card.
    """
    # Strip <style> FIRST: "Pool reserves" also appears in a CSS comment at
    # ~line 125, which is 68k characters EARLIER than data-pool. Slicing
    # before stripping made end < start and returned an empty string, so the
    # assertions were passing/failing against nothing.
    clean = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.S)
    start = clean.find('data-pool')
    if start == -1:
        return ''
    end = clean.find('Pool reserves', start)        # search FORWARD only
    if end != -1:
        end = clean.find('</section>', end)
    return clean[start: end if end != -1 else start + 20000]


def test_an_xrp_pool_is_unchanged(render):
    """XRP pools must look exactly as they do today."""
    r = render(_pool_flow(True), pair="XRP/RLUSD")
    assert r.status_code == 200
    seg = _pool_region(r.get_data(as_text=True))
    assert "1 XRP = 0.9398 RLUSD" in re.sub(r"\s+", " ", seg)
    assert "XRP reserve" in seg
    assert "XRP in" in seg and "XRP out" in seg
    assert "its XRP balance and top token holding" in r.get_data(as_text=True)
    # The token/token wording must NOT appear.
    assert "no XRP side to measure" not in seg
    assert "It holds no XRP side" not in r.get_data(as_text=True)


def test_a_token_token_pool_shows_no_xrp_anywhere_in_the_pool_card(render):
    r = render(_pool_flow(False))
    assert r.status_code == 200
    full = r.get_data(as_text=True)
    seg = _pool_region(full)
    flat = re.sub(r"\s+", " ", seg)

    # The three false statements are gone.
    assert "1 XRP =" not in flat
    assert "XRP reserve" not in flat
    assert "its XRP balance and top token holding" not in full

    # Both real assets, each in its own unit.
    assert "1 USD.Bitstamp \u00b7 informal source = 0.9546 RLUSD" in flat
    assert "9.9070 USD.Bitstamp \u00b7 informal source" in flat
    assert "9.4569 RLUSD" in flat

    # Swap count only -- no invented XRP in/out/net.
    assert "no XRP side to measure in/out" in flat
    assert "XRP in" not in flat and "XRP out" not in flat
    assert not re.search(r"net [+-]", flat)

    # The sentence names the actual assets and disclaims the XRP side.
    assert "It holds no XRP side" in full


def test_token_token_with_a_zero_reserve_on_one_side(render):
    """A drained A side has no spot price to state. It must say so rather
    than divide by zero or print a confident 0.0000."""
    pf = _pool_flow(False, reserve_a=0.0, current_price=None)
    r = render(pf)
    assert r.status_code == 200
    flat = re.sub(r"\s+", " ", _pool_region(r.get_data(as_text=True)))
    assert "unavailable" in flat
    assert "0.0000 RLUSD" not in flat
    # The other side is still reported, not dropped.
    assert "9.4569 RLUSD" in flat


def test_token_token_canvas_carries_pool_agnostic_data_attrs(render):
    """The canvas computed poolXrp = xrpReserve * 2, which is 0 here -- the
    source of '0 XRP in pool'. It now reads reserve-a/reserve-b."""
    r = render(_pool_flow(False))
    html = r.get_data(as_text=True)
    assert 'data-has-xrp-side="0"' in html
    assert 'data-reserve-a="9.907"' in html
    assert 'data-reserve-b="9.4569"' in html
    assert 'data-label-b="RLUSD"' in html


def test_empty_state_copy_no_longer_promises_an_xrp_reserve():
    """NOTE the escaped apostrophe: inside a Jinja _('...') the source reads
    `each pool\\'s`, not `each pool's`. My first version of this test asserted
    the rendered form against the raw file and failed on correct code."""
    src = open("templates/wallet.html", encoding="utf-8").read()
    flat = src.replace("\\'", "'")
    assert "each pool's reserves and projected fee earnings" in flat
    assert "each pool's XRP reserve" not in flat
