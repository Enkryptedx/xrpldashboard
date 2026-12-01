"""Self-sourced USD price oracle for XRPL tokens.

Goal: the dashboard owns its pricing layer end-to-end. Every USD figure on
every page is derived from data that lives on the XRP Ledger itself — no
borrowed third-party APIs.

Architecture (test scope):
  XRP/USD anchor   ← median of 2+ XRP/stablecoin AMMs (Ripple RLUSD,
                     GateHub USD, etc.) live-queried via amm_info
  Token/USD        ← (token/XRP from the token's XRP-paired AMM) × XRP/USD
  Cache            ← in-memory, ~60s TTL per key

Surfaces:
  price_oracle.xrp_usd()                 → float USD per 1 XRP
  price_oracle.token_usd(cur, issuer)    → float USD per 1 unit of token
  price_oracle.value_amount_usd(amount)  → USD value of an XRPL Amount
                                           (handles both drops-string and
                                           token-dict forms)

Production path (out of scope for this test): a Mac worker runs the same
queries every N ledgers and writes snapshots to Neon Postgres; Flask reads
from the snapshot table. The interface stays the same.
"""

from __future__ import annotations

import logging
import os
import time
import statistics

import price_health
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from typing import Optional, Tuple

from xrpl.clients import JsonRpcClient
from xrpl.models.requests import AMMInfo, BookOffers

# Reuse the same node config as the rest of the app.
XRPL_NODE = os.environ.get("XRPL_NODE", "https://s1.ripple.com:51234")
PRICE_TTL = int(os.environ.get("PRICE_TTL_SECONDS", "60"))
# Hard cap per AMM request so a slow XRPL node can't stall a Flask request.
# JsonRpcClient has no timeout knob, so we run the call in a worker thread.
AMM_REQUEST_TIMEOUT = float(os.environ.get("PRICE_AMM_TIMEOUT_SECONDS", "4"))
# When all anchors fail (or any per-token AMM fetch fails), cache the None
# briefly so the next request doesn't re-spam XRPL — keeps the page snappy
# during a network blip and gives the bad cache time to recover.
NEGATIVE_TTL = int(os.environ.get("PRICE_NEGATIVE_TTL_SECONDS", "30"))

# Background pool used solely to enforce per-request timeouts on AMM fetches.
# Single worker is enough — we serialize fetches inside _xrp_per_unit_via_amm
# anyway, and we never want this to compete with Flask request workers.
_AMM_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="oracle-amm")

# ---------------------------------------------------------------------------
# Anchors: XRP/USD reference pools.
# Each entry is a stablecoin we trust to be ~$1, paired with XRP via an AMM.
# We query each AMM's reserves, derive XRP-per-stablecoin, take the median.
# ---------------------------------------------------------------------------
# RLUSD: Ripple's USD stablecoin (40-char hex form on-chain).
RLUSD_HEX = "524C555344000000000000000000000000000000"
RLUSD_ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
# GateHub USD trustline.
USD_GH_ISSUER = "rhub8VRN55s94qWKDv6jmDy1pUykJzF3wq"
# Bitstamp USD trustline.
USD_BITSTAMP_ISSUER = "rvYAfWj5gh67oV6fW32ZzP3Aw4Eubs59B"

# Stable anchors used to derive XRP/USD. Format: (currency, issuer, label).
# Each must be paired against XRP via an AMM the ledger knows about.
_USD_ANCHORS = [
    (RLUSD_HEX, RLUSD_ISSUER, "RLUSD"),
    ("USD", USD_GH_ISSUER, "USD.GH"),
    ("USD", USD_BITSTAMP_ISSUER, "USD.Bitstamp"),
]

# Stablecoins to short-circuit (treated as $1 directly without re-deriving
# through the XRP/USD anchor — the anchor already trusts them, so cycling
# through it would be circular).
_STABLE_KEYS = {(c, i) for (c, i, _) in _USD_ANCHORS}

# USDC, READ from our verified records -- never hand-typed.
#
# This line previously read:
#     _STABLE_KEYS.add(("USDC", "rcEGREd8NmkKRE8GE424sksyt1tJVFZwu"))  # placeholder
# which was wrong twice over: the address was a placeholder, and the currency
# was the bare string "USDC" rather than the 40-char hex the ledger actually
# uses. The ONE consumer of this set is the short-circuit at
# _usd_per_token() -- `if (currency, issuer) in _STABLE_KEYS` -- so the tuple
# could never match a real USDC trustline. Consequence: every USDC balance
# was re-derived through the XRP/USD anchor instead of being taken as $1,
# which is both slower and circular in exactly the way the short-circuit
# exists to avoid.
#
# price_health.verified_usdc_issuer() reads the token_names.json entry (tier
# `toml`, verified_via circle.com) and RAISES if it is not toml-verified, so
# a guess can never silently take its place.
try:
    _STABLE_KEYS.add((price_health.USDC_HEX,
                      price_health.verified_usdc_issuer()))
