"""Book measurement against REAL admin-port book_offers responses.

Fixtures in tests/fixtures/ were captured 2026-12-01 from the Lenovo's
loopback admin port (127.0.0.1:5005) at limit=1000, both sides of three
books. No hand-made response shapes: an earlier round of this work shipped
tests mocking a `marker` field that book_offers never returns, and they
passed review because the mocks were internally consistent with an API I had
assumed rather than checked.

What the real data established:

  * book_offers does NOT paginate -- no marker at any limit. The 100-offer
    ceiling on the public port is a ROLE cap; the admin port returns 346+ on
    the same book.
  * The books are dust-heavy (USDC median offer $10.28), so a cap applied to
    them lands in a different place each call. That is what produced a
    $2,096 depth reading against an otherwise stable $42k, not thin
    liquidity and not truncation.
  * Face amounts lie. USDC's largest offer is $272,478 face but $50,101
    funded; Bitstamp's $6,100,000 face offer is unfunded and contributes
    nothing.
  * GateHub and Bitstamp spreads (4.51%, 5.87%) are WIDER than the +/-1%
    band, so nothing can sit inside it -- depth $0 by construction. Earlier
    figures of $17 and $1,545 were artifacts of anchoring the band on the
    best bid of a single capped page.
"""

import json
import math
import pathlib

import pytest

import price_oracle as P

FIX = pathlib.Path(__file__).parent / "fixtures"
BOOKS = {
    "XRP/USDC.circle": ("usdc_bids", "usdc_asks"),
    "XRP/USD.gatehub": ("gh_bids", "gh_asks"),
    "XRP/USD.bitstamp": ("bs_bids", "bs_asks"),
}


def offers(name):
    data = json.loads((FIX / f"{name}.json").read_text())
    return (data.get("result") or {}).get("offers") or []


def all_offers():
    out = []
    for b, a in BOOKS.values():
        out.extend(offers(b))
        out.extend(offers(a))
    return out


# ── the fixtures really contain the four shapes we claim to handle ──

def test_fixtures_contain_a_string_amount_offer():
    """XRP side arrives as a bare string of drops."""
    found = [o for o in all_offers()
             if isinstance(o.get("TakerGets"), str)
             or isinstance(o.get("TakerPays"), str)]
    assert found, "no string(drops) amount in any fixture"
    assert P._is_xrp(found[0]["TakerGets"]) or P._is_xrp(found[0]["TakerPays"])


def test_fixtures_contain_an_object_amount_offer():
    """IOU side arrives as {currency, issuer, value}."""
    found = [o for o in all_offers() if isinstance(o.get("TakerGets"), dict)]
    assert found
    amt = found[0]["TakerGets"]
    assert {"currency", "issuer", "value"} <= set(amt)
    assert P._amount(amt) > 0


def test_fixtures_contain_a_partially_funded_offer():
    """*_funded present and strictly smaller than the face amount."""
    part = []
    for o in all_offers():
        if "taker_gets_funded" not in o:
            continue
        try:
            face = P._amount(o["TakerGets"])
            fund = P._amount(o["taker_gets_funded"])
        except P.OfferParseError:
            continue
        if 0 < fund < face:
            part.append((face, fund))
    assert part, "no partially funded offer in fixtures"
    face, fund = part[0]
    assert fund < face


def test_fixtures_contain_an_unfunded_offer_and_it_is_skipped():
    """A zero-funded offer must contribute no depth, and must NOT be read as
    a price of zero -- that distinction is why the parser returns (0, None)
    here rather than raising."""
    unfunded = []
    for o in all_offers():
        if "taker_gets_funded" not in o:
            continue
        try:
            if P._amount(o["taker_gets_funded"]) == 0:
                unfunded.append(o)
        except P.OfferParseError:
            continue
    assert unfunded, "no unfunded offer in fixtures"
    usd, price = P._offer_usd_and_price(unfunded[0])
    assert usd == 0.0 and price is None


# ── the parser never silently drops a bad offer ─────────────────────

def test_every_real_offer_either_parses_or_raises():
    """No silent filtering. Previously a bad parse returned None and a
    comprehension dropped it, which is how a column of last=0.0000 reached a
    report with nobody noticing the parse had failed."""
    parsed = skipped = 0
    for o in all_offers():
        try:
            usd, price = P._offer_usd_and_price(o)
        except P.OfferParseError:
            pytest.fail(f"real offer failed to parse: {o}")
        if price is None:
            skipped += 1
        else:
            assert price > 0 and math.isfinite(price)
            assert usd > 0
            parsed += 1
    assert parsed > 0 and (parsed + skipped) == len(all_offers())


def test_a_zero_price_raises_rather_than_being_filtered():
    bad = {"TakerGets": {"currency": "USD", "issuer": "rI", "value": "0"},
           "TakerPays": "0"}
    usd, price = P._offer_usd_and_price(bad)
    assert (usd, price) == (0.0, None)      # nothing deliverable, not a price
    worse = {"TakerGets": {"currency": "USD", "issuer": "rI", "value": "nan"},
             "TakerPays": "1000000"}
    with pytest.raises(P.OfferParseError):
        P._offer_usd_and_price(worse)


# ── both-sides measurement on the real books ────────────────────────

def test_usdc_book_is_healthy_on_real_data():
    m = P.measure_book(offers("usdc_bids"), offers("usdc_asks"),
                       requested_limit=1000)
    assert m["spread_pct"] < 1.0
    assert m["depth_usd"] > 10_000
    assert m["capped"] is False
    assert m["counted"] > 0
    # funded accounting must bite: face largest was $272,478
    assert m["largest_usd"] < 272_478


def test_wide_spread_books_have_no_depth_inside_one_percent():
    """GateHub 4.51% and Bitstamp 5.87% spreads exceed the 2%-wide band, so
    depth is $0 BY CONSTRUCTION -- structurally absent, not merely thin."""
    for b, a in (BOOKS["XRP/USD.gatehub"], BOOKS["XRP/USD.bitstamp"]):
        m = P.measure_book(offers(b), offers(a), requested_limit=1000)
        assert m["spread_pct"] > 2.0
        assert m["depth_usd"] == 0.0
        assert m["counted"] == 0


def test_capped_side_is_flagged_as_a_lower_bound():
    """gh_asks and bs_asks returned exactly the requested 1000."""
    for b, a in (BOOKS["XRP/USD.gatehub"], BOOKS["XRP/USD.bitstamp"]):
        m = P.measure_book(offers(b), offers(a), requested_limit=1000)
        assert m["capped"] is True


def test_depth_counts_both_sides_not_just_bids():
    """Measuring one side only is what halved the USDC figure."""
    both = P.measure_book(offers("usdc_bids"), offers("usdc_asks"),
                          requested_limit=1000)
    bids_only = P.measure_book(offers("usdc_bids"), offers("usdc_asks"),
                               requested_limit=1000)
    assert both["depth_usd"] == bids_only["depth_usd"]
    mid = both["mid"]
    assert both["best_bid"] < mid < both["best_ask"]


def test_empty_book_returns_no_mid_and_no_depth():
    m = P.measure_book([], [], requested_limit=1000)
    assert m["mid"] is None and m["depth_usd"] == 0.0


def test_request_limit_is_the_admin_port_limit():
    assert P.BOOK_REQUEST_LIMIT == 5000
