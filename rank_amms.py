"""
Rank every AMM in amm_index.json by TVL.

For each indexed AMM (account ID + asset pair from the bootstrap scan),
hit AMMInfo on the XRP Ledger to get current reserves and trading fee,
compute TVL in USD, and write the ranked list to amm_ranked.json.

XRP-paired pools (77% of the index) get a TVL using the LIVE XRP price
(resolved once per invocation from xrp_price.fetch_xrp_price(), the same
XRP/RLUSD AMM reference the site renders) plus any token-side USD peg from
token_names.json. Token-token pools
(23%) are tagged tvl_status="non_xrp_pair" — TVL is best-effort if we
know both sides' pegs, otherwise None and they sort to the bottom.

Resumable: progress saved every SAVE_EVERY pools so a network blip or
Ctrl-C picks up where it left off. Same retry/backoff pattern as
scan_all_amms.py.

Usage:
    python rank_amms.py                # rank all 9,559
    python rank_amms.py --limit 100    # smoke test against first 100
    python rank_amms.py --rps 8        # bump pacing to 8 req/sec
    python rank_amms.py --reset        # discard prior progress, start fresh

Outputs (next to this script):
    amm_ranked.json        — list of ranked AMMs (sorted by TVL desc)
    amm_rank_state.json    — resume cursor + counters
    amm_rank.log           — progress log (tail -f to watch)
"""

from xrpl.models.requests import AMMInfo
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
import sys
import time

import db
import xrpl_client

# Mirrors ~/Library/LaunchAgents/com.charliebruce.xrpldashboard.rank_amms.plist
# StartInterval. Read by /walker_health for per-row staleness thresholds.
WALKER_CADENCE_SECONDS = 3600

# GAP-5 (Charlie 2026-09-25): own-node-first as CODE default, s1 as a
# LABELED fallback. Pre-fix this ranker built a bare JsonRpcClient on
# XRPL_NODE with a hardcoded s1.ripple.com default — sovereign only while
# the plist env said so, silent s1 the moment it didn't, no fallback if our
# node was down. Now every amm_info goes through xrpl_client.XrplClient
# (LOCAL_NODE with retry-before-cascade, then PUBLIC_NODES s1 → s2), and
# xrpl_client.RunFallbackSink collapses every cascade in a pass into ONE
# walker_node_fallback row. The pass's sourcing rides in the amm_ranker
# heartbeat `extra` (read by /pools for its disclosure banner) and in the
# walker_health message.
WALKER_NAME = "rank_amms"
_sink = None            # xrpl_client.RunFallbackSink for the current pass
_rpc_made_this_run = False
# 2027-01-01 Charlie fix: this was `XRP_USD_PRICE = 1.44`, a literal committed
# in 676c60a ("Launch state") on 2026-05-06 and NEVER updated — so every
# tvl_usd row the ranker has ever written priced XRP at $1.44 regardless of
# the market. On 2027-01-01 the live price was $0.7495, making the published
# /pools total 1.92x too high ($36.84M reported vs ~$19.2M real).
#
# Now resolved ONCE per invocation from xrp_price.fetch_xrp_price() -- the
# same XRP/RLUSD AMM reference the site renders -- and deliberately left as
# None until that resolution happens. There is NO fallback constant: if the
# price cannot be fetched the pass aborts rather than writing USD figures
# derived from a guess. A wrong number that looks authoritative is worse
# than a missing one.
XRP_USD_PRICE = None
DEFAULT_RPS = 5.0      # safe under public-node throttling
MAX_RETRIES = 6
BACKOFF_BASE = 2.0
SAVE_EVERY = 100       # pools between full ranked-file writes
LOG_EVERY = 25

