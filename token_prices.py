"""
Token XRP-price derivation.

Reads the in-memory ranked AMM pool list (or amm_ranked.json on a
standalone run) and writes one row per XRP-paired token to the
token_prices Postgres table. Each token's price is derived from its
single XRP-paired AMM pool — the XRPL AMM protocol enforces uniqueness
(exactly one AMM per asset pair), so there is no multi-pool tie-breaking
to do. The investigation pass confirmed this against 22,197 XRP-paired
pools: every token had exactly one XRP-paired pool.

Dust-pool gate
--------------
64.8% of XRP-paired pools have less than 100 XRP of reserve. At that
depth a single small swap moves the constant-product price 30%+, so the
"implied price" stops reflecting market consensus and starts reflecting
whoever placed the last $5 trade. We refuse to publish prices below
MIN_POOL_XRP_RESERVE (default 2,500 XRP reserve). The absence of a row
IS the signal — consumers must not backfill those tokens with stale
data; they need to render "—" / "thin liquidity" instead.

The floor is editorial. 2,500 XRP per side is the depth at which
arbitrage gravity reliably pulls the implied price toward external
reference: a ~10% price move requires ~$340 of trade flow, well
within retail arb capacity. Pools below this drift visibly (e.g. a
1,085-XRP "LTC" pool implied 39 XRP/tok when the market was ~66).
Override via the MIN_POOL_XRP_RESERVE env var when sweeping. The
1,000-XRP starting floor was raised to 2,500 after the LTC/ASTEROID
visible-error cases on 2026-05-24; 5,000 was tested but cut 73% of
priceable tokens including top-15 actives (SENT, GiB) whose pools
are shallow-but-honest.

Integration
-----------
v1 piggybacks on rank_amms.main(): after the final amm_ranked_pools
mirror, the in-memory `ranked` list is passed in and prices are
upserted. Same cadence as the ranker, no separate launchd plist, no
schedule drift, and the price snapshot is always paired with the pool
snapshot it was derived from. A __main__ entrypoint is preserved for
ad-hoc runs against amm_ranked.json on the Mac.
"""

import json
import logging
import os
import sys
import time

import db

MIN_POOL_XRP_RESERVE = float(os.environ.get("MIN_POOL_XRP_RESERVE", "2500"))
RANKED_PATH = os.path.join(os.path.dirname(__file__), "amm_ranked.json")


def derive_prices_from_pools(pools, snapshot_ts):
    """Compute XRP-equivalent prices for each XRP-paired token whose pool
    reserve clears MIN_POOL_XRP_RESERVE. Pure function (no I/O); accepts
    the in-memory pool list shape used by rank_amms / amm_ranked.json.

    Returns (rows, skipped_dust, skipped_other) — rows is ready for
    db.write_token_prices; skipped_* counters drive the run summary."""
    rows = []
    skipped_dust = 0
    skipped_other = 0
    for p in pools:
        kind = p.get("kind")
        if kind not in ("xrp_first", "xrp_second"):
            continue
        a = p.get("asset_a") or {}
        b = p.get("asset_b") or {}
        if a.get("currency") == "XRP":
            xrp_amt = p.get("amount_a")
            tok_amt = p.get("amount_b")
            tok_asset = b
        else:
            xrp_amt = p.get("amount_b")
            tok_amt = p.get("amount_a")
            tok_asset = a
        if not xrp_amt or not tok_amt or tok_amt <= 0:
            skipped_other += 1
            continue
        if xrp_amt < MIN_POOL_XRP_RESERVE:
            skipped_dust += 1
            continue
        currency = tok_asset.get("currency")
        issuer = tok_asset.get("issuer")
        if not currency or not issuer:
            skipped_other += 1
            continue
        rows.append({
            "currency": currency,
            "issuer": issuer,
            "snapshot_ts": snapshot_ts,
            "xrp_price": xrp_amt / tok_amt,
            "pool_amm_account": p.get("amm_account"),
            "pool_xrp_reserve": xrp_amt,
            "pool_token_reserve": tok_amt,
            "derivation_method": "direct_xrp_pool",
        })
    return rows, skipped_dust, skipped_other


