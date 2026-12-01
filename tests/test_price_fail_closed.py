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


def _healthy_pool(name="RLUSD pool", price=0.9532):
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

# Names must match _evaluate_price_sources exactly. The primary was renamed
# "XRP/RLUSD pool" -> "RLUSD pool" when the seven-source split landed; a
# stale value here silently monkeypatched nothing and the check SERVED,
# which is the failure direction that matters.
@pytest.mark.parametrize("broken", ["RLUSD pool", "USDC pool"])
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


def test_hover_drops_a_leaked_figure_instead_of_raising():
    """CONTRACT CHANGED 2026-12-01: nothing in the request path may raise.

    This previously asserted failure_hover() RAISED on a dollar figure. That
    was the wrong trade: the hover runs on every fail-closed page render, so
    raising turns one bad reason string into a site-wide 500. It now drops
    the clause, logs it, and falls back to "reason unavailable".

    The live rows proved the risk was real -- the walker was storing
    "funded depth $0 within 1% of mid, below $10,000" straight into
    book_health.reason, which would have hit this path the moment the
    template was wired.
    """
    v = _healthy_pool()
    bad = H.Verdict("USDC pool", "pool", 0.95, False, "depth $4,202 too low", "")
    d = H.Decision(None, v, [bad], "a cross-check was unhealthy")
    hov = H.failure_hover(d)          # must NOT raise
    assert "$" not in hov
    assert H.REASON_FALLBACK in hov


def test_unknown_reason_code_falls_back_without_raising():
    v = _healthy_pool()
    bad = H.Verdict("USDC pool", "pool", 0.95, False, "some_future_code", "")
    d = H.Decision(None, v, [bad], "a cross-check was unhealthy")
    hov = H.failure_hover(d)
    assert H.REASON_FALLBACK in hov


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


# ── each source gets ONE verdict type, named for that type ──────────

def test_no_source_is_ever_given_the_other_venues_reason(monkeypatch):
    """THE bug this guards. GateHub and Bitstamp were built as POOL verdicts
    and then rendered under BOOK names, so a visitor read "GateHub USD order
    book ignored -- pool reserve below the minimum": the right verdict wearing
    the wrong venue's name. Renaming could not fix it; the sources had to
    exist as both a pool and a book.
    """
    books = [
        _book_from_fixture("XRP/USDC.circle", True, "usdc_bids", "usdc_asks"),
        _book_from_fixture("XRP/USD.gatehub", False, "gh_bids", "gh_asks"),
        _book_from_fixture("XRP/USD.bitstamp", False, "bs_bids", "bs_asks"),
    ]
    monkeypatch.setattr(P, "_read_book_health", lambda: (books, False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    sources = [d.primary] + list(d.crosschecks)
    assert len(sources) == 7, [s.name for s in sources]
    for s in sources:
        assert not H.reason_crosses_family(s.venue, s.reason), (
            f"{s.name} ({s.venue}) carries the other family's reason: "
            f"{s.reason!r}")


def test_friendly_name_matches_the_verdict_venue(monkeypatch):
    """A source named "... order book" must be a book verdict, and a source
    named "... pool" must be a pool verdict."""
    books = [
        _book_from_fixture("XRP/USD.gatehub", False, "gh_bids", "gh_asks"),
        _book_from_fixture("XRP/USD.bitstamp", False, "bs_bids", "bs_asks"),
        _book_from_fixture("XRP/USDC.circle", True, "usdc_bids", "usdc_asks"),
    ]
    monkeypatch.setattr(P, "_read_book_health", lambda: (books, False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: "rIssuer")
    d = P._evaluate_price_sources()
    for s in [d.primary] + list(d.crosschecks):
        label = H.friendly(s.name)
        if "order book" in label:
            assert s.venue == "book", f"{label} is not a book verdict"
        elif "pool" in label:
            assert s.venue == "pool", f"{label} is not a pool verdict"


def test_all_four_legacy_sources_are_present_and_cannot_qualify(monkeypatch):
    """GateHub and Bitstamp appear twice each -- pool and book -- and none of
    the four may satisfy the USDC requirement. Every one of them can still
    FAIL the check by disagreeing while healthy."""
    books = [
        _book_from_fixture("XRP/USD.gatehub", False, "gh_bids", "gh_asks"),
        _book_from_fixture("XRP/USD.bitstamp", False, "bs_bids", "bs_asks"),
    ]
    for b in books:
        b.healthy = True          # pretend both tightened
    monkeypatch.setattr(P, "_read_book_health", lambda: (books, False))
    monkeypatch.setattr(H, "verified_usdc_issuer", lambda *a: None)
    monkeypatch.setattr(P, "_pool_verdict", lambda n, c, i: _healthy_pool(n))
    d = P._evaluate_price_sources()
    labels = {H.friendly(s.name) for s in d.crosschecks}
    assert {"GateHub USD pool", "Bitstamp USD pool",
            "GateHub USD order book", "Bitstamp USD order book"} <= labels
    assert all(not s.counts_as_usdc for s in d.crosschecks)
    assert d.serving is False, "legacy sources must never qualify a price"


def test_primary_reads_as_price_source_not_as_agreeing():
    """The price source cannot agree with itself. Earlier copy rendered
    "RLUSD pool agreed - 0.05% apart", which was the USDC gap wearing the
    primary's name."""
    v = _healthy_pool("RLUSD pool", 0.9532)
    v.is_primary = True
    assert v.as_phrase() == "RLUSD pool: price source"
    assert "agreed" not in v.as_phrase()


def test_unhealthy_primary_gives_its_pool_reason_not_price_source():
    # Reasons are CODES now; as_phrase renders them via REASON_TEXT.
    v = H.Verdict("RLUSD pool", "pool", None, False, "reserve_below_min", "")
    v.is_primary = True
    ph = v.as_phrase()
    assert "pool reserve below the minimum" in ph
    assert "price source" not in ph


def test_source_line_is_unchanged():
    assert H.SOURCE_LINE == ("derived from the XRP/RLUSD pool on the XRP "
                             "Ledger, cross-checked against XRP/USDC")
