#!/usr/bin/env python3
"""Measure order-book health on the Lenovo and write it to Postgres.

WHY THIS RUNS HERE AND NOT ON RENDER. Render computes the header price inside
gunicorn and cannot reach 127.0.0.1:5005. Book depth is only measurable
through an admin-role connection: the public port caps book_offers at 100
offers regardless of `limit`, and on a dust-heavy book (USDC median offer
$10.28 across 346 offers) that cap lands somewhere different every call --
which is what produced a one-off $2,096 depth reading against an otherwise
stable $42k. Exposing an admin port to reach it from Render was rejected: an
admin role can run `stop` and `can_delete`.

So the Lenovo measures and writes; Render reads and judges staleness. Render
treats any row older than 180s as IGNORED, so a stalled timer degrades the
site to pool-only rather than letting a stale cross-check vouch for a price.

READ-ONLY against the node. Only book_offers, only on loopback.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db                                    # noqa: E402
from price_oracle import measure_book         # noqa: E402  (shared logic)

WALKER_NAME = "book_health_walker"
CADENCE_SECONDS = 60

# Loopback ONLY. Not configurable by env on purpose: an admin-role endpoint
# must never become something a deploy can point elsewhere.
ADMIN_RPC = "http://127.0.0.1:5005"

# The admin role honours `limit`, unlike the public port's hard 100. 5000 is
# deep enough that hitting it means the book genuinely runs deeper than we
# measured, which `capped` then records as a lower bound.
REQUEST_LIMIT = 5000

STATE_DIR = "/home/charlie/xrpldashboard/launchd_state"
RLUSD_HEX = "524C555344000000000000000000000000000000"
USDC_HEX = "5553444300000000000000000000000000000000"

# book_id -> (currency, issuer, counts_as_usdc)
#
# counts_as_usdc is TRUE only for Circle. Only USDC sources can SATISFY the
# "at least one healthy USDC source" rule; GateHub and Bitstamp can still
# FAIL the check by disagreeing while healthy, but a dead legacy book must
# never be able to green-light a price on its own.
BOOKS = {
    "XRP/USDC.circle":   (USDC_HEX, "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE", True),
    "XRP/USD.gatehub":   ("USD", "rhub8VRN55s94qWKDv6jmDy1pUykJzF3wq", False),
    "XRP/USD.bitstamp":  ("USD", "rvYAfWj5gh67oV6fW32ZzP3Aw4Eubs59B", False),
}

MIN_DEPTH_USD = 10_000.0
MAX_SPREAD_PCT = 1.0

log = logging.getLogger(WALKER_NAME)


def _rpc(method: str, params: dict, timeout: float = 20.0) -> dict:
    body = json.dumps({"method": method, "params": [params]}).encode()
    req = urllib.request.Request(
        ADMIN_RPC, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp).get("result") or {}


def _fetch_side(gets: dict, pays: dict) -> list:
    return _rpc("book_offers", {
        "taker_gets": gets, "taker_pays": pays,
        "limit": REQUEST_LIMIT, "ledger_index": "validated",
    }).get("offers") or []


def measure_one(book_id: str, currency: str, issuer: str) -> dict:
    """Measure one book. Raises on RPC failure so the caller can record the
    row as unhealthy-with-reason rather than silently skipping it -- a book
    missing from the table reads to Render as 'no data', which is not the
    same claim as 'we tried and could not measure it'."""
    xrp = {"currency": "XRP"}
    tok = {"currency": currency, "issuer": issuer}
    bids = _fetch_side(tok, xrp)
    asks = _fetch_side(xrp, tok)
    m = measure_book(bids, asks, requested_limit=REQUEST_LIMIT)

    # REASON CODES, never sentences. This used to store prose like
    #   "funded depth $0 within 1% of mid, below $10,000; spread 4.49%..."
    # which Render then rendered verbatim -- putting dollar figures on a page
    # that says it has no price, and making the wording un-editable without a
    # migration. price_health.REASON_TEXT owns the words; this owns the facts.
    reasons = []
    if m["mid"] is None:
        reasons.append("empty_book")
    else:
        if (m["depth_usd"] or 0) < MIN_DEPTH_USD:
            reasons.append("depth_below_min")
        if (m["spread_pct"] or 0) > MAX_SPREAD_PCT:
            reasons.append("spread_above_max")
    m["healthy"] = not reasons
    m["reason"] = ",".join(reasons)
    return m


def run() -> dict:
    db.write_walker_health_start(WALKER_NAME, cadence_seconds=CADENCE_SECONDS)
    rows, errors = [], []
    for book_id, (cur, iss, is_usdc) in BOOKS.items():
        try:
            m = measure_one(book_id, cur, iss)
            m.update(book_id=book_id, counts_as_usdc=is_usdc)
            rows.append(m)
        except Exception as err:                      # noqa: BLE001
            errors.append(f"{book_id}: {type(err).__name__}")
            # An unmeasurable book is written as UNHEALTHY with the reason,
            # never left stale in the table. A row that silently keeps its
            # previous values would let an old healthy verdict vouch for a
            # price the node can no longer confirm.
            rows.append(dict(
                book_id=book_id, counts_as_usdc=is_usdc, healthy=False,
                capped=False, mid=None, best_bid=None, best_ask=None,
                spread_pct=None, depth_usd=None, largest_usd=None,
                offers=None, counted=None,
                reason="fetch_failed"))

    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            for r in rows:
                cur.execute(
                    """INSERT INTO book_health
                         (book_id, counts_as_usdc, measured_at, healthy,
                          capped, mid, best_bid, best_ask, spread_pct,
                          depth_usd, largest_usd, offers_fetched, counted,
                          reason)
                       VALUES (%s,%s,NOW(),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (book_id) DO UPDATE SET
                         counts_as_usdc = EXCLUDED.counts_as_usdc,
                         measured_at    = EXCLUDED.measured_at,
                         healthy        = EXCLUDED.healthy,
                         capped         = EXCLUDED.capped,
                         mid            = EXCLUDED.mid,
                         best_bid       = EXCLUDED.best_bid,
                         best_ask       = EXCLUDED.best_ask,
                         spread_pct     = EXCLUDED.spread_pct,
                         depth_usd      = EXCLUDED.depth_usd,
                         largest_usd    = EXCLUDED.largest_usd,
                         offers_fetched = EXCLUDED.offers_fetched,
                         counted        = EXCLUDED.counted,
                         reason         = EXCLUDED.reason""",
                    (r["book_id"], r["counts_as_usdc"], r["healthy"],
                     bool(r.get("capped")), r.get("mid"), r.get("best_bid"),
                     r.get("best_ask"), r.get("spread_pct"),
                     r.get("depth_usd"), r.get("largest_usd"),
                     r.get("offers"), r.get("counted"), r.get("reason")))
        conn.commit()

    healthy = sum(1 for r in rows if r["healthy"])
    return {"books": len(rows), "healthy": healthy,
            "errors": errors, "rows": rows}


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
    try:
        res = run()
    except Exception as err:                          # noqa: BLE001
        log.error("ABORTED: %s: %s", type(err).__name__, err)
        try:
            db.write_walker_health_end(
                WALKER_NAME, ok=False,
                message=f"failed: {type(err).__name__}")
        except Exception:                             # pragma: no cover
            pass
        return 1

    msg = (f"ok books={res['books']} healthy={res['healthy']}"
           + (f" errors={len(res['errors'])}" if res["errors"] else ""))
    # Figures are fine HERE -- this is the journal, not a visitor page.
    for r in res["rows"]:
        log.info("  %-18s healthy=%s depth=%s spread=%s capped=%s %s",
                 r["book_id"], r["healthy"],
                 f"${r['depth_usd']:,.0f}" if r.get("depth_usd") else "-",
                 f"{r['spread_pct']:.2f}%" if r.get("spread_pct") else "-",
                 bool(r.get("capped")), r.get("reason") or "")
    db.write_walker_health_end(WALKER_NAME, ok=True, message=msg)

    # last_ok stamp so dockvault_mirror_freshness_canary can meta-watch this
    # job. Written only on a completed run -- there is no findings axis here,
    # so a non-zero exit must withhold the stamp.
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, f"{WALKER_NAME}_last_ok"), "w") as fh:
            fh.write(str(int(time.time())))
    except Exception as err:                          # noqa: BLE001
        log.warning("stamp write failed: %s", type(err).__name__)

    log.info("%s", msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