def token_asset_of(pool):
    """Return (currency, issuer) of the NON-XRP side, or None.

    `kind` is set by rank_amms; anything else is not an XRP-paired pool and
    is not priced here.
    """
    if pool.get("kind") not in ("xrp_first", "xrp_second"):
        return None
    a = pool.get("asset_a") or {}
    b = pool.get("asset_b") or {}
    tok = b if a.get("currency") == "XRP" else a
    cur, iss = tok.get("currency"), tok.get("issuer")
    if not cur or not iss:
        return None
    return cur, iss


def pools_to_refresh(pools):
    """The pools worth a live re-read: XRP-paired, and clearing the floor on
    their LAST-KNOWN reserve.

    The stale reserve is only a prefilter -- it decides who we ASK about, not
    what we publish. A pool that has since fallen below the floor is dropped
    by derive_prices_from_pools after the fresh read, as it always was.
    """
    out = []
    for p in pools:
        if token_asset_of(p) is None:
            continue
        a = p.get("asset_a") or {}
        xrp_amt = p.get("amount_a") if a.get("currency") == "XRP" else p.get("amount_b")
        if not xrp_amt or xrp_amt < MIN_POOL_XRP_RESERVE:
            continue
        out.append(p)
    return out


def _parse_amm_reserves(result, token_currency):
    """Pull (xrp_amount, token_amount) out of an amm_info result.

    We always ask with asset=XRP, so `amount` is XRP drops (a string) and
    `amount2` is the IOU object. Returns None when the shape is not what we
    asked for -- never a guess.
    """
    amm = (result or {}).get("amm")
    if not isinstance(amm, dict):
        return None
    xrp_raw, tok_raw = amm.get("amount"), amm.get("amount2")
    if not isinstance(xrp_raw, str) or not isinstance(tok_raw, dict):
        return None
    if tok_raw.get("currency") != token_currency:
        return None
    try:
        xrp_amt = int(xrp_raw) / 1_000_000
        tok_amt = float(tok_raw.get("value"))
    except (TypeError, ValueError):
        return None
    if xrp_amt <= 0 or tok_amt <= 0:
        return None
    return xrp_amt, tok_amt


# Pacing for the live re-read. Charlie ruling 2026-12-06: <=1 req/s.
#
# The first cut of refresh_reserves_from_node had NO pacing at all and issued
# every amm_info back-to-back -- measured in production at ~11 calls in 0.09s
# (>100 req/s) for 97 pools. It completed and the node served all of them, but
# a burst is not a pacing policy, and at the full ~231 pools it is worse.
#
# Note rank_amms.DEFAULT_RPS is 5.0 ("safe under public-node throttling"), so
# the repo is not internally consistent about what the convention is. 1.0 is
# the stricter of the two and is what was ruled, so it is the default here;
# TOKEN_PRICES_REFRESH_RPS can raise it without a code change if the owner
# later reconciles the two numbers.
DEFAULT_REFRESH_RPS = float(os.environ.get("TOKEN_PRICES_REFRESH_RPS", "1.0"))