except Exception as _usdc_err:  # pragma: no cover - fail visibly, not silently
    logging.getLogger(__name__).error(
        "USDC stable key unavailable (%s); USDC will be re-derived through "
        "the XRP/USD anchor rather than short-circuited to $1", _usdc_err)
# (Add more stables here as we verify them -- always READ, never typed.)

# ---------------------------------------------------------------------------
# In-memory cache. Test scope only — production reads from a snapshot table.
# ---------------------------------------------------------------------------
_cache: dict = {}  # key -> (fetched_at_unix, value)


def _cache_get(key):
    """Return cached value or None when missing/expired. None values use a
    shorter TTL (NEGATIVE_TTL) so the cache learns quickly when the oracle
    recovers from an outage; positive values use PRICE_TTL."""
    rec = _cache.get(key)
    if rec is None:
        return None
    fetched_at, value = rec
    ttl = NEGATIVE_TTL if value is None else PRICE_TTL
    if time.time() - fetched_at > ttl:
        return None
    return value


def _cache_put(key, value):
    _cache[key] = (time.time(), value)


def _cache_has_fresh(key):
    """True iff `key` has a fresh entry (positive OR negative). Lets callers
    distinguish 'cached miss' from 'never tried' so we don't double-fetch."""
    rec = _cache.get(key)
    if rec is None:
        return False
    fetched_at, value = rec
    ttl = NEGATIVE_TTL if value is None else PRICE_TTL
    return (time.time() - fetched_at) <= ttl


def _client():
    return JsonRpcClient(XRPL_NODE)


def _amount_xrp(amount):
    """Return XRP amount (whole XRP, not drops) if the amount field is a
    drops-string; else None. Mirrors wallet_data._amount_xrp but kept local
    to avoid a circular import."""
    if isinstance(amount, str) and amount.isdigit():
        return int(amount) / 1_000_000.0
    return None


def _amount_token(amount):
    """Return (currency, issuer, value_float) for a token-dict amount, else
    None."""
    if not isinstance(amount, dict):
        return None
    try:
        v = float(amount.get("value") or 0)
    except (TypeError, ValueError):
        return None
    return (amount.get("currency"), amount.get("issuer"), v)


def _amm_fetch_blocking(currency: str, issuer: str):
    """Synchronous AMM fetch. Returned dict is `result` from rippled, or None
    on any error. Runs inside the ThreadPoolExecutor so the caller can apply
    a wall-clock timeout (JsonRpcClient has no native timeout)."""
    try:
        req = AMMInfo(
            asset={"currency": "XRP"},
            asset2={"currency": currency, "issuer": issuer},
        )
        client = _client()
        resp = client.request(req)
        return resp.result
    except Exception:
        return None


# The node caps a book_offers page at 100 offers no matter what `limit` asks
# for. Measured 2026-11-30: ten consecutive fetches of the XRP/USDC book all
# returned EXACTLY 100 bids with limit=200 and no marker. A single page is
# therefore a PARTIAL view, and depth summed from it is wrong whenever the
# orders inside the 1% band run past the cap -- which is what produced a
# one-off $2,096 reading against a stable $41-42k. My first hypothesis was
# marker truncation; there were no markers, and the cap was the real cause.
# book_offers does NOT paginate. xrpl-py's BookOffers has no `marker` field,
# and the node returns none at any limit (verified 2026-12-01 at limit
# 100/200/400/1000: always 100 offers, never a marker, through the public
# port). The 100-offer ceiling is a ROLE cap, not a page boundary -- an
# admin-role loopback connection returns 346 on the same book. Marker-
# following code was removed rather than kept as dead weight.
BOOK_REQUEST_LIMIT = 5000


class OfferParseError(ValueError):
    """An offer whose price cannot be trusted.

    Raised rather than returned-as-None on purpose. The previous parser
    swallowed bad offers by returning None and letting a comprehension drop
    them, which is how a whole column of `last=0.0000` reached a report
    without anybody noticing the parse had failed. A silent filter turns a
    parsing bug into a quiet undercount.
    """


def _amount(raw) -> float:
    """One XRPL amount as a float. XRP arrives as a STRING OF DROPS, an IOU as
    an object carrying currency/issuer/value. Both shapes appear on both
    sides of a book, so neither can be assumed."""
    if isinstance(raw, dict):
        v = float(raw.get("value"))
    else:
        v = float(raw) / 1e6
    if v != v or v in (float("inf"), float("-inf")):
        raise OfferParseError(f"non-finite amount: {raw!r}")
    return v


def _is_xrp(raw) -> bool:
    return not isinstance(raw, dict)