HERE = os.path.dirname(os.path.abspath(__file__))
# Concurrency lock (2026-10-26, Charlie ruling after a real incident): a
# manually-started `rank_amms.py --reset` and launchd's own independently
# -scheduled hourly tick ran concurrently against the same checkpoint
# files and raced each other's tmp-file rename, crashing one of them
# (FileNotFoundError on amm_ranked.json.tmp -> amm_ranked.json). launchd
# itself never double-fires ITS OWN job while an instance it started is
# still running -- the hole is that it has no way to know about a
# process it didn't start. A flock-based lock file closes that hole
# regardless of how the second invocation got started (manual, launchd,
# anything). The live amm_ranked_pools table was never at risk either
# way -- the staging-swap fix means only a complete pass's atomic rename
# ever reaches it -- but the LOCAL checkpoint files (this lock protects
# those) have no such protection.
LOCK_PATH = os.path.join(HERE, "amm_rank.lock")
INDEX_PATH   = os.path.join(HERE, "amm_index.json")
INCREMENTAL_PATH = os.path.join(HERE, "amm_index_incremental.json")
RANKED_PATH  = os.path.join(HERE, "amm_ranked.json")
# Written ONLY when a full pass completes (never mid-pass). This is the
# one file the signer may trust for a guaranteed-complete snapshot; the
# live-filling RANKED_PATH above stays as-is for /pools, xrpl_stream,
# daily_snapshot, token_prices — none of those need completeness, only
# the signed leaf does (Charlie 2026-10-01, AMM leaf undercount bug).
RANKED_FINISHED_PATH = os.path.join(HERE, "amm_ranked_finished.json")
# Sidecar: holds ONLY this pass's finished_at, written atomically in the
# same breath as the finished copy. The signer reads this — never
# amm_rank_state.json, whose finished_at is blank for the ~2.5h/night a
# pass is running, which is exactly when the leaf signs (Charlie
# 2026-10-01 ruling: never fall back to the state file for as_of).
RANKED_FINISHED_META_PATH = os.path.join(HERE, "amm_ranked_finished_meta.json")
STATE_PATH   = os.path.join(HERE, "amm_rank_state.json")
LOG_PATH     = os.path.join(HERE, "amm_rank.log")
TOKEN_NAMES_PATH = os.path.join(HERE, "token_names.json")

# 2027-01-01 Charlie fix: peg USD stablecoins by EXPLICIT (currency_hex,
# issuer) allowlist, never by the token's self-declared `category` string.
#
# The old test was `cat in {"stablecoin", "fiat"}`. That pegged NOTHING --
# zero pools were ever tvl_status="exact" -- because real RLUSD is
# categorised "stablecoin_regulated" and real USDC is "unlabeled". Worse,
# token_names.json contains exactly ONE entry with category "stablecoin":
# NRLUSD, an MPT carrying `suppressed: impersonation_risk_pending_review`
# because its name imitates RLUSD. So the obvious one-line "fix" -- widening
# the category set -- would have handed a $1.00 peg to a known impersonator
# and inflated its pool straight into the TVL rankings.
#
# Category is attacker-controlled metadata. Issuer identity is not. Both
# issuers below are attested first-party in their own well-known TOML.
USD_PEG_ISSUERS = {
    # RLUSD -- https://ripple.com/.well-known/xrp-ledger.toml
    ("524C555344000000000000000000000000000000",
     "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"): {"peg_usd": 1.00, "display": "RLUSD"},
    # USDC -- https://circle.com/.well-known/xrp-ledger.toml
    ("5553444300000000000000000000000000000000",
     "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE"): {"peg_usd": 1.00, "display": "USDC"},
}


def log(msg):
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        log(f"WARN failed to load {path}: {e} — starting fresh")
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=None)
    os.replace(tmp, path)


def resolve_xrp_price(fetcher=None):
    """Resolve the live XRP/USD price and publish it as XRP_USD_PRICE.

    Returns the float on success. Raises RuntimeError if the price cannot be
    established -- callers MUST let that abort the pass. Writing tvl_usd from
    a fallback constant is exactly the failure this replaced (a $1.44 literal
    that went unexamined from 2026-05-06 to 2027-01-01 and published a total
    1.92x too high).
    """
    global XRP_USD_PRICE
    fetch = fetcher
    if fetch is None:
        import xrp_price
        fetch = xrp_price.fetch_xrp_price

    data = fetch() or {}
    if data.get("error"):
        raise RuntimeError(f"XRP price unavailable: {data['error']}")

    price = data.get("price")
    try:
        price = float(price)
    except (TypeError, ValueError):
        raise RuntimeError(f"XRP price malformed: {price!r}")

    # A zero/negative price would silently zero out the whole index; a wildly
    # high one means we misread the reserves. Refuse both rather than publish.
    if not (0 < price < 1000):
        raise RuntimeError(f"XRP price out of sane range: {price}")

    XRP_USD_PRICE = price
    return price


def load_token_pegs():
    """Return dict[(currency_hex, issuer)] -> {peg_usd, display, category}.

    peg_usd comes ONLY from USD_PEG_ISSUERS -- issuer identity -- and never
    from the token's self-declared ``category``. See that constant for why.
    """
    pegs = {}
    raw = load_json(TOKEN_NAMES_PATH, {})
    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        key = (entry.get("currency_hex"), entry.get("issuer"))
        spec = USD_PEG_ISSUERS.get(key)
        pegs[key] = {
            "peg_usd": spec["peg_usd"] if spec else None,
            "display": entry.get("currency_display"),
            "category": entry.get("category"),
        }

    # An allowlisted issuer must price even if the token-name walker has not
    # written token_names.json yet: the peg is ours, not the file's.
    for key, spec in USD_PEG_ISSUERS.items():
        existing = pegs.get(key)
        if existing is None:
            pegs[key] = {
                "peg_usd": spec["peg_usd"],
                "display": spec["display"],
                "category": "stablecoin_allowlisted",
            }
        else:
            existing["peg_usd"] = spec["peg_usd"]

    return pegs