def refresh_reserves_from_node(pools, client=None, rps=None,
                               sleep=None, clock=None):
    """Re-read `amm_info` from OUR node for every pool that will be priced.

    Why (Charlie "(b)", 2026-12-06): a full rank_amms pass takes ~24h over
    ~31K pools at pacing <=1/s, but the walker runs hourly and re-derived
    prices from the last COMPLETED pass's on-disk reserves. Prices were
    therefore up to a day old while being stamped "now". This re-reads only
    the pools actually shown on pages (~231), which is ~0.064 req/s against a
    node already sustaining <=1/s, and writes no extra Neon rows.

    A pool whose read FAILS is EXCLUDED from the returned list rather than
    passed through with stale numbers: publishing a day-old reserve under a
    fresh timestamp is the bug being fixed. Its series simply gaps for the
    cycle, which (a3) already makes a normal, readable state.

    Paced at `rps` requests/second (default DEFAULT_REFRESH_RPS = 1.0). The
    pacing is applied around EVERY attempt, including ones that raise, so a
    failing node is not hammered at full speed -- which is exactly when
    backing off matters most.

    `sleep` and `clock` are injectable so the pacing can be asserted in a
    test without the test actually sleeping.

    Returns (fresh_pools, stats).
    """
    from xrpl.models.currencies import XRP, IssuedCurrency
    from xrpl.models.requests import AMMInfo

    log = logging.getLogger("token_prices")
    if client is None:
        import xrpl_client
        client = xrpl_client.get_client(walker_name="token_prices")
    if sleep is None:
        sleep = time.sleep
    if clock is None:
        clock = time.monotonic
    if rps is None:
        rps = DEFAULT_REFRESH_RPS
    # Same shape as rank_amms: a minimum interval between request starts.
    delay = 1.0 / max(float(rps), 0.1)
    last_start = None

    candidates = pools_to_refresh(pools)
    stats = {
        "candidates": len(candidates),
        "refreshed": 0,
        "failed": 0,
        "unchanged_reserves": 0,
    }
    fresh = []
    for p in candidates:
        cur, iss = token_asset_of(p)
        # Pace BEFORE the attempt, and never before the first one -- an
        # opening sleep would just delay the run by one interval.
        if last_start is not None:
            elapsed = clock() - last_start
            if elapsed < delay:
                sleep(delay - elapsed)
        last_start = clock()
        try:
            resp = client.request(AMMInfo(
                asset=XRP(),
                asset2=IssuedCurrency(currency=cur, issuer=iss),
            ))
            parsed = _parse_amm_reserves(getattr(resp, "result", None), cur)
        except Exception as e:
            log.warning("amm_info failed for %s.%s: %s", cur, iss[:12], e)
            parsed = None
        if parsed is None:
            stats["failed"] += 1
            continue
        xrp_amt, tok_amt = parsed
        q = dict(p)
        a = q.get("asset_a") or {}
        if a.get("currency") == "XRP":
            before = q.get("amount_a"), q.get("amount_b")
            q["amount_a"], q["amount_b"] = xrp_amt, tok_amt
        else:
            before = q.get("amount_b"), q.get("amount_a")
            q["amount_b"], q["amount_a"] = xrp_amt, tok_amt
        if before == (xrp_amt, tok_amt):
            stats["unchanged_reserves"] += 1
        stats["refreshed"] += 1
        fresh.append(q)
    return fresh, stats


def run_once(pools=None, snapshot_ts=None, live_reserves=False, client=None):
    """Derive + write token prices. If pools is None, loads
    amm_ranked.json. Silent no-op when PG isn't configured.

    `live_reserves=True` re-reads amm_info from our own node for the pools
    that will be priced, instead of trusting the on-disk ranked snapshot.

    Returns (written, skipped_dust, skipped_other, skipped_unchanged)."""
    log = logging.getLogger("token_prices")
    if pools is None:
        if not os.path.exists(RANKED_PATH):
            log.warning(
                "no pools provided and %s not present; nothing to do",
                RANKED_PATH,
            )
            return (0, 0, 0, 0)
        with open(RANKED_PATH) as f:
            pools = json.load(f)
    if snapshot_ts is None:
        snapshot_ts = int(time.time())
    refresh_stats = None
    if live_reserves:
        pools, refresh_stats = refresh_reserves_from_node(pools, client=client)
        log.info(
            "token_prices live re-read: candidates=%d refreshed=%d failed=%d "
            "unchanged_reserves=%d",
            refresh_stats["candidates"], refresh_stats["refreshed"],
            refresh_stats["failed"], refresh_stats["unchanged_reserves"],
        )
    rows, skipped_dust, skipped_other = derive_prices_from_pools(
        pools, snapshot_ts
    )
    if not rows:
        log.warning(
            "derived 0 rows from %d pools — not writing", len(pools)
        )
        return (0, skipped_dust, skipped_other, 0)
    written, skipped_unchanged = db.write_token_prices(rows)
    log.info(
        "token_prices: written=%d unchanged_skipped=%d dust_skipped=%d "
        "other_skipped=%d floor=%g XRP",
        written, skipped_unchanged, skipped_dust, skipped_other,
        MIN_POOL_XRP_RESERVE,
    )
    return (written, skipped_dust, skipped_other, skipped_unchanged)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    t0 = time.time()
    live = os.environ.get("TOKEN_PRICES_LIVE_RESERVES", "") == "1"
    try:
        written, dust, other, unchanged = run_once(live_reserves=live)
    except Exception:
        logging.getLogger("token_prices").exception("run failed")
        sys.exit(1)
    elapsed = round(time.time() - t0, 2)
    print(
        f"[token_prices] written={written} unchanged_skipped={unchanged} "
        f"dust_skipped={dust} other_skipped={other} "
        f"live_reserves={'yes' if live else 'no'} "
        f"floor={MIN_POOL_XRP_RESERVE:g} XRP "
        f"elapsed={elapsed}s",
        flush=True,
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