def _offer_funded(offer: dict):
    """(gets, pays) as FUNDED amounts, preferring *_funded when present.

    An offer's face amount is what the owner asked for; the funded amount is
    what they can actually deliver. Bitstamp's book carried a $6,100,000 face
    offer, and counting face value inflates depth by orders of magnitude.
    """
    gets = offer.get("taker_gets_funded", offer.get("TakerGets"))
    pays = offer.get("taker_pays_funded", offer.get("TakerPays"))
    return _amount(gets), _amount(pays), offer.get("TakerGets"), offer.get("TakerPays")


def _offer_usd_and_price(offer: dict):
    """(funded_usd, usd_per_xrp) for one offer, whichever side XRP is on.

    Raises OfferParseError on a zero or non-finite price -- never filtered
    away silently.
    """
    g_amt, p_amt, g_raw, p_raw = _offer_funded(offer)
    if _is_xrp(g_raw) and not _is_xrp(p_raw):
        xrp, usd = g_amt, p_amt            # owner delivers XRP, wants IOU
    elif _is_xrp(p_raw) and not _is_xrp(g_raw):
        usd, xrp = g_amt, p_amt            # owner delivers IOU, wants XRP
    else:
        raise OfferParseError("offer is not an XRP/IOU pair")
    if xrp <= 0 or usd <= 0:
        # Fully unfunded: the owner can deliver nothing. Skipped by the
        # caller, not treated as a price of zero.
        return 0.0, None
    price = usd / xrp
    if price <= 0 or price != price:
        raise OfferParseError(f"bad price from {g_raw!r}/{p_raw!r}")
    return usd, price


def _book_fetch_blocking(taker_gets: dict, taker_pays: dict):
    """Single book_offers request. Returns (offers, errored)."""
    try:
        result = _client().request(BookOffers(
            taker_gets=taker_gets, taker_pays=taker_pays,
            limit=BOOK_REQUEST_LIMIT, ledger_index="validated",
        )).result or {}
        return (result.get("offers") or []), False
    except Exception:
        return [], True


def measure_book(bid_offers: list, ask_offers: list,
                 requested_limit: int = BOOK_REQUEST_LIMIT):
    """Both sides of one book, funded only.

    mid    = (best bid + best ask) / 2
    spread = (ask - bid) / mid
    depth  = funded USD within 1% of the MID, both sides added together

    Measuring one side only, and anchoring the band on the best bid rather
    than the mid, is what produced the GateHub/Bitstamp depth figures that
    turned out to be artifacts.
    """
    def _side(offers):
        out = []
        for o in offers:
            usd, price = _offer_usd_and_price(o)
            if price is None or usd <= 0:
                continue                  # unfunded: nothing deliverable
            out.append((price, usd))
        return out

    bids, asks = _side(bid_offers), _side(ask_offers)
    best_bid = max((p for p, _ in bids), default=None)
    best_ask = min((p for p, _ in asks), default=None)
    # A side that returned exactly as many offers as we asked for was CAPPED
    # by the server, so its depth is a lower bound, not a measurement. The
    # public port caps at 100 regardless of limit; the admin port honours it,
    # so hitting the limit there means the book really is deeper than we saw.
    capped = (len(bid_offers) >= requested_limit
              or len(ask_offers) >= requested_limit)
    if not best_bid or not best_ask:
        return dict(mid=None, best_bid=best_bid, best_ask=best_ask,
                    spread_pct=None, depth_usd=0.0, largest_usd=0.0,
                    counted=0, offers=len(bid_offers) + len(ask_offers),
                    capped=capped)
    mid = (best_bid + best_ask) / 2.0
    lo, hi = mid * 0.99, mid * 1.01
    inside = [(p, u) for p, u in bids + asks if lo <= p <= hi]
    return dict(
        mid=mid, best_bid=best_bid, best_ask=best_ask,
        spread_pct=(best_ask - best_bid) / mid * 100.0,
        depth_usd=sum(u for _, u in inside),
        largest_usd=max((u for _, u in inside), default=0.0),
        counted=len(inside), offers=len(bid_offers) + len(ask_offers),
        capped=capped,
    )


def _xrp_per_unit_via_amm(currency: str, issuer: str) -> Optional[float]:
    """Query the XRP/<token> AMM and return how many XRP equal 1 unit of the
    token. Returns None if no XRP-paired AMM exists, the request fails, or
    the request exceeds AMM_REQUEST_TIMEOUT (so a slow XRPL node never stalls
    a Flask request).

    We send amm_info with the asset pair rather than an account, so we don't
    need to know the AMM account ahead of time — the ledger resolves it.
    """
    try:
        future = _AMM_EXECUTOR.submit(_amm_fetch_blocking, currency, issuer)
        result = future.result(timeout=AMM_REQUEST_TIMEOUT)
    except FuturesTimeout:
        return None
    except Exception:
        return None
    if not result or "error" in result:
        return None

    amm = result.get("amm") or {}
    a1, a2 = amm.get("amount"), amm.get("amount2")
    # One side is XRP (drops-string), the other is the token (dict).
    xrp_side = _amount_xrp(a1) if _amount_xrp(a1) is not None else _amount_xrp(a2)
    tok_side = _amount_token(a2) if _amount_token(a2) is not None else _amount_token(a1)
    if xrp_side is None or tok_side is None:
        return None
    _, _, tok_amount = tok_side
    if tok_amount <= 0:
        return None
    # XRP per 1 token = XRP_reserve / token_reserve  (constant-product midpoint)
    return xrp_side / tok_amount