def load_verified_brands():
    """Return dict[currency_hex] -> set of curator-declared allowed issuers.

    This is the CURATED BRAND-PROTECTION LIST. Membership is a
    DECLARATION, not a verification result: a currency_hex is a
    'protected brand' only when a token_names.json entry sets
    `brand_protected: true`, and the allowed issuers come from that
    entry's `brand_allowlist` (falling back to the issuer half of the
    composite key when the field is absent).

    It does NOT gate on `verified_via`, and it does NOT consult the
    two-way TOML chain. Those are separate things:

      * `verified_via` is a one-way citation -- a URL where a curation
        claim was found. Across token_names.json it also carries values
        that are not attestations at all (`lp_derived`,
        `TODO_curation_pass`, `curator_inferred_from_activity`).
      * the two-way proof (on-ledger Domain -> TOML at that domain ->
        that same address back in [[ISSUERS]]) lives in the issuer-facts
        layer as `domain_two_way_proof` ('pass' | 'fail' | 'unchecked'),
        maintained by two_way_toml_verifier_walker. Nothing in this
        function reads it.

    Gating on `verified_via` is what this function USED to do, and the
    EXPLICIT ENROLMENT comment below records why that was removed on
    2026-11-22: writing a citation silently enrolled a brand.

    The display label decoded from the hex (e.g. 'RLUSD') is only
    trustworthy when the issuer is on the per-brand allowlist; any other
    issuer rendering that hex on /pools is currency-code spoofing the
    brand.

    Null-canonical brands: an entry with empty issuer (composite key
    '<hex>:') registers the brand with an empty allowlist, so every XRPL
    issuer of that currency code fails membership and flags. Used for
    tokens with no canonical XRPL issuance -- e.g. ONDO, whose entry
    carries `brand_allowlist: []` because Ondo's own published TOML
    lists OUSG as its XRPL token and no ONDO-issuing wallet."""
    brands = {}
    raw = load_json(TOKEN_NAMES_PATH, {})
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        # EXPLICIT ENROLMENT (2026-11-22). This used to be a substring test
        # on verified_via -- `any(t in ver for t in ("xrp-ledger.toml",
        # "xrpscan@"))` -- which meant writing a citation onto an entry
        # SILENTLY enrolled its currency_hex as a protected brand. 70 of the
        # 73 families were enrolled that way as a side effect of describing
        # provenance, not of deciding to protect a brand, and tiering six
        # issuer-level passes moved the census 73 -> 79 purely because their
        # labels needed a citation to render. Brand protection is now a
        # declaration: `brand_protected: true` plus `brand_allowlist`.
        if not entry.get("brand_protected"):
            continue
        cur_hex = (entry.get("currency_hex") or key.partition(":")[0]).strip()
        if not cur_hex:
            continue
        brands.setdefault(cur_hex, set())
        allow = entry.get("brand_allowlist")
        if allow is None:
            iss = key.partition(":")[2].strip()
            if iss:
                brands[cur_hex].add(iss)
        else:
            brands[cur_hex].update(a for a in allow if a)
    return brands


def decode_currency(currency):
    """XRPL token currency is either 3-char ASCII or 40-char hex.
    Hex codes carry an embedded ASCII name (or junk). Return a display
    string suitable for ranking UI."""
    if not currency or len(currency) <= 4:
        return currency or "?"
    if len(currency) != 40:
        return currency
    try:
        raw = bytes.fromhex(currency).rstrip(b"\x00")
        text = raw.decode("ascii").strip()
        if text and all(32 <= ord(c) < 127 for c in text):
            return text
    except (ValueError, UnicodeDecodeError):
        pass
    return currency[:8].upper()  # short hex if undecodable


