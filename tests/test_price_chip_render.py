"""The price chip as a VISITOR sees it, rendered through the real templates.

Every other price test checks the decision. These check the page -- because
the #222 work was correct for days while rendering nothing, and a decision
nobody can read is not a feature.

Five states, two routes each, all of which must return 200 with honest copy:

  SERVE       a price, with provenance in the hover
  EMPTY       book_health has no rows at all
  STALE       rows exist but are older than BOOK_MAX_AGE_SECONDS
  DB_ERROR    book_health cannot be read
  PROSE_ROW   a row still carrying the OLD prose reason with a $ in it

The last one is not hypothetical: the three production rows written on
2026-12-01 carry "funded depth $0 within 1% of mid, below $10,000" verbatim,
and they stay that way until the walker next runs from a build containing
reason codes. The page must survive them.

Hermetic: no database, no network, no XRPL.
"""
from __future__ import annotations

import re

import pytest

import app as A
import price_health as PH
import price_oracle as PO

ROUTES = ("/", "/tokens")

SOURCE_LINE = ("derived from the XRP/RLUSD pool on the XRP Ledger, "
               "cross-checked against XRP/USDC")
FAILURE_HEADER = "XRP price unavailable"

# Every source a visitor must be able to find, in any failing state.
ALL_SEVEN = (
    "RLUSD pool", "USDC pool", "GateHub USD pool", "Bitstamp USD pool",
    "USDC order book", "GateHub USD order book", "Bitstamp USD order book",
)


@pytest.fixture
def client():
    return A.app.test_client()


@pytest.fixture(autouse=True)
def _clean_cache():
    """The oracle caches the whole verdict for PRICE_TTL. Without this, the
    first scenario's decision leaks into every later one."""
    PO._cache.clear()
    yield
    PO._cache.clear()


def _healthy_pools(monkeypatch, price=0.9546):
    def fake(name, cur, iss):
        return PH.Verdict(name, "pool",
                          price if "RLUSD" in name else price * 1.0002,
                          True, "", "")
    monkeypatch.setattr(PO, "_pool_verdict", fake)


def _book(book_id, healthy, reason="", mid=0.9546, synthesized=False):
    v = PH.Verdict(book_id, "book", mid if healthy else None, healthy,
                   reason, "")
    v.counts_as_usdc = (book_id == PO.USDC_BOOK_ID)
    if synthesized:
        v.synthesized = True
    return v


def _hovers(html):
    """Every chip tooltip on the page."""
    return re.findall(
        r'class="(?:xrp-chip|mobile-utility-chip)[^"]*"[^>]*?title="([^"]*)"',
        html)


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


# ── SERVE ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", ROUTES)
def test_serve_shows_a_price_and_puts_provenance_in_the_hover(
        route, client, monkeypatch):
    _healthy_pools(monkeypatch)
    monkeypatch.setattr(PO, "_read_book_health",
                        lambda: ([_book(PO.USDC_BOOK_ID, True)], False))

    r = client.get(route)
    assert r.status_code == 200
    body = r.get_data(as_text=True)

    assert "XRP $0.9546" in _text(body)
    assert FAILURE_HEADER not in body
    # Provenance belongs in the hover, not crowding the chip.
    assert any(SOURCE_LINE in h for h in _hovers(body))
    assert SOURCE_LINE not in _text(body).split("XRP $0.9546")[1][:120]


# ── the four fail-closed states ────────────────────────────────────────

def _fail_state(monkeypatch, kind):
    """Put the site into a genuinely fail-closed state of the given kind.

    NOTE, because my first version of this got it wrong: stale or unhealthy
    BOOKS alone do not fail the price closed. That is deliberate -- a stalled
    Lenovo timer degrades the site to pool-only rather than letting a stale
    cross-check vouch for a price it can no longer confirm. With a healthy
    USDC pool the site correctly keeps serving, which is why STALE and
    PROSE_ROW below also need the USDC pool unusable before the failure copy
    is what a visitor actually sees. test_stale_books_alone_still_serve()
    pins that behaviour so nobody "fixes" it later.
    """
    if kind in ("STALE", "PROSE_ROW"):
        def pools(name, cur, iss):
            if name == "RLUSD pool":
                return PH.Verdict(name, "pool", 0.9546, True, "", "")
            return PH.Verdict(name, "pool", None, False,
                              "reserve_below_min,impact_above_max", "")
        monkeypatch.setattr(PO, "_pool_verdict", pools)
    else:
        _healthy_pools(monkeypatch)
    if kind == "EMPTY":
        books = ([_book(b, False, "no_recent_measurement", synthesized=True)
                  for b in PO.EXPECTED_BOOK_IDS], False)
    elif kind == "STALE":
        books = ([_book(b, False, "no_recent_measurement")
                  for b in PO.EXPECTED_BOOK_IDS], False)
    elif kind == "DB_ERROR":
        books = (PO._book_roster(), True)
    elif kind == "PROSE_ROW":
        books = ([
            _book(PO.USDC_BOOK_ID, False,
                  "funded depth $0 within 1% of mid, below $10,000"),
            _book("XRP/USD.gatehub", False, "depth_below_min,spread_above_max"),
            _book("XRP/USD.bitstamp", False,
                  "spread 4.49%, above 1.0%; funded depth $0"),
        ], False)
    else:
        raise AssertionError(kind)
    monkeypatch.setattr(PO, "_read_book_health", lambda: books)