# Charlie ruling 2026-09-21 (Mon afternoon): RLUSD is the PRIMARY XRP/USD
# anchor. USD.GH and USD.Bitstamp are sanity checks — RLUSD is Ripple's
# own regulated stablecoin, so it's the single trusted source. If
# RLUSD diverges from BOTH sanity checks by more than PRICE_CHECK_MAX_ABS_PCT,
# the oracle refuses to serve a number and the chip renders "price
# check failed" with the three values in the tooltip. Divergence from
# ONE sanity check is fine (one anchor is thin, or is depegging alone);
# divergence from BOTH suggests RLUSD itself has drifted, which we
# won't paper over with a median.
PRICE_CHECK_MAX_ABS_PCT = float(os.environ.get("PRICE_CHECK_MAX_ABS_PCT", "3.0"))


def _rlusd_diverges_from_both(rlusd: float, sanity: list[tuple[str, float]]) -> bool:
    """True if RLUSD diverges by >PRICE_CHECK_MAX_ABS_PCT from EVERY sanity
    check anchor. Empty sanity list = no divergence detectable (only
    RLUSD resolved) → False."""
    if rlusd <= 0 or not sanity:
        return False
    threshold = PRICE_CHECK_MAX_ABS_PCT / 100.0
    for _label, value in sanity:
        if value <= 0:
            return False  # can't compare; be permissive
        pct = abs(rlusd - value) / rlusd
        if pct <= threshold:
            return False  # this sanity check agrees; RLUSD passes
    return True  # every sanity check disagreed


def _pool_verdict(name: str, currency: str, issuer: str):
    """AMM pool health: reserve size and $1,000 price impact.

    Reuses _amm_fetch_blocking so this adds no new transport, but reads the
    RESERVES and fee rather than only the ratio -- _xrp_per_unit_via_amm
    returns a midpoint, which cannot tell a $1.9M pool from a $4k one.
    """
    try:
        result = _AMM_EXECUTOR.submit(
            _amm_fetch_blocking, currency, issuer).result(
                timeout=AMM_REQUEST_TIMEOUT)
    except Exception:
        return price_health.Verdict(name, "pool", None, False,
                                    "pool request failed", "no response")
    amm = (result or {}).get("amm") or {}
    a1, a2 = amm.get("amount"), amm.get("amount2")
    xrp_side = _amount_xrp(a1) if _amount_xrp(a1) is not None else _amount_xrp(a2)
    tok = _amount_token(a2) if _amount_token(a2) is not None else _amount_token(a1)
    if xrp_side is None or tok is None:
        return price_health.Verdict(name, "pool", None, False,
                                    "pool not found", "no reserves")
    fee_pct = float(amm.get("trading_fee") or 0) / 1000.0
    return price_health.amm_verdict(name, xrp_side, tok[2], fee_pct)


def _book_verdict(name: str, currency: str, issuer: str):
    """Order-book health from BOTH sides, funded amounts only.

    Depth is funded USD within 1% of the MID, bids and asks added together.
    Anchoring the band on the best bid of a single capped page is what
    produced the GateHub/Bitstamp figures that turned out to be artifacts.

    An errored fetch makes the verdict IGNORED -- never scored on whatever
    partial data came back, because a thin book is a fact about the market
    and a failed fetch is not.
    """
    xrp = {"currency": "XRP"}
    tok = {"currency": currency, "issuer": issuer}
    try:
        bids, bid_err = _AMM_EXECUTOR.submit(
            _book_fetch_blocking, tok, xrp).result(timeout=AMM_REQUEST_TIMEOUT)
        asks, ask_err = _AMM_EXECUTOR.submit(
            _book_fetch_blocking, xrp, tok).result(timeout=AMM_REQUEST_TIMEOUT)
    except Exception:
        return price_health.Verdict(name, "book", None, False,
                                    "book request failed", "no response")
    if bid_err or ask_err:
        return price_health.Verdict(name, "book", None, False,
                                    "book request failed",
                                    "fetch_error partial_data_discarded")
    try:
        m = measure_book(bids, asks)
    except OfferParseError as err:
        return price_health.Verdict(name, "book", None, False,
                                    f"unparseable offer: {err}",
                                    "parse_error")
    v = price_health.book_verdict(name, m["best_bid"], m["best_ask"],
                                  m["depth_usd"])
    v.numbers += (f" offers={m['offers']} counted={m['counted']}"
                  f" largest_funded=${m['largest_usd']:,.0f}"
                  + (" depth_is_lower_bound" if m.get("capped") else ""))
    return v