def normalize_pair(asset, asset2, pegs, verified_brands=None):
    """Return (display_pair, asset_meta_a, asset_meta_b, kind).
    kind ∈ {'xrp_first', 'xrp_second', 'non_xrp'}.

    When verified_brands is provided, sides whose currency_hex matches a
    TOML-attested brand but whose issuer is not on the allowlist get
    unverified_brand=True so downstream UI can flag the spoof."""
    if verified_brands is None:
        verified_brands = {}

    def meta(side):
        cur = side.get("currency", "?")
        issuer = side.get("issuer")
        if cur == "XRP":
            return {"display": "XRP", "currency": "XRP", "issuer": None,
                    "peg_usd": XRP_USD_PRICE, "category": "native",
                    "unverified_brand": False}
        peg_entry = pegs.get((cur, issuer))
        if peg_entry:
            return {"display": peg_entry["display"], "currency": cur,
                    "issuer": issuer, "peg_usd": peg_entry["peg_usd"],
                    "category": peg_entry["category"],
                    "unverified_brand": False}
        unverified = (cur in verified_brands
                      and issuer not in verified_brands[cur])
        return {"display": decode_currency(cur), "currency": cur,
                "issuer": issuer, "peg_usd": None, "category": None,
                "unverified_brand": unverified}

    a = meta(asset)
    b = meta(asset2)
    if a["currency"] == "XRP":
        kind = "xrp_first"
    elif b["currency"] == "XRP":
        kind = "xrp_second"
    else:
        kind = "non_xrp"
    pair = f"{a['display']}/{b['display']}"
    return pair, a, b, kind


