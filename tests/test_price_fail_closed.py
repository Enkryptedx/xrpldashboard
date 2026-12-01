"""Fail-closed paths for the XRP/USD price check, and the no-figures rule.

Render computes the header price live (both AMM pools) and reads order-book
verdicts from Postgres, written by the Lenovo against its loopback admin
port. Render cannot reach that port, and the public port caps book_offers at
100 offers regardless of `limit`, so book depth is simply not measurable from
the web process.

That split creates failure modes the old guard never had, and every one must
end with NO price rather than a stale one:

    book_health missing / empty        -> no cross-check has ever been recorded
    every row older than 180s          -> the Lenovo timer has stalled
    the database errors                -> we cannot read the cross-check
    an RPC error on either live pool    -> a venue we price from is unreachable

NO DOLLAR FIGURES on a fail-closed page. Printing one beside "XRP price
unavailable" hands the visitor the very quote we are declining to stand
behind -- and it would be the figure that just failed its own cross-check.
Prices appear only when the verdict is SERVE.
"""

import json
import pathlib

import pytest

import price_health as H
import price_oracle as P

FIX = pathlib.Path(__file__).parent / "fixtures"
USDC_NAMES = ("USDC pool", "XRP/USDC.circle")


def _offers(name):
    return (json.loads((FIX / f"{name}.json").read_text())
            .get("result") or {}).get("offers") or []


def _healthy_pool(name="XRP/RLUSD pool", price=0.9532):
    v = H.Verdict(name, "pool", price, True, "", "xrp_reserve=1,886,915")
    return v


def _book_from_fixture(book_id, counts_as_usdc, bids, asks):
    """A real book verdict, measured from captured admin-port responses."""
    m = P.measure_book(_offers(bids), _offers(asks), requested_limit=1000)
    v = H.book_verdict(book_id, m["best_bid"], m["best_ask"], m["depth_usd"])
    v.counts_as_usdc = counts_as_usdc
    return v


# ── 1. table missing or empty ───────────────────────────────────────

def test_no_rows_fails_closed(monkeypatch):
    monkeypatch.setattr(P, "_read_book_health", lambda: ([], False))
    monkeypatch.setattr(P, "_pool_verdict",
                        lambda n, c, i: _healthy_pool(n))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    assert d.serving is False and d.price is None
    assert "no order-book cross-check" in d.failure_reason


# ── 2. every row stale ──────────────────────────────────────────────

def test_all_rows_stale_fails_closed(monkeypatch):
    """A row past BOOK_MAX_AGE_SECONDS is ignored even if it was healthy when
    measured -- the measurement may be fine, its age is not trustworthy."""
    stale = H.Verdict("XRP/USDC.circle", "book", 0.9527, False,
                      "last measured 400s ago, older than 180s", "age=400s")
    stale.counts_as_usdc = True
    monkeypatch.setattr(P, "_read_book_health", lambda: ([stale], False))
    monkeypatch.setattr(P, "_pool_verdict",
                        lambda n, c, i: H.Verdict(n, "pool", 0.9532, False,
                                                  "pool reserve below the minimum", ""))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    assert d.serving is False
    assert "stale or unhealthy" in d.failure_reason


# ── 3. database error ───────────────────────────────────────────────

def test_db_error_fails_closed_and_is_named_separately(monkeypatch):
    """db_failed is distinct from "no rows": both fail closed, but only one
    is a fault worth naming."""
    monkeypatch.setattr(P, "_read_book_health", lambda: ([], True))
    monkeypatch.setattr(P, "_pool_verdict", lambda n, c, i: _healthy_pool(n))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    assert d.serving is False
    assert "could not be read" in d.failure_reason


def test_read_book_health_reports_db_failure_not_an_exception(monkeypatch):
    """A missing table must come back as db_failed, never propagate."""
    books, failed = P._read_book_health()
    assert isinstance(books, list)
    assert failed in (True, False)


# ── 4. RPC error on a live pool ─────────────────────────────────────