# A book_health row older than this is IGNORED. Three ticks of grace at the
# Lenovo's 60s cadence, so one missed tick is invisible to visitors but a
# stalled timer degrades the site to pool-only rather than letting a stale
# cross-check vouch for a price it can no longer confirm.
BOOK_MAX_AGE_SECONDS = 180

# The books the walker is expected to measure, in the order a visitor reads
# them in the hover. Only Circle's USDC book may ever qualify a price.
USDC_BOOK_ID = "XRP/USDC.circle"
EXPECTED_BOOK_IDS = (USDC_BOOK_ID, "XRP/USD.gatehub", "XRP/USD.bitstamp")


def _book_roster():
    """A placeholder verdict for every expected book.

    MARKED synthesised: a roster entry explains a book to a reader, it is
    never evidence that the book was measured. The fail-closed guard in
    _evaluate_price_sources() counts real rows only.
    """
    out = []
    for book_id in EXPECTED_BOOK_IDS:
        v = price_health.Verdict(
            book_id, "book", None, False, "no_recent_measurement", "")
        v.counts_as_usdc = (book_id == USDC_BOOK_ID)
        v.synthesized = True
        out.append(v)
    return out


def _read_book_health():
    """Book verdicts from Postgres, written by the Lenovo.

    Returns (verdicts, db_failed). db_failed is kept SEPARATE from "no rows":
    an empty table and an unreachable database both fail closed, but only one
    of them is a fault worth naming in the hover.

    Every failure path here must fail CLOSED. A missing table, an empty
    table, rows older than BOOK_MAX_AGE_SECONDS, or a database error all end
    with no qualifying USDC book -- never with a cached price standing in.
    """
    try:
        import db
        with db.pg_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT book_id, counts_as_usdc, healthy, capped, mid,
                              best_bid, best_ask, spread_pct, depth_usd,
                              reason,
                              EXTRACT(EPOCH FROM (NOW() - measured_at))
                         FROM book_health""")
                rows = cur.fetchall()
    except Exception as err:  # noqa: BLE001  missing table included
        logging.getLogger(__name__).warning(
            "book_health unavailable (%s); failing closed", type(err).__name__)
        # Still hand back the ROSTER. A database error is the one case where a
        # reader most needs the full picture, and returning [] here dropped
        # three of the seven sources out of the hover entirely -- the page
        # named four sources and silently forgot the rest. db_failed=True
        # still fails the price closed; this only governs what is EXPLAINED.
        return _book_roster(), True

    out = []
    for (book_id, is_usdc, healthy, capped, mid, bid, ask,
         spread, depth, reason, age) in rows:
        age = float(age or 0)
        v = price_health.Verdict(
            book_id, "book", float(mid) if mid is not None else None,
            bool(healthy) and age <= BOOK_MAX_AGE_SECONDS,
            "", "")
        v.counts_as_usdc = bool(is_usdc)
        if age > BOOK_MAX_AGE_SECONDS:
            # Stale beats unhealthy as the reason: the measurement may have
            # been fine, we just cannot trust its age.
            #
            # CODE, not prose. This used to build
            #   f"last measured {age:.0f}s ago, older than {MAX}s"
            # which puts a FIGURE into a visitor-facing hover on a page whose
            # whole point is that it has no trustworthy number to show.
            v.reason = "no_recent_measurement"
        elif not healthy:
            v.reason = reason or "book_unhealthy"
        v.numbers = (
            f"mid={mid} bid={bid} ask={ask} "
            f"spread={float(spread):.2f}%" if spread is not None else ""
        ) + (f" depth=${float(depth):,.0f}" if depth is not None else "") + (
            f" age={age:.0f}s" + (" depth_is_lower_bound" if capped else ""))
        out.append(v)

    # EVERY book is a named source, ALWAYS (Charlie, 2026-12-01). A book with
    # no row at all -- empty table, a book the walker has never reached, a
    # book_id dropped from a future walk -- previously just VANISHED from the
    # hover. A visitor counting sources then saw five or six and could not
    # tell whether the missing one was healthy, broken, or forgotten. Absence
    # is a state worth naming, and it reads the same as a stale row.
    seen = {v.name for v in out}
    out.extend(v for v in _book_roster() if v.name not in seen)

    # Stable order regardless of how Postgres returned the rows, so the hover
    # reads identically on every request.
    order = {b: i for i, b in enumerate(EXPECTED_BOOK_IDS)}
    out.sort(key=lambda v: order.get(v.name, len(order)))
    return out, False


def _evaluate_price_sources():
    """Build the six sources and apply the rule. One call per venue, all
    behind the PRICE_TTL cache in xrp_usd(), so a page request never pays
    for more than one refresh per 60s."""
    usdc_issuer = None
    try:
        usdc_issuer = price_health.verified_usdc_issuer()
    except Exception as err:
        logging.getLogger(__name__).error("USDC cross-check unavailable: %s", err)

    # SEVEN SOURCES, each judged in ITS OWN terms (Charlie, 2026-12-01).
    #
    # GateHub and Bitstamp appear TWICE each: once as a live AMM pool judged
    # on reserve size and price impact, once as an order book read from
    # book_health and judged on depth, spread and measurement age. An earlier
    # version built them as pools and then rendered them under book names, so
    # a visitor read "GateHub USD order book ignored -- pool reserve below the
    # minimum" -- the right verdict wearing the wrong venue's name. Renaming
    # could not fix that; the source had to exist as both.
    #
    # LIVE on this Render request: all four pools. amm_info returns reserves
    # directly, so pool health needs no order book and works from a public
    # node.
    primary = _pool_verdict("RLUSD pool", RLUSD_HEX, RLUSD_ISSUER)
    primary.is_primary = True

    crosschecks = []
    usdc_pool = None
    if usdc_issuer:
        usdc_pool = _pool_verdict("USDC pool", price_health.USDC_HEX,
                                  usdc_issuer)
        usdc_pool.counts_as_usdc = True
        crosschecks.append(usdc_pool)
    crosschecks.append(_pool_verdict("GateHub USD pool", "USD",
                                     USD_GH_ISSUER))
    crosschecks.append(_pool_verdict("Bitstamp USD pool", "USD",
                                     USD_BITSTAMP_ISSUER))

    # FROM POSTGRES: book verdicts measured on the Lenovo against the
    # loopback admin port. Render cannot reach that port, and the public
    # port's 100-offer cap makes book depth unmeasurable here.
    books, db_failed = _read_book_health()
    crosschecks.extend(books)

    # Only the Circle USDC sources can SATISFY the rule. The four legacy
    # sources can FAIL it by disagreeing while healthy, but none may
    # green-light a price on its own.
    usdc_names = tuple(
        ([usdc_pool.name] if usdc_pool else [])
        + [b.name for b in books if getattr(b, "counts_as_usdc", False)])

    # ANNOTATE BEFORE ANY EARLY RETURN. Every fail-closed path below returns
    # a Decision WITHOUT calling price_health.evaluate(), so without this the
    # cross-checks keep divergence_pct=None and the hover tells a visitor
    # "USDC pool not compared - the check stopped before reaching it" about a
    # source that was fetched perfectly well and sits 0.02% from the primary.
    # The check had not stopped; nobody had asked the question.
    #
    # The hover is the only place a reader can see WHY a price was withheld.
    # Reporting four of seven sources as never looked at, when they were,
    # describes the system as broken rather than cautious.
    price_health.annotate(primary, crosschecks)

    # EXPLICIT FAIL-CLOSED CONDITIONS, each named so the hover can say which
    # one fired. None of these may fall back to a cached price: xrp_usd()
    # caches the whole verdict, so a failure caches None.
    if db_failed:
        return price_health.Decision(
            None, primary, crosschecks,
            "the order-book cross-check store could not be read")
    # REAL ROWS ONLY. This read `if not books:` until the roster was added,
    # and the roster broke it: _read_book_health() now always returns three
    # verdicts, so `books` is never empty and this guard became unreachable.
    #
    # With an empty book_health table and healthy pools, the site therefore
    # SERVED a price -- the exact failure the order-book cross-check exists
    # to prevent, reintroduced by a change meant only to improve the hover.
    # Caught by evaluating the empty-table case directly rather than trusting
    # that a guard written earlier still guarded anything.
    if not [b for b in books if not getattr(b, "synthesized", False)]:
        return price_health.Decision(
            None, primary, crosschecks,
            "no order-book cross-check has been recorded yet")
    if all(not b.healthy for b in books) and not (
            usdc_pool and usdc_pool.healthy):
        return price_health.Decision(
            None, primary, crosschecks,
            "every order-book cross-check is stale or unhealthy")
    # An RPC error on either live pool means we could not confirm a venue we
    # price from or check against -- not the same as a venue being thin.
    for pool in (primary, usdc_pool):
        if pool is not None and "request failed" in (pool.reason or ""):
            return price_health.Decision(
                None, primary, crosschecks,
                f"{pool.name} could not be reached")

    return price_health.evaluate(primary, crosschecks, usdc_names)


def xrp_usd() -> Optional[float]:
    """USD per 1 XRP, derived from the RLUSD/XRP AMM as the PRIMARY
    anchor, with USD.GH and USD.Bitstamp as sanity checks. Returns:
    - None if RLUSD didn't resolve at all (fail-closed on the primary),
    - None if RLUSD resolved but disagrees with EVERY sanity check
      by >PRICE_CHECK_MAX_ABS_PCT (Charlie ruling 2026-09-21: refuse
      to paper over a primary-anchor drift with a median).

    The chip surface reads xrp_usd_sources() when this returns None to
    render "price check failed" with the three values in the tooltip
    — the reader sees exactly what disagreed."""
    # Honor a fresh cache entry even when the cached value is None — that's
    # the negative-cache path that prevents re-spamming XRPL during an outage.
    if _cache_has_fresh(("xrp_usd",)):
        return _cache_get(("xrp_usd",))

    # HEALTH-FILTERED (2026-11-29). The old path built a `sanity` list of
    # bare prices and called _rlusd_diverges_from_both, which had no notion
    # of whether a source was worth listening to. Two dead pools
    # (GateHub 10,035 XRP, Bitstamp 4,040 XRP) therefore outvoted a live one
    # (RLUSD 1,910,791 XRP) and withheld every USD figure site-wide, while
    # RLUSD and USDC agreed with each other to 0.02%.
    #
    # Now every source carries a health verdict in ITS OWN terms -- pools on
    # reserve size and $1,000 price impact, books on depth and spread -- and
    # price_health.evaluate() applies the rule. _rlusd_diverges_from_both is
    # no longer on the live path.
    decision = _evaluate_price_sources()

    # Keep the legacy (label, price) shape for the chip surface, now drawn
    # from the verdicts so the tooltip and the decision cannot disagree.
    _cache_put(("xrp_usd_sources",),
               [(s.name, s.price) for s in
                [decision.primary] + list(decision.crosschecks)
                if s.price is not None])
    _cache_put(("xrp_usd_decision",), decision)

    if not decision.serving:
        # FAIL CLOSED, and clear the value so no stale figure stays
        # readable. The 2026-11-29 incident left $0.9487 in the header for
        # hours while the live mid was $0.9263, because the previous value
        # was never cleared -- a stale number shown as current.
        _cache_put(("xrp_usd",), None)
        _cache_put(("xrp_usd_fetched_at",), int(time.time()))
        _cache_put(("xrp_usd_check_failed",), True)
        return None

    _cache_put(("xrp_usd",), decision.price)
    # Stamp the wall-clock time of the successful sample fetch so the
    # header chip can show "as of HH:MM UTC" — a frozen anchor pool set
    # would otherwise be invisible to the reader.
    _cache_put(("xrp_usd_fetched_at",), int(time.time()))
    _cache_put(("xrp_usd_check_failed",), False)
    # decision.price, not the old rlusd_rate local -- that variable was
    # defined by the sanity-list loop this edit removed, and leaving the
    # stale `return rlusd_rate` behind raised NameError at the end of the
    # serve path. The verdict block ran fine, so only a real call through
    # xrp_usd() surfaced it.
    return decision.price


def xrp_usd_check_failed() -> bool:
    """True if the last fetch produced a divergence-check failure
    (RLUSD diverged from both sanity checks by >3%). Read by the header
    chip to render "price check failed" with the three values in the
    tooltip instead of a bogus number."""
    return bool(_cache_get(("xrp_usd_check_failed",)))


def xrp_usd_sources():
    """Returns the list of (label, usd_per_xrp) samples used in the last
    median calculation. Useful for the methodology page and debugging."""
    return _cache_get(("xrp_usd_sources",)) or []


def xrp_usd_source_line() -> str:
    """The one-line provenance shown UNDER a served price.

    Only ever rendered on a SERVE verdict, so it can state the derivation
    plainly. price_health owns the wording.
    """
    return price_health.SOURCE_LINE


def xrp_usd_failure_header() -> str:
    """What the header says INSTEAD of a price when we fail closed."""
    return price_health.FAILURE_HEADER


def xrp_usd_hover() -> str:
    """Visitor-facing explanation of a fail-closed verdict, naming every
    source and why each one did or did not count.

    NEVER raises and never returns a dollar figure: failure_hover() drops
    any clause carrying one. Returning "" here (no decision cached yet)
    lets the template fall back to its own copy rather than render an
    empty tooltip.
    """
    decision = _cache_get(("xrp_usd_decision",))
    if decision is None:
        return ""
    if decision.serving:
        # No hover to build, and asking for one is not an error. Without
        # this, failure_hover() raises its "called on a SERVING decision"
        # guard on EVERY served page and we log a warning for normal,
        # healthy operation -- training ourselves to ignore the log.
        return ""
    try:
        return price_health.failure_hover(decision)
    except Exception as err:  # noqa: BLE001  belt and braces
        logging.getLogger(__name__).warning(
            "failure_hover failed (%s); falling back", type(err).__name__)
        return ""


def xrp_usd_fetched_at() -> Optional[int]:
    """Unix timestamp (UTC seconds) of the LAST successful xrp_usd()
    sample fetch, or None if we've never successfully sampled. Read by
    the header chip so a stalled anchor pool set is visible."""
    return _cache_get(("xrp_usd_fetched_at",))


def xrp_usd_sample() -> dict:
    """One coherent XRP/USD observation, shaped for the history writer.

    Exists because the anchor is otherwise never persisted: it lives in a
    ~60s in-memory cache and nowhere else, so there is no way to answer
    "what was XRP worth when this payment closed?". /wallet can therefore
    only label its dollar figures as render-time conversions (the same
    185,017,485.5 XRP transfer read $276.9M on one page and $232.1M on
    another, 2026-10-30).

    `xrp_usd()` is called FIRST so the cache is populated, then every
    other field is read out of that same cache entry -- one observation,
    not four independent ones that could straddle a TTL boundary.

    All three anchors are returned, not just the chosen rate, so a later
    reader can see what the sanity checks said at that moment -- including
    the case where RLUSD diverged from BOTH and we refused to serve.

    `snapshot_ts` is the price's own sample time (`xrp_usd_fetched_at()`)
    when we have one, so re-observing the SAME cached price is idempotent
    under the writer's ON CONFLICT DO NOTHING. It falls back to now() for
    the RLUSD-unavailable path, where no successful fetch time exists but
    the failure itself is still worth recording.

    A None `chosen_rate` is meaningful and must never be backfilled or
    interpolated:
      * chosen_rate None + check_failed True  -> RLUSD resolved but
        diverged from every sanity check by >PRICE_CHECK_MAX_ABS_PCT.
      * chosen_rate None + check_failed False -> RLUSD did not resolve
        at all (fail-closed on the primary).
    """
    rate = xrp_usd()
    sources = dict(xrp_usd_sources() or [])
    fetched_at = xrp_usd_fetched_at()
    return {
        "snapshot_ts": int(fetched_at) if fetched_at else int(time.time()),
        "chosen_rate": rate,
        "rlusd_rate": sources.get("RLUSD"),
        "usd_gh_rate": sources.get("USD.GH"),
        "usd_bitstamp_rate": sources.get("USD.Bitstamp"),
        "check_failed": bool(xrp_usd_check_failed()),
        "derivation_method": "rlusd_amm_primary",
    }


def token_usd(currency: str, issuer: str) -> Optional[float]:
    """USD per 1 unit of token. Strategy:
      1. If token is XRP → return xrp_usd().
      2. If token is a known stablecoin in our anchor set → return ~1.0.
      3. Otherwise: derive token/XRP from the token's XRP-paired AMM, then
         multiply by XRP/USD.
    Returns None if pricing isn't available (no XRP-paired AMM, etc.)."""
    if currency == "XRP" or (currency is None and issuer is None):
        return xrp_usd()
    cache_key = ("token_usd", currency, issuer)
    if _cache_has_fresh(cache_key):
        return _cache_get(cache_key)

    if (currency, issuer) in _STABLE_KEYS:
        _cache_put(cache_key, 1.0)
        return 1.0

    xrp_per_token = _xrp_per_unit_via_amm(currency, issuer)
    if xrp_per_token is None:
        _cache_put(cache_key, None)
        return None
    usd_per_xrp = xrp_usd()
    if usd_per_xrp is None:
        _cache_put(cache_key, None)
        return None
    rate = xrp_per_token * usd_per_xrp
    _cache_put(cache_key, rate)
    return rate