@pytest.mark.parametrize("kind", ["EMPTY", "STALE", "DB_ERROR", "PROSE_ROW"])
@pytest.mark.parametrize("route", ROUTES)
def test_fail_closed_states_render_200_with_the_unavailable_header(
        kind, route, client, monkeypatch):
    _fail_state(monkeypatch, kind)
    r = client.get(route)
    assert r.status_code == 200, f"{kind} {route} returned {r.status_code}"
    body = r.get_data(as_text=True)
    assert FAILURE_HEADER in _text(body)
    assert "XRP $" not in _text(body)


@pytest.mark.parametrize("kind", ["EMPTY", "STALE", "DB_ERROR", "PROSE_ROW"])
def test_every_failing_state_names_all_seven_sources(kind, client, monkeypatch):
    """A visitor counting sources must find all seven, always. A book with no
    row used to vanish, so the page named six and looked arbitrary."""
    _fail_state(monkeypatch, kind)
    hover = " ".join(_hovers(client.get("/").get_data(as_text=True)))
    for name in ALL_SEVEN:
        assert name in hover, f"{kind}: hover never mentions {name}"


@pytest.mark.parametrize("kind", ["EMPTY", "STALE", "DB_ERROR", "PROSE_ROW"])
def test_no_failing_state_ever_shows_a_dollar_figure(kind, client, monkeypatch):
    """THE rule: a page saying it has no trustworthy price must not print
    dollar amounts, least of all ones copied out of a stale database row."""
    _fail_state(monkeypatch, kind)
    for hover in _hovers(client.get("/").get_data(as_text=True)):
        assert "$" not in hover, f"{kind}: dollar figure leaked: {hover!r}"


def test_the_old_price_check_failed_chip_is_gone(client, monkeypatch):
    _fail_state(monkeypatch, "EMPTY")
    for route in ROUTES:
        assert "price check failed" not in client.get(route).get_data(
            as_text=True)


# ── each state explains ITSELF, not just "something went wrong" ────────

def test_empty_table_says_nothing_has_been_recorded(client, monkeypatch):
    _fail_state(monkeypatch, "EMPTY")
    hover = " ".join(_hovers(client.get("/").get_data(as_text=True)))
    assert "no order-book cross-check has been recorded yet" in hover
    assert "no recent measurement" in hover


def test_db_error_says_the_store_could_not_be_read(client, monkeypatch):
    """Distinct from an empty table: one is a fault, the other is a state."""
    _fail_state(monkeypatch, "DB_ERROR")
    hover = " ".join(_hovers(client.get("/").get_data(as_text=True)))
    assert "could not be read" in hover


def test_a_prose_row_degrades_to_reason_unavailable_without_raising(
        client, monkeypatch):
    """The live-row case. The clause is dropped and logged rather than
    rendered or thrown -- a visitor loses one explanation, not the site."""
    _fail_state(monkeypatch, "PROSE_ROW")
    hover = " ".join(_hovers(client.get("/").get_data(as_text=True)))
    assert PH.REASON_FALLBACK in hover
    assert "$" not in hover
    # The coded row in the same batch still reads properly.
    assert "too little depth near the mid price" in hover


def test_healthy_sources_are_not_reported_as_not_compared(client, monkeypatch):
    """"not compared" means a source could not be measured. It must not be
    said about pools that were fetched fine and agree to two decimal places."""
    _fail_state(monkeypatch, "EMPTY")
    hover = " ".join(_hovers(client.get("/").get_data(as_text=True)))
    assert "USDC pool agreed" in hover
    assert "USDC pool not compared" not in hover


@pytest.mark.parametrize("route", ROUTES)
def test_stale_books_alone_still_serve_pool_only(route, client, monkeypatch):
    """DELIBERATE, and easy to mistake for a bug.

    A stalled Lenovo timer must degrade the site to pool-only, not blank the
    price site-wide. Stale books with a healthy USDC pool therefore SERVE.
    I initially wrote the fail-closed tests assuming the opposite and they
    failed against correct code.
    """
    _healthy_pools(monkeypatch)
    monkeypatch.setattr(PO, "_read_book_health", lambda: (
        [_book(b, False, "no_recent_measurement")
         for b in PO.EXPECTED_BOOK_IDS], False))

    r = client.get(route)
    assert r.status_code == 200
    assert "XRP $0.9546" in _text(r.get_data(as_text=True))
