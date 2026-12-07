"""(b) `token_prices.refresh_reserves_from_node` re-reads amm_info from OUR
node for the pools that will actually be priced.

Why (2026-12-06): a full `rank_amms` pass takes ~24h over ~31K pools at
pacing <=1/s, but the walker runs hourly and re-derived prices from the last
COMPLETED pass's on-disk reserves — so prices were up to a day old while
being stamped "now". RLUSD held one price across 20 consecutive hourly rows.

The contract these tests pin:
  * only XRP-paired pools clearing the floor are ASKED about (cost control);
  * a failed or malformed read EXCLUDES the pool rather than passing stale
    numbers through — publishing a day-old reserve under a fresh timestamp
    is the bug being fixed;
  * both pool orientations (xrp_first / xrp_second) write back correctly.

Hermetic: the node client is injected. No DB, no network.
"""

from __future__ import annotations

import token_prices as tp

TOK = "524C555344000000000000000000000000000000"
ISS = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"


def pool(cur=TOK, iss=ISS, xrp=5000.0, tok=1000.0, kind="xrp_first",
         acct="rAMM"):
    if kind == "xrp_first":
        return {"kind": kind, "amm_account": acct,
                "asset_a": {"currency": "XRP"},
                "asset_b": {"currency": cur, "issuer": iss},
                "amount_a": xrp, "amount_b": tok}
    return {"kind": kind, "amm_account": acct,
            "asset_a": {"currency": cur, "issuer": iss},
            "asset_b": {"currency": "XRP"},
            "amount_a": tok, "amount_b": xrp}


def amm_result(cur=TOK, iss=ISS, xrp_drops="2083513874373", value="1610494.215447"):
    return {"amm": {"amount": xrp_drops,
                    "amount2": {"currency": cur, "issuer": iss, "value": value}}}


class FakeResp:
    def __init__(self, result):
        self.result = result


class FakeClient:
    """Records which assets were asked about; raises or returns per-currency."""

    def __init__(self, by_currency):
        self.by_currency = by_currency
        self.asked = []

    def request(self, req):
        cur = req.asset2.currency
        self.asked.append(cur)
        r = self.by_currency.get(cur, KeyError(f"unexpected ask: {cur}"))
        if isinstance(r, BaseException):
            raise r
        return FakeResp(r)


# ------------------------------------------------------------ selection

def test_only_xrp_paired_pools_above_floor_are_asked():
    pools = [
        pool(cur="AAA", xrp=5000.0),                        # ask
        pool(cur="BBB", xrp=10.0),                          # below floor
        {"kind": "iou_iou", "asset_a": {"currency": "AAA", "issuer": "r1"},
         "asset_b": {"currency": "BBB", "issuer": "r2"},
         "amount_a": 1, "amount_b": 2},                     # not XRP-paired
    ]
    c = FakeClient({"AAA": amm_result(cur="AAA")})
    fresh, stats = tp.refresh_reserves_from_node(pools, client=c)
    assert c.asked == ["AAA"]
    assert stats["candidates"] == 1
    assert len(fresh) == 1


def test_pools_to_refresh_is_pure_and_uses_last_known_reserve():
    assert len(tp.pools_to_refresh([pool(xrp=tp.MIN_POOL_XRP_RESERVE)])) == 1
    assert tp.pools_to_refresh([pool(xrp=tp.MIN_POOL_XRP_RESERVE - 1)]) == []


def test_token_asset_of_rejects_non_xrp_pairs():
    assert tp.token_asset_of(pool()) == (TOK, ISS)
    assert tp.token_asset_of({"kind": "iou_iou"}) is None
    assert tp.token_asset_of(pool(iss="")) is None


# ------------------------------------------------------------ refresh

def test_reserves_are_replaced_with_live_values_xrp_first():
    p = pool(xrp=2151573.248033, tok=1563247.063496546)
    c = FakeClient({TOK: amm_result()})
    fresh, stats = tp.refresh_reserves_from_node([p], client=c)
    assert stats["refreshed"] == 1 and stats["failed"] == 0
    assert fresh[0]["amount_a"] == 2083513.874373
    assert fresh[0]["amount_b"] == 1610494.215447
    # input must not be mutated in place
    assert p["amount_a"] == 2151573.248033