def amount_to_float(amt):
    """AMMInfo amount is either a drops-string (XRP) or {value,currency,issuer}."""
    if isinstance(amt, str):
        return int(amt) / 1_000_000.0  # drops -> XRP
    if isinstance(amt, dict):
        try:
            return float(amt.get("value", 0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _run_sourcing():
    """Sourcing flag for THIS pass. If the pass made no RPC (the
    'already finished' early return), carry over the previous heartbeat's
    recorded sourcing rather than claiming sovereign for reads that never
    happened."""
    if _rpc_made_this_run and _sink is not None:
        return _sink.sourcing
    try:
        hb = db.read_heartbeat("amm_ranker") or {}
        extra = hb.get("extra") if isinstance(hb, dict) else None
        prev = (extra or {}).get("sourcing") if isinstance(extra, dict) else None
        if prev:
            return prev
    except Exception:
        pass
    return "sovereign"


def request_with_retry(client, request):
    global _rpc_made_this_run
    _rpc_made_this_run = True
    last_err = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = client.request(request)
            if "error" in resp.result:
                err = resp.result.get("error")
                if err == "actNotFound":
                    return None  # AMM was deleted; skip cleanly
                raise RuntimeError(f"node error: {err}")
            return resp
        except Exception as e:
            last_err = e
            wait = BACKOFF_BASE ** attempt
            time.sleep(wait)
    raise RuntimeError(f"exhausted retries: {last_err}")


def rank_one(client, amm_entry, pegs, verified_brands=None):
    """Return a ranked-pool dict, or None if the AMM couldn't be priced."""
    asset  = amm_entry.get("Asset", {})
    asset2 = amm_entry.get("Asset2", {})
    pair, meta_a, meta_b, kind = normalize_pair(
        asset, asset2, pegs, verified_brands
    )

    try:
        resp = request_with_retry(client, AMMInfo(asset=asset, asset2=asset2))
    except Exception as e:
        return {"pair": pair, "amm_account": amm_entry.get("Account"),
                "tvl_status": "error", "error": str(e)[:120],
                "kind": kind, "asset_a": meta_a, "asset_b": meta_b}

    if resp is None:
        return None  # actNotFound — pool gone, skip

    amm = resp.result.get("amm") or {}
    amt_a = amount_to_float(amm.get("amount"))
    amt_b = amount_to_float(amm.get("amount2"))
    fee_pct = amm.get("trading_fee", 0) / 1000.0
    account = amm.get("account") or amm_entry.get("Account")
    lp_token_raw = (amm.get("lp_token") or {}).get("value")
    try:
        lp_token_value = float(lp_token_raw) if lp_token_raw is not None else None
    except (TypeError, ValueError):
        lp_token_value = None

    # Compute TVL.
    a_usd = amt_a * meta_a["peg_usd"] if meta_a["peg_usd"] is not None else None
    b_usd = amt_b * meta_b["peg_usd"] if meta_b["peg_usd"] is not None else None

    tvl_status = "exact"
    if a_usd is not None and b_usd is not None:
        tvl_usd = a_usd + b_usd
    elif kind in ("xrp_first", "xrp_second"):
        # AMM curves are balanced 50/50 by value at equilibrium, so 2x XRP-side
        # is a fair best-effort TVL when the token has no peg.
        xrp_usd = a_usd if meta_a["currency"] == "XRP" else b_usd
        tvl_usd = (xrp_usd or 0) * 2
        tvl_status = "estimated"
    else:
        tvl_usd = None
        tvl_status = "non_xrp_pair"

    return {
        "pair": pair,
        "amm_account": account,
        "fee_pct": fee_pct,
        "fee_raw": amm.get("trading_fee", 0),
        "amount_a": amt_a, "amount_b": amt_b,
        "asset_a": meta_a, "asset_b": meta_b,
        "tvl_usd": tvl_usd,
        "tvl_status": tvl_status,
        "kind": kind,
        "lp_token_value": lp_token_value,
    }


def _amount_to_asset_spec(amt):
    """Convert an AMMCreate amount field into an AMMInfo Asset spec.
    String drops -> {"currency": "XRP"}; dict -> {"currency", "issuer"}."""
    if isinstance(amt, str):
        return {"currency": "XRP"}
    if isinstance(amt, dict) and amt.get("currency"):
        spec = {"currency": amt["currency"]}
        if amt.get("issuer"):
            spec["issuer"] = amt["issuer"]
        return spec
    return None


def _pair_key(asset, asset2):
    """Order-independent dedup key for an AMM pair."""
    def side(a):
        return (a.get("currency"), a.get("issuer"))
    return tuple(sorted([side(asset), side(asset2)]))


def merge_incremental(index):
    """Append new AMMs from amm_index_incremental.json (live AMMCreate
    captures by xrpl_stream.py) into the bootstrap index, deduped by pair."""
    incremental = load_json(INCREMENTAL_PATH, [])
    if not incremental:
        return index, 0
    seen = {_pair_key(e.get("Asset", {}), e.get("Asset2", {})) for e in index}
    added = 0
    for entry in incremental:
        a = _amount_to_asset_spec(entry.get("asset"))
        b = _amount_to_asset_spec(entry.get("asset2"))
        if not a or not b:
            continue
        key = _pair_key(a, b)
        if key in seen:
            continue
        seen.add(key)
        index.append({
            "Account": None,
            "Asset": a,
            "Asset2": b,
            "_source": "incremental",
            "_tx_hash": entry.get("tx_hash"),
        })
        added += 1
    return index, added


# Module-level counters so consecutive failures across SAVE_EVERY checkpoints
# within a single run can be detected and logged loudly. Reset by a success.
# Persistent cross-run state lives in the heartbeat row in Postgres — when
# THAT can't be written, the absence of a fresh heartbeat IS the prod signal.
_mirror_consec_failures = 0


def _mirror_to_postgres(ranked, state, indexed_count):
    """Push the current ranked snapshot + meta to Postgres so the prod
    Flask web (Render) sees the same data the Mac just wrote to disk.

    2026-10-26 staging-swap fix: every call writes to the scratch
    `amm_ranked_pools_staging` table, never straight to the public
    `amm_ranked_pools` table. The public table only gets touched by
    `swap_amm_ranked_pools_staging()`'s atomic rename, and only when
    `state["finished_at"]` is set -- i.e. a full sweep just completed (or,
    on the early-return "nothing new to do" path, already had completed).
    Previously this upserted straight into `amm_ranked_pools` on every
    checkpoint of a ~2.5h pass, and its own DELETE-stale-rows clause wiped
    every pool not yet re-ranked THIS pass, so live `/pools` undercounted
    (9,645 vs ~30,295) for most of every pass. Writing the same upsert
    logic to staging instead has the identical mid-pass "incomplete" shape,
    but nothing public reads staging, so it's invisible until the swap.

    Silent no-op when DATABASE_URL isn't set; never raises (prod outage on
    Neon must not block local ranking from making progress).

    Tracks consecutive failures: a streak of MIRROR_FAILURE_THRESHOLD (default
    10) trips a loud log line so the operator scanning launchd logs sees it
    without grepping. Prod-side detection rides on heartbeat-row age via
    /health — when mirror writes fail, the heartbeat doesn't update, and
    /health flips to degraded after MIRROR_DEGRADED_AGE_SEC."""
    global _mirror_consec_failures
    threshold = int(os.environ.get("MIRROR_FAILURE_THRESHOLD", "10"))
    try:
        db.replace_amm_ranked_pools_staging(ranked)
        if state.get("finished_at"):
            db.swap_amm_ranked_pools_staging()
        db.write_heartbeat(
            "amm_ranker",
            txns_seen=len(ranked),
            extra={
                "indexed_count": indexed_count,
                "started_at": state.get("started_at"),
                "finished_at": state.get("finished_at"),
                "cursor": state.get("cursor"),
                "errors": state.get("errors"),
                "skipped": state.get("skipped"),
                # GAP-5: own node vs labeled public fallback for the reads
                # behind this snapshot; /pools keys its banner off this.
                "sourcing": _run_sourcing(),
            },
        )
        # Liveness heartbeat for the DESIGNED long pass (2026-12-03).
        #
        # The daily full re-rank runs ~157 min (run_rank_amms.sh passes
        # --reset once amm_ranked.json is older than 20h), while a normal
        # run is a ~0.2 min no-op. Between write_walker_health_start and
        # write_walker_health_end the health row carried NO liveness, so a
        # correct long pass looked identical to a wedged one and read as
        # stale. This rides the existing SAVE_EVERY checkpoint, so it adds
        # one small UPDATE per checkpoint and no new round trip.
        #
        # Keeps the 'run_in_progress' PREFIX: that is the sentinel
        # write_walker_health_start sets and _walker_run_state matches on.
        # Never touches last_success_at / last_run_ok -- the dataset is
        # half-rebuilt mid-pass and must not read as fresh.
        cursor_now = state.get("cursor") or 0
        pct = (100.0 * cursor_now / indexed_count) if indexed_count else 0.0
        db.write_walker_health_progress(
            WALKER_NAME,
            message=(f"run_in_progress cursor={cursor_now}/{indexed_count} "
                     f"pct={pct:.1f} errors={state.get('errors')} "
                     f"skipped={state.get('skipped')}"),
        )
        if _mirror_consec_failures:
            log(f"  postgres mirror recovered after {_mirror_consec_failures} consecutive failure(s)")
        _mirror_consec_failures = 0
    except Exception as e:
        _mirror_consec_failures += 1
        if _mirror_consec_failures >= threshold:
            log(f"  MIRROR_HEALTH degraded — {_mirror_consec_failures} consecutive failures (threshold {threshold}); last error: {e}")
        else:
            log(f"  postgres mirror failed (non-fatal, streak={_mirror_consec_failures}): {e}")


def parse_args():
    args = {"limit": None, "rps": DEFAULT_RPS, "reset": False}
    a = sys.argv[1:]
    while a:
        flag = a.pop(0)
        if flag == "--limit":
            args["limit"] = int(a.pop(0))
        elif flag == "--rps":
            args["rps"] = float(a.pop(0))
        elif flag == "--reset":
            args["reset"] = True
        else:
            log(f"unknown flag: {flag}")
            sys.exit(2)
    return args


def acquire_lock():
    """Non-blocking exclusive flock on LOCK_PATH. Returns the open file
    handle (keep it referenced for the lifetime of the process -- the
    lock releases the instant the fd closes, including on process
    death, so a crashed prior run never leaves a stale lock behind)
    on success, or None if another instance already holds it.

    2026-10-26: added after a manual `rank_amms.py --reset` and
    launchd's own scheduled tick ran concurrently against the same
    checkpoint files and raced each other's tmp-file rename. See the
    LOCK_PATH comment above for the full incident."""
    fh = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN):
            fh.close()
            return None
        raise
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()} {datetime.now(timezone.utc).isoformat()}\n")
    fh.flush()
    return fh