def value_amount_usd(amount) -> Optional[float]:
    """Given an XRPL Payment Amount (either a drops-string for XRP or a
    {currency, issuer, value} dict for tokens), return its USD value or None.

    This is the single function the rest of the app should call when
    converting a tx amount into USD — keeps all the branching here.
    """
    xrp = _amount_xrp(amount)
    if xrp is not None:
        rate = xrp_usd()
        return xrp * rate if rate is not None else None
    tok = _amount_token(amount)
    if tok is not None:
        cur, iss, val = tok
        rate = token_usd(cur, iss)
        return val * rate if rate is not None else None
    return None


def value_amount_xrp(amount) -> Optional[float]:
    """XRP-equivalent value of an XRPL Payment Amount.

    Mirrors value_amount_usd but stays inside the XRP unit so callers can
    compare against XRP-denominated thresholds (e.g. the whale floor) without
    a second USD→XRP conversion.
      - drops-string → drops / 1_000_000
      - token dict   → value * xrp_per_token (via XRP/<token> AMM)
    Returns None if the token has no XRP-paired AMM, or the AMM query fails.
    """
    xrp = _amount_xrp(amount)
    if xrp is not None:
        return xrp
    tok = _amount_token(amount)
    if tok is not None:
        cur, iss, val = tok
        xrp_per_token = _xrp_per_unit_via_amm(cur, iss)
        return val * xrp_per_token if xrp_per_token is not None else None
    return None