def test_reserves_are_replaced_with_live_values_xrp_second():
    p = pool(kind="xrp_second", xrp=2151573.248033, tok=1563247.063496546)
    c = FakeClient({TOK: amm_result()})
    fresh, _ = tp.refresh_reserves_from_node([p], client=c)
    # XRP side is amount_b for this orientation
    assert fresh[0]["amount_b"] == 2083513.874373
    assert fresh[0]["amount_a"] == 1610494.215447


def test_derived_price_matches_the_node_not_the_stale_disk_value():
    """End-to-end: the frozen 1.376349 must become the live 1.293711."""
    p = pool(xrp=2151573.248033, tok=1563247.063496546)
    stale_rows, _, _ = tp.derive_prices_from_pools([p], 123)
    assert round(stale_rows[0]["xrp_price"], 6) == 1.376349

    c = FakeClient({TOK: amm_result()})
    fresh, _ = tp.refresh_reserves_from_node([p], client=c)
    live_rows, _, _ = tp.derive_prices_from_pools(fresh, 123)
    assert round(live_rows[0]["xrp_price"], 6) == 1.293711


def test_unchanged_reserves_are_counted_but_still_returned():
    p = pool(xrp=2083513.874373, tok=1610494.215447)
    c = FakeClient({TOK: amm_result()})
    fresh, stats = tp.refresh_reserves_from_node([p], client=c)
    assert stats["unchanged_reserves"] == 1
    assert len(fresh) == 1


# ------------------------------------------------------- failure = exclude

def test_failed_read_excludes_the_pool_rather_than_passing_stale():
    p = pool(xrp=2151573.248033, tok=1563247.063496546)
    c = FakeClient({TOK: RuntimeError("node down")})
    fresh, stats = tp.refresh_reserves_from_node([p], client=c)
    assert fresh == []
    assert stats["failed"] == 1 and stats["refreshed"] == 0


def test_malformed_shapes_are_rejected_not_guessed():
    bad_results = [
        {},                                                  # no amm
        {"amm": {}},                                         # no amounts
        {"amm": {"amount": 123, "amount2": {"value": "1"}}},  # XRP not a str
        {"amm": {"amount": "1000", "amount2": "nope"}},      # IOU not a dict
        {"amm": {"amount": "0", "amount2": {"currency": TOK, "value": "1"}}},
        {"amm": {"amount": "1000", "amount2": {"currency": TOK, "value": "0"}}},
        {"amm": {"amount": "1000", "amount2": {"currency": TOK, "value": "x"}}},
    ]
    for res in bad_results:
        c = FakeClient({TOK: res})
        fresh, stats = tp.refresh_reserves_from_node([pool()], client=c)
        assert fresh == [], res
        assert stats["failed"] == 1, res


def test_response_for_the_wrong_currency_is_rejected():
    """A node answering about a different asset must never be written onto
    this pool."""
    c = FakeClient({TOK: amm_result(cur="AAAA")})
    fresh, stats = tp.refresh_reserves_from_node([pool()], client=c)
    assert fresh == [] and stats["failed"] == 1


def test_one_failure_does_not_sink_the_batch():
    pools = [pool(cur="AAA"), pool(cur="BBB")]
    c = FakeClient({"AAA": RuntimeError("boom"), "BBB": amm_result(cur="BBB")})
    # Multi-pool, so the <=1 req/s pacing would otherwise cost a real second
    # of suite time. Pacing itself is pinned in
    # tests/test_token_prices_refresh_pacing.py.
    fresh, stats = tp.refresh_reserves_from_node(
        pools, client=c, sleep=lambda _s: None)
    assert stats["failed"] == 1 and stats["refreshed"] == 1
    assert len(fresh) == 1


def test_empty_input_makes_no_calls():
    c = FakeClient({})
    fresh, stats = tp.refresh_reserves_from_node([], client=c)
    assert fresh == [] and c.asked == [] and stats["candidates"] == 0