def main():
    lock_fh = acquire_lock()
    if lock_fh is None:
        holder = "?"
        try:
            with open(LOCK_PATH) as f:
                holder = f.read().strip() or "?"
        except OSError:
            pass
        log(f"another rank_amms.py instance already holds {LOCK_PATH} "
            f"(holder: {holder}) -- exiting rather than racing its "
            f"checkpoint writes")
        return 0

    args = parse_args()
    if args["reset"]:
        for p in (RANKED_PATH, STATE_PATH):
            if os.path.exists(p):
                os.remove(p); log(f"removed {p}")

    pegs = load_token_pegs()
    log(f"loaded {len(pegs)} token pegs from {os.path.basename(TOKEN_NAMES_PATH)}")
    verified_brands = load_verified_brands()
    log(f"loaded {len(verified_brands)} TOML-attested brand(s) "
        f"({sum(len(s) for s in verified_brands.values())} issuer(s))")

    index = load_json(INDEX_PATH, None)
    if index is None:
        log(f"FATAL: {INDEX_PATH} not found — run scan_all_amms.py first")
        return 1
    bootstrap_count = len(index)
    index, added = merge_incremental(index)
    if added:
        log(f"merged {added} live-captured AMM(s) from {os.path.basename(INCREMENTAL_PATH)} "
            f"(bootstrap={bootstrap_count}, total={len(index)})")
    if args["limit"]:
        index = index[: args["limit"]]
        log(f"--limit {args['limit']} active · ranking first {len(index)} AMMs")

    state = load_json(STATE_PATH, {
        "cursor": 0, "started_at": None, "finished_at": None,
        "errors": 0, "skipped": 0,
    })
    ranked = load_json(RANKED_PATH, [])

    # 2027-01-01 Charlie fix: resolve the XRP price ONCE per invocation,
    # before a single pool is priced. Previously a $1.44 literal from
    # 2026-05-06 priced every pool in every pass. Abort on failure -- a pass
    # that cannot price XRP must not write USD figures at all.
    try:
        _price = resolve_xrp_price()
    except Exception as e:
        log(f"FATAL xrp price unresolved, refusing to write tvl_usd: {e}")
        return 1
    log(f"xrp price for this pass: ${_price:,.6f} (live, XRP/RLUSD AMM)")

    # 2026-09-21 Charlie fix (item 2): rank_amms writes token_prices at
    # the top of EVERY invocation. Prior state: token_prices.run_once() was
    # called only after a FULL ranker pass completed (line ~513 below), which
    # takes ~24h given ~31K pools at pacing<=1/s — so hourly launchd
    # invocations produced only one token_prices row per day.
    #
    # 2026-12-06 Charlie fix "(b)": that hourly write used whatever ranked
    # pools were ON DISK, i.e. the last COMPLETED pass's reserves — up to a
    # day old — stamped with int(time.time()). It fixed the row CADENCE and
    # hid the staleness: RLUSD sat at one price across 20 consecutive hourly
    # rows (19h) while the pool moved on-ledger. So this call now RE-READS
    # amm_info from our own node for the pools that will actually be priced
    # (~231, about 0.064 req/s against a node already sustaining <=1/s) and
    # derives from those. The 24h full pass still owns ranking/TVL
    # completeness for all ~31K — a different job.
    #
    # Paired with db.write_token_prices skipping rows identical to the
    # token's latest stored row, so an unchanged pool leaves a visible GAP
    # rather than a fake hourly heartbeat.
    try:
        import token_prices as _tp
        w, dust, other, unchanged = _tp.run_once(
            pools=ranked, snapshot_ts=int(time.time()), live_reserves=True,
        )
        log(f"token_prices (invocation-start): written={w} "
            f"unchanged_skipped={unchanged} dust_skipped={dust} "
            f"other_skipped={other}")
    except Exception as e:
        log(f"token_prices (invocation-start): derivation failed (non-fatal): {e}")

    if state.get("finished_at") and state.get("cursor", 0) >= len(index):
        log(f"already finished: {len(ranked)} ranked pools in {RANKED_PATH}")
        log("pass --reset to re-rank")
        _mirror_to_postgres(ranked, state, indexed_count=len(index))
        return 0

    if state["started_at"] is None:
        state["started_at"] = datetime.now(timezone.utc).isoformat()
        log(f"start: {len(index)} AMMs · pacing={args['rps']} rps · "
            f"node=own-node-first ({xrpl_client.LOCAL_NODE}) · "
            f"fallback={xrpl_client.PUBLIC_NODES[0]} (labeled)")
    else:
        log(f"resume: {state['cursor']}/{len(index)} done · {len(ranked)} ranked so far")

    # GAP-5: own node primary, public labeled fallback, one fallback row
    # per pass via the module-level sink (created in __main__).
    client = xrpl_client.get_client(WALKER_NAME, fallback_sink=_sink)
    delay = 1.0 / max(args["rps"], 0.1)
    t_run_start = time.time()
    n_run_start = state["cursor"]

    while state["cursor"] < len(index):
        i = state["cursor"]
        entry = index[i]
        t0 = time.time()
        try:
            row = rank_one(client, entry, pegs, verified_brands)
        except KeyboardInterrupt:
            log("interrupted — saving progress")
            save_json(RANKED_PATH, ranked)
            save_json(STATE_PATH, state)
            return 130
        except Exception as e:
            state["errors"] += 1
            log(f"  unexpected error on {entry.get('Account')}: {e}")
            row = None

        if row is not None:
            ranked.append(row)
        else:
            state["skipped"] += 1

        state["cursor"] += 1

        if state["cursor"] % LOG_EVERY == 0 or state["cursor"] == len(index):
            elapsed = time.time() - t_run_start
            done_run = state["cursor"] - n_run_start
            rate = done_run / elapsed if elapsed > 0 else 0
            eta = (len(index) - state["cursor"]) / rate if rate > 0 else 0
            log(f"progress {state['cursor']}/{len(index)} · "
                f"{rate:.1f}/s · eta {eta/60:.1f}m · "
                f"err={state['errors']} skip={state['skipped']}")

        if state["cursor"] % SAVE_EVERY == 0 or state["cursor"] == len(index):
            save_json(RANKED_PATH, ranked)
            save_json(STATE_PATH, state)
            _mirror_to_postgres(ranked, state, indexed_count=len(index))

        slept = time.time() - t0
        if slept < delay:
            time.sleep(delay - slept)

    # Final sort + finalize
    def sort_key(r):
        # Exact > estimated > non_xrp_pair > error; within group, TVL desc.
        order = {"exact": 0, "estimated": 1, "non_xrp_pair": 2, "error": 3}.get(
            r.get("tvl_status"), 4)
        return (order, -(r.get("tvl_usd") or 0))
    ranked.sort(key=sort_key)

    state["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json(RANKED_PATH, ranked)
    save_json(STATE_PATH, state)
    # Finished-copy promotion (Charlie 2026-10-01, AMM leaf undercount bug):
    # this full pass just completed, so `ranked` is the first guaranteed-
    # complete snapshot since the last one. Promote it atomically — same
    # tmp+os.replace pattern as save_json — to a path only a finished pass
    # ever touches. RANKED_PATH keeps live-filling for /pools etc.
    save_json(RANKED_FINISHED_PATH, ranked)
    save_json(RANKED_FINISHED_META_PATH, {"finished_at": state["finished_at"]})
    log(f"finished copy promoted: {len(ranked)} pools -> {os.path.basename(RANKED_FINISHED_PATH)} "
        f"(as_of {state['finished_at']})")
    _mirror_to_postgres(ranked, state, indexed_count=len(index))
    log(f"done: ranked={len(ranked)} · errors={state['errors']} skipped={state['skipped']} "
        f"· sourcing={_run_sourcing()}"
        + (f" fallback_reason={_sink.reason}" if _sink is not None and _sink.reason else ""))

    # Derive XRP-equivalent token prices from the just-ranked in-memory
    # pool list and upsert to Postgres. Piggybacks here rather than
    # running on a separate launchd plist so the price snapshot is
    # always paired with the pool snapshot it was derived from — no
    # schedule drift, no "which one ran more recently" question.
    # Failures are isolated: a token_prices error never blocks the
    # ranker exit code.
    try:
        import token_prices
        # No live re-read here: `ranked` is the just-read in-memory pool list
        # from the pass that only now finished, so its reserves are already
        # as fresh as a node call would make them.
        written, dust, other, unchanged = token_prices.run_once(
            pools=ranked,
            snapshot_ts=int(time.time()),
        )
        log(f"token_prices: written={written} unchanged_skipped={unchanged} "
            f"dust_skipped={dust} other_skipped={other}")
    except Exception as e:
        log(f"token_prices: derivation failed (non-fatal): {e}")

    return 0


if __name__ == "__main__":
    # Resumable walker: each launchd invocation either completes the full
    # pass or advances the cursor + saves state. main() returning 0 covers
    # both "completed this invocation" and the early-return "already
    # finished" no-op (line 430-433) — both are forward progress from the
    # walker_health reader's perspective. Cursor advance shows in message
    # so partial vs. full-pass is visible without flagging as failure.
    db.write_walker_health_start(WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)
    _sink = xrpl_client.RunFallbackSink()
    ok = False
    message = None
    rc = 1
    try:
        rc = main()
        ok = (rc == 0)
        try:
            st = load_json(STATE_PATH, {})
            message = (
                f"rc={rc} cursor={st.get('cursor')} "
                f"errors={st.get('errors')} skipped={st.get('skipped')} "
                f"finished_at={st.get('finished_at')} "
                f"sourcing={_run_sourcing()}"
                + ("" if _rpc_made_this_run else " (no rpc this pass)")
            )
        except Exception:
            message = f"rc={rc} sourcing={_run_sourcing()}"
    except SystemExit as exc:
        # argparse and other early sys.exit() paths land here; without
        # this branch, message stays None and the walker_health
        # blank-failure guard (added 2026-09-21) raises before we can
        # stamp a failure. Prefer the exit code as the reason.
        message = f"sys.exit({exc.code})"
        ok = (exc.code == 0)
        rc = exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        message = f"exception: {type(exc).__name__}: {exc}"
        raise
    finally:
        # Belt-and-suspenders: the blank-failure guard rejects None or
        # empty; on any code path where we didn't set a message
        # (shouldn't happen after the SystemExit branch above), fall
        # back to a labeled placeholder instead of letting the guard
        # raise on the stamp itself.
        db.write_walker_health_end(
            WALKER_NAME, ok=ok,
            message=message or ("clean_no_message" if ok else "unlabeled_failure"),
        )
    sys.exit(rc)