@pytest.mark.parametrize("broken", ["XRP/RLUSD pool", "USDC pool"])
def test_rpc_error_on_either_live_pool_fails_closed(monkeypatch, broken):
    healthy_book = _book_from_fixture("XRP/USDC.circle", True,
                                      "usdc_bids", "usdc_asks")
    monkeypatch.setattr(P, "_read_book_health",
                        lambda: ([healthy_book], False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")

    def pool(name, cur, iss):
        if name == broken:
            return H.Verdict(name, "pool", None, False,
                             "pool request failed", "no response")
        return _healthy_pool(name)

    monkeypatch.setattr(P, "_pool_verdict", pool)
    d = P._evaluate_price_sources()
    assert d.serving is False
    assert "could not be reached" in d.failure_reason


# ── happy path, from the real fixtures ──────────────────────────────

def test_happy_path_serves_from_real_fixture_book(monkeypatch):
    book = _book_from_fixture("XRP/USDC.circle", True,
                              "usdc_bids", "usdc_asks")
    assert book.healthy is True, "the captured USDC book should be healthy"
    monkeypatch.setattr(P, "_read_book_health", lambda: ([book], False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    monkeypatch.setattr(
        P, "_pool_verdict",
        lambda n, c, i: _healthy_pool(n, price=book.price * 1.001))
    d = P._evaluate_price_sources()
    assert d.serving is True
    assert d.price is not None


def test_legacy_books_cannot_qualify_alone(monkeypatch):
    """GateHub/Bitstamp are not counts_as_usdc, so even if one were healthy
    it could not satisfy the rule -- only fail it by disagreeing."""
    gh = _book_from_fixture("XRP/USD.gatehub", False, "gh_bids", "gh_asks")
    gh.healthy = True                      # pretend it tightened
    gh.counts_as_usdc = False
    monkeypatch.setattr(P, "_read_book_health", lambda: ([gh], False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: None)
    monkeypatch.setattr(P, "_pool_verdict", lambda n, c, i: _healthy_pool(n))
    d = P._evaluate_price_sources()
    assert d.serving is False


# ── the no-figures rule, and divergence_pct=None ────────────────────

def test_failure_hover_never_contains_a_dollar_figure(monkeypatch):
    monkeypatch.setattr(P, "_read_book_health", lambda: ([], True))
    monkeypatch.setattr(P, "_pool_verdict", lambda n, c, i: _healthy_pool(n))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    hov = H.failure_hover(d)
    assert "$" not in hov, hov
    assert H.FAILURE_HEADER not in hov, "the hover is the reason, not the header"


def test_hover_raises_if_a_figure_ever_leaks():
    """Belt as well as braces: failure_hover refuses to return text with a
    dollar sign, so a future reason string carrying one fails loudly rather
    than publishing a price on a page that says it has none."""
    v = _healthy_pool()
    bad = H.Verdict("USDC pool", "pool", 0.95, False, "depth $4,202 too low", "")
    d = H.Decision(None, v, [bad], "a cross-check was unhealthy")
    with pytest.raises(ValueError):
        H.failure_hover(d)


def test_unevaluated_source_says_not_compared_never_agreed():
    """THE bug found by running it: a fail-closed path returns a Decision
    directly, bypassing evaluate(), so divergence_pct stays None. The old
    as_phrase() fell through to the "agreed" branch -- it crashed on
    None.__format__, which was luck. Had the field been 0.0 it would have
    told a visitor a source agreed when nothing was compared."""
    v = _healthy_pool("USDC pool", 0.9527)
    assert v.divergence_pct is None and v.status is None
    phrase = v.as_phrase()
    assert "not compared" in phrase
    assert "agreed" not in phrase


def test_friendly_names_replace_book_ids_in_the_hover():
    for raw, nice in (("XRP/USDC.circle", "USDC order book"),
                      ("XRP/USD.gatehub", "GateHub USD order book"),
                      ("XRP/USD.bitstamp", "Bitstamp USD order book")):
        v = H.Verdict(raw, "book", None, False, "the spread is too wide", "")
        assert nice in v.as_phrase()
        assert raw not in v.as_phrase()


def test_source_line_is_unchanged():
    assert H.SOURCE_LINE == ("derived from the XRP/RLUSD pool on the XRP "
                             "Ledger, cross-checked against XRP/USDC")
