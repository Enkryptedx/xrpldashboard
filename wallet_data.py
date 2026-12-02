"""
Wallet detail data layer — feeds /wallet/<address>.

Pulls live data from the XRP Ledger via JSON-RPC, tunnel-first:
  - account_info     → XRP balance, owner-object count, reserve math
  - account_lines    → trustline (held-token) count
  - account_tx       → last ~1000 transactions, paginated

Sourcing (2026-09-09): switched from hardcoded public JsonRpcClient to
SovereignFetcher — tunnel-first with retry-then-cascade to public RPC.
A wallet render fans out across several independent fetches (the main
sequential path, a 3-way escrow/offer/MPT pool, and a per-LP enrichment
pool). SovereignFetcher is not thread-safe, so each concurrent branch
gets its OWN fetcher; the page envelope's `sourcing` is the worse_sourcing()
aggregate across every branch — any single fallback taints the whole page
per the disclosure symmetry rule.

Fallback logging (Charlie ruling 2026-09-09): ONE walker_node_fallback row
per page load, not one per fetcher. A single /wallet render can cascade
across up to 5+ branch fetchers; rather than N rows, each cascading branch
records into a request-scoped _FallbackCollector via the fetcher's
fallback_sink, and fetch_wallet_data flushes exactly one row at the end with
the cascading branches listed in the reason field
("branches=main,escrow,mpt reason=tunnel_http_502"). /lending and the other
single-page callers keep the one-row-per-fetcher default (no sink).

Derives:
  - 30-day daily transaction counts ("pulse" trace)
  - top counterparties by tx count, classified as exchange / amm / peer / issuer
  - layout angles + label positions so the SVG graph in wallet.html can
    be driven entirely from the server-rendered JSON

Address classification uses three sources, in priority order:
  1. named_accounts.json (Ripple escrows + manually-curated entities)
  2. amm_index.json      (every indexed AMM pool account)
  3. fallback            ("peer", with shortened address as label)

Cached per address with a short TTL so repeat hits don't hammer the
public node. Thread-safe — gunicorn runs multi-worker / multi-thread.
"""

import json
import token_label
import os
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from xrpl.models.requests import (
    AccountInfo, AccountLines, AccountTx, AMMInfo, ServerInfo,
    AccountObjects, AccountOffers,
)
from xrpl.models.requests.account_objects import AccountObjectType

import db
import issuer_kind
from check_data import _capability_signals
from sovereign_tunnel_client import (
    SovereignFetcher,
    worse_sourcing,
    SOURCING_SOVEREIGN,
)

XRPL_NODE = os.environ.get("XRPL_NODE", "https://s1.ripple.com:51234")

HERE = os.path.dirname(os.path.abspath(__file__))
NAMED_ACCOUNTS_PATH = os.path.join(HERE, "named_accounts.json")
AMM_INDEX_PATH = os.path.join(HERE, "amm_index.json")
TOKEN_NAMES_PATH = os.path.join(HERE, "token_names.json")

CACHE_TTL = int(os.environ.get("WALLET_CACHE_TTL", "300"))
MAX_TX_PAGES = 5
TX_PAGE_LIMIT = 200
# Adaptive cap for exchange-scale accounts (Charlie ruling 2026-09-21
# Mon PM). Wallets doing >= EXCHANGE_TX_RATE_THRESHOLD_PER_DAY tx/day
# get pages fetched up to HIGH_RATE_MAX_TX_PAGES (or 24h of history,
# whichever comes first). 20k tx max = 100 pages × 200/page. Measured
# cold render on Lenovo 2026-09-21: 8.1s for Bitstamp @ 100 pages, vs
# 2.6s at 5 pages — with 5-min in-process cache the amortized user
# cost is negligible.
EXCHANGE_TX_RATE_THRESHOLD_PER_DAY = 500
HIGH_RATE_MAX_TX_PAGES = 100
# FIX-B (OOM post-mortem 2026-09-24 15:37 ET ruling): the 100-page
# adaptive path materializes up to 20k tx in memory (~60 MB peak). On a
# Render Starter dyno with baseline ~250-350 MB used, escalating a
# concurrent request over this cap is what tips the worker into OOM.
# `_rss_ok_for_wallet_escalation()` gates the escalation on current RSS:
# only allow the 100-page path when we're below the ceiling. Fail-closed
# (no escalation) on any check error — a paranoid /wallet is a safer
# /wallet than one that crashes gunicorn.
WALLET_MEMORY_CEILING_MB = int(os.environ.get("WALLET_MEMORY_CEILING_MB", "350"))
LOOKBACK_DAYS = 30
TOP_N_COUNTERPARTIES = 8
# Of the TOP_N slots, reserve this many for the highest-VALUE counterparties
# that activity ranking alone would drop. See _rank_counterparties.
VALUE_RESERVED_SLOTS = 3

# Ripple Epoch: 2000-01-01 00:00 UTC. Ledger close times are seconds since
# this epoch, not Unix epoch. Convert with: unix_ts = ledger_time + 946684800.
RIPPLE_EPOCH = 946684800

# XRPL reserve math. Live values come from server_info (validated_ledger);
# these constants are only used as a last-resort fallback if the lookup
# fails. Reserves can change via on-chain amendment, so we never want to
# rely on the hardcoded numbers in steady state.
BASE_RESERVE_XRP = 10.0
OWNER_RESERVE_XRP = 0.2

# Whale badge: editorial framing is "appeared in the current /whales view".
# 100K XRP matches the /whales page default tier exactly; 7 days approximates
# the time depth covered by /whales' LIMIT 100 at typical mainnet whale-event
# rates (~10-20/day). Window can drift past LIMIT 100 in quiet periods or
# under-fill it in busy ones; the framing remains "recently active whale".
WHALE_WINDOW_DAYS = 7
WHALE_TIER_DROPS = 100_000 * 1_000_000  # 100,000 XRP

# Token issuance badge cap: keep visual density bounded for the long-tail
# issuer (largest in token_names.json: 62 tokens). Top N inline + "+N more"
# count link to the issuer's /wallet page itself for the full list (the
# section being on that page already, so the "more" is a scroll cue).
TOKEN_ISSUANCE_INLINE_CAP = 10

# Server-info reserve cache: keyed only on the node URL. Reserves only
# change with on-chain amendments (rare), so a 10-minute TTL is safe and
# avoids a server_info round-trip on every wallet render.
_RESERVE_TTL_SECONDS = 600
_reserve_cache_lock = threading.Lock()
_reserve_cache = {}  # node_url -> (fetched_at_unix, (base_xrp, owner_xrp))


def _fetch_server_reserves(fetcher):
    """Pull (base_reserve_xrp, owner_reserve_xrp) from validated server_info.
    Falls back to module constants if the request fails so a transient
    node error never breaks the wallet view."""
    now = time.time()
    with _reserve_cache_lock:
        cached = _reserve_cache.get(XRPL_NODE)
        if cached and now - cached[0] < _RESERVE_TTL_SECONDS:
            return cached[1]
    try:
        info = (_safe_request(fetcher, ServerInfo()) or {}).get("info") or {}
        validated = info.get("validated_ledger") or {}
        base = validated.get("reserve_base_xrp")
        owner = validated.get("reserve_inc_xrp")
        if base is not None and owner is not None:
            pair = (float(base), float(owner))
            with _reserve_cache_lock:
                _reserve_cache[XRPL_NODE] = (now, pair)
            return pair
    except Exception:
        pass
    return (BASE_RESERVE_XRP, OWNER_RESERVE_XRP)

_cache_lock = threading.Lock()
_cache = {}  # (address, lookback_days) -> (fetched_at_unix, data_dict)

# Per-pool metrics cache — shared across wallets, since pool activity is
# wallet-independent. Longer TTL than per-wallet cache because the same hot
# pool will be hit by many wallets.
_POOL_CACHE_TTL = int(os.environ.get("POOL_METRICS_TTL", "600"))
_pool_cache_lock = threading.Lock()
_pool_metrics_cache = {}  # amm_account -> (fetched_at_unix, (volume_xrp, trade_count))


# Deterministic branch order for the flushed fallback reason string, so the
# single row a render emits is stable regardless of which thread finished
# first. Unknown branch names sort last (defensive; shouldn't happen).
_FALLBACK_BRANCH_ORDER = ("main", "lp", "escrow", "offer", "mpt")


class _FallbackCollector:
    """Request-scoped sink for per-branch walker_node_fallback events.

    A single /wallet render fans across several SovereignFetcher instances
    (main sequential path + LP enrichment pool + escrow/offer/MPT pool).
    Pre-2026-09-09 each cascading fetcher wrote its OWN walker_node_fallback
    row, so one render could emit up to 5+ rows. Charlie ruled 2026-09-09:
    ONE row per page load, with the cascading branches listed in the reason.
    Each fetcher records here (via its fallback_sink) instead of writing
    directly; fetch_wallet_data flushes exactly one row at the end.

    Thread-safe: the LP and Phase-2 branches run in ThreadPoolExecutors, so
    record() (through the bound sink) is called concurrently.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._events = []  # list of (branch, reason)

    def sink(self, branch):
        """Return a (walker_name, reason) callable bound to `branch`, shaped
        as a drop-in for db.write_walker_node_fallback so SovereignFetcher
        calls it exactly where it would otherwise write the DB row."""
        def _record(_walker_name, reason):
            with self._lock:
                self._events.append((branch, reason))
        return _record

    def combined_reason(self):
        """Single reason string for the whole render: which branches cascaded
        + the distinct underlying fail reason(s). Branches in fixed order and
        deduped; reasons deduped preserving first-seen order. Returns None
        when no branch cascaded (a fully sovereign render)."""
        with self._lock:
            events = list(self._events)
        if not events:
            return None
        branches = []
        for branch, _ in events:
            if branch not in branches:
                branches.append(branch)
        branches.sort(key=lambda b: (
            _FALLBACK_BRANCH_ORDER.index(b)
            if b in _FALLBACK_BRANCH_ORDER else len(_FALLBACK_BRANCH_ORDER)
        ))
        reasons = []
        for _, reason in events:
            if reason not in reasons:
                reasons.append(reason)
        return "branches={0} reason={1}".format(
            ",".join(branches), "|".join(reasons),
        )

    def flush(self, writer, walker_name):
        """Write at most ONE walker_node_fallback row for the whole render.
        No-op on a sovereign render. Swallows writer errors so fallback
        logging never breaks the page load (same contract as the direct
        SovereignFetcher write path)."""
        reason = self.combined_reason()
        if reason is None:
            return
        try:
            writer(walker_name, reason)
        except Exception:
            pass


def _load_json_safe(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


_NAMED = _load_json_safe(NAMED_ACCOUNTS_PATH) or {}
_TOKENS_RAW = _load_json_safe(TOKEN_NAMES_PATH) or {}
_TOKEN_BY_KEY = {
    (v.get("currency_hex"), v.get("issuer")): v
    for v in _TOKENS_RAW.values()
    if isinstance(v, dict)
}

# AMM index — used both ways: by account (lookup classifying a counterparty)
# and by (Asset, Asset2) pair (for AMMDeposit/AMMWithdraw txs that don't
# carry the AMM account directly). Postgres-first: amm_index.json is
# gitignored, so on Render we read the amm_ranked_pools mirror. File
# fallback only fires when DATABASE_URL is unset (dev / Mac path).
def _load_amm_index():
    # 2026-10-24 (Neon egress): snapshot_ts-gated + file-backed cache, no
    # longer run at import. See db.read_amm_index_entries_cached.
    entries = db.read_amm_index_entries_cached()
    if entries is not None:
        return entries
    return _load_json_safe(AMM_INDEX_PATH) or []


# Lazy lookup maps, rebuilt only when the cached entries object changes
# (i.e. when the ranker's snapshot_ts moves). Access via _amm_by_account()
# / _amm_by_pair(); never at import.
_amm_maps = {"src": None, "by_account": {}, "by_pair": {}}


def _pair_key(asset, asset2):
    """Canonical (Asset, Asset2) → key for AMM lookup."""
    return (
        asset.get("currency"), asset.get("issuer"),
        asset2.get("currency"), asset2.get("issuer"),
    )


def _amm_maps_current():
    entries = _load_amm_index()
    if entries is not _amm_maps["src"]:
        by_account, by_pair = {}, {}
        for _entry in entries or []:
            if isinstance(_entry, dict) and _entry.get("Account"):
                by_account[_entry["Account"]] = _entry
                by_pair[_pair_key(_entry.get("Asset", {}), _entry.get("Asset2", {}))] = _entry["Account"]
        _amm_maps.update(src=entries, by_account=by_account, by_pair=by_pair)
    return _amm_maps


def _amm_by_account():
    return _amm_maps_current()["by_account"]


def _amm_by_pair():
    return _amm_maps_current()["by_pair"]


def _decode_currency_hex(hex_str):
    """Delegates to token_naming.decode_currency — same behavior as
    token_data.py / check_data.py / app.py so /wallet renders match
    /token, /tokens, /whales, /check. Preserves historical return
    shape: string on any input; short-hex or "?" on bad input."""
    from token_naming import decode_currency
    d = decode_currency(hex_str or "")
    if d["kind"] == "decoded":
        return d["display"]
    if d["kind"] == "junk":
        return d["display"]  # short-hex uppercase
    return hex_str or "?"


def _short_currency(currency, issuer=None):
    """Ticker-collision aware. Delegates decode to token_naming; overlays
    the curated collision guard so a wallet holding e.g. "USDT" from a
    non-canonical issuer renders as "USDT (rXXX… — not Tether)"."""
    from token_naming import resolve_display
    if not currency or currency == "XRP":
        return "XRP"
    meta = _TOKEN_BY_KEY.get((currency, issuer)) if issuer else None
    r = resolve_display(currency, issuer)
    if meta and meta.get("currency_display") and not r["collision"]:
        # SHORT TAG (2026-11-22). This built its own display and never
        # consulted the chokepoint, so a wallet row rendered an untiered
        # name BARE -- indistinguishable from a reviewed one. Wallet is a
        # list context, so the tag, not the sentence.
        return token_label.display_labelled(meta, short=True)
    return r["display"]


def _amm_pair_label(asset, asset2):
    a = _short_currency(asset.get("currency"), asset.get("issuer"))
    b = _short_currency(asset2.get("currency"), asset2.get("issuer"))
    return f"{a}/{b}"


def _classify_address(address):
    """Return (type, display_name) where type ∈ exchange|amm|peer|issuer."""
    if address in _NAMED:
        entry = _NAMED[address]
        category = entry.get("category", "")
        if category in ("exchange", "ripple", "foundation", "service", "issuer_known"):
            ntype = "exchange" if category != "issuer_known" else "issuer"
            return ntype, entry.get("name", address)
        return "peer", entry.get("name", address)
    if address in _amm_by_account():
        amm = _amm_by_account()[address]
        pair = _amm_pair_label(amm.get("Asset", {}), amm.get("Asset2", {}))
        return "amm", f"AMM · {pair}"
    return "peer", None


def _self_info(address):
    """Identity metadata for the focal wallet — name, category, and the
    public attestation URL (e.g. xrp-ledger.toml). Surfaced in the WALLET
    card as a verified badge so users can tell a curated/disclosed entity
    apart from an arbitrary address. Returns all-None for unknown wallets.

    Charlie ruling 2026-09-21 Mon PM (address-label agreement): if the
    file-based named_accounts doesn't have this address, fall back to
    the PG account_labels table so the /wallet header shows the same
    label /whales does. Curator paste-ins from xrpscan and derived
    AMM/MPT labels live in PG only. Fail silently if PG is unreachable
    — the wallet page still renders with all-None labels.

    Charlie ruling 2026-09-21 Mon PM (✓ semantics fix): `verified_via`
    is the URL of OUR OWN two-way TOML verification — the curator
    fetched the domain's xrp-ledger.toml, confirmed it lists this
    address, saved the URL. PG account_labels rows (source=xrpscan)
    inherit XRPScan's `extra.verified=true` claim but we did NOT
    perform the two-way check ourselves, so `verified_via` MUST be
    None for those. A separate `claimed_domain` field carries the
    xrpscan-reported domain so the template can render it as a
    third-party claim ("XRPScan says: unionchain.ai") without implying
    we verified anything. 1,174 xrpscan rows were false-positive-✓
    under the old rule; this fix removes every one."""
    entry = _NAMED.get(address)
    if not entry:
        try:
            if db.pg_available():
                pg_labels = db.read_account_labels([address]) or {}
                pg_entry = pg_labels.get(address)
                if pg_entry and pg_entry.get("name"):
                    return {
                        "name": pg_entry.get("name"),
                        "category": pg_entry.get("category"),
                        # PG rows never carry OUR verification — leave
                        # verified_via None so the ✓ tick doesn't fire.
                        "verified_via": None,
                        "claimed_domain": (pg_entry.get("extra") or {}).get("domain"),
                        "_source": pg_entry.get("source"),
                    }
        except Exception:
            pass
        return {"name": None, "category": None, "verified_via": None, "claimed_domain": None}
    return {
        "name": entry.get("name"),
        "category": entry.get("category"),
        "verified_via": entry.get("verified_via"),
        "claimed_domain": None,
    }


def _wallet_badge(address):
    """Same address_badge() /whales uses — name + address_tier + tier
    display + OFAC + attested domain. Returns None on error so template
    can degrade gracefully. Charlie ruling 2026-09-21: /whales, /wallet,
    /check must agree on label + tier + source for the same address."""
    try:
        from check_data import address_badge
        # Best-effort tier_lookup enrichment — pull PG account_labels
        # into the badge scope so PG-labeled accounts (Binance et al.)
        # render with the same badge shape as /whales.
        named = dict(_NAMED)
        try:
            if db.pg_available():
                pg_labels = db.read_account_labels([address]) or {}
                pg_entry = pg_labels.get(address)
                if pg_entry and address not in named:
                    named[address] = {
                        "name": pg_entry.get("name"),
                        "category": pg_entry.get("category"),
                        "_source": pg_entry.get("source"),
                        "_extra": pg_entry.get("extra"),
                    }
        except Exception:
            pass
        return address_badge(address, named_accounts=named)
    except Exception:
        return None


def _rwa_family_attribution(address):
    """Return the RWA family attribution for `address` — the family this
    account is attributed to, plus the family's attestation_level +
    citation. None if the address has no attribution.

    Charlie ruling 2026-09-22 Tue PM (page and wallet must agree): when
    /rwa marks a family as 'labeled', the wallet page for that family's
    issuer accounts must show the same story. Otherwise a reader clicks
    "verified" on /wallet after seeing "labeled" on /rwa and gets a
    contradiction.

    Two-step lookup:
      1. Is `address` the amm_account of an attributed pool? (rare —
         the pool addresses are usually curated).
      2. Is `address` the issuer of asset_a or asset_b of any attributed
         pool? (common — mTBILL / TBILL / OpenEden issuers).

    Returns dict:
      {family_slug, family_name, attestation_level,
       attestation_citation, attestation_verified_at}
    or None.
    """
    if not db.pg_available():
        return None
    try:
        with db.pg_connect() as conn:
            with conn.cursor() as cur:
                # Fast path: direct pool_address hit.
                cur.execute(
                    """
                    SELECT f.family_slug, f.family_name,
                           f.attestation_level, f.attestation_citation,
                           f.attestation_verified_at
                      FROM rwa_pool_attribution a
                      JOIN rwa_family f ON f.family_slug = a.family_slug
                     WHERE a.pool_address = %s
                     LIMIT 1
                    """,
                    (address,),
                )
                row = cur.fetchone()
                if row:
                    return {
                        "family_slug": row[0],
                        "family_name": row[1],
                        "attestation_level": row[2],
                        "attestation_citation": row[3],
                        "attestation_verified_at": (
                            row[4].strftime("%Y-%m-%d") if row[4] else None
                        ),
                    }
                # Chain path: address is an asset issuer of an attributed pool.
                cur.execute(
                    """
                    SELECT DISTINCT f.family_slug, f.family_name,
                           f.attestation_level, f.attestation_citation,
                           f.attestation_verified_at
                      FROM amm_ranked_pools p
                      JOIN rwa_pool_attribution a ON a.pool_address = p.amm_account
                      JOIN rwa_family f ON f.family_slug = a.family_slug
                     WHERE p.asset_a->>'issuer' = %s
                        OR p.asset_b->>'issuer' = %s
                     LIMIT 1
                    """,
                    (address, address),
                )
                row = cur.fetchone()
                if row:
                    return {
                        "family_slug": row[0],
                        "family_name": row[1],
                        "attestation_level": row[2],
                        "attestation_citation": row[3],
                        "attestation_verified_at": (
                            row[4].strftime("%Y-%m-%d") if row[4] else None
                        ),
                    }
    except Exception:
        return None
    return None


def _amm_pair_label_from_info(amm):
    """Build a pair label like "XRP/RLUSD" from an amm_info response's
    `amm` dict (whose `amount`/`amount2` may be XRP-drops strings or
    {currency, issuer, value} dicts). Returns None if neither side
    decodes."""
    amount = amm.get("amount")
    amount2 = amm.get("amount2")
    if _amount_xrp(amount) is not None:
        iou = _amount_iou(amount2)
        return f"XRP/{_short_currency(iou[0], iou[1])}" if iou else None
    if _amount_xrp(amount2) is not None:
        iou = _amount_iou(amount)
        return f"XRP/{_short_currency(iou[0], iou[1])}" if iou else None
    iou_a = _amount_iou(amount)
    iou_b = _amount_iou(amount2)
    if iou_a and iou_b:
        return f"{_short_currency(iou_a[0], iou_a[1])}/{_short_currency(iou_b[0], iou_b[1])}"
    return None


def _amm_asset_spec(side):
    """Normalise one AMM side to {is_xrp, currency, issuer}.

    Handles BOTH shapes the two sources use:
      * amm_info `amount`/`amount2` -- a drops STRING for XRP, or an
        {currency, issuer, value} dict for an IOU
      * the local index / AMM object `Asset`/`Asset2` -- {currency: "XRP"}
        or {currency, issuer}, with no value

    Returns None if the side cannot be read at all.
    """
    if isinstance(side, str):          # drops string => the XRP side
        return {"is_xrp": True, "currency": "XRP", "issuer": None}
    if isinstance(side, dict):
        cur = side.get("currency")
        if not cur:
            return None
        if cur == "XRP" and not side.get("issuer"):
            return {"is_xrp": True, "currency": "XRP", "issuer": None}
        return {"is_xrp": False, "currency": cur, "issuer": side.get("issuer")}
    return None


def _amm_ordered_assets(side_a, side_b):
    """The pool's two assets IN THE POOL'S OWN ORDER, or None.

    ORDER MATTERS AND IS NOT NEGOTIABLE (Charlie, 2026-12-02). The old code
    took holdings_token[0] -- the LARGEST holding -- which on a token/token
    pool silently discarded the other side and could render
    USD.Bitstamp/RLUSD as RLUSD/USD.Bitstamp depending on which reserve
    happened to be bigger that minute. Asset/Asset2 (or amount/amount2) is
    the pool's own declared order and never moves.
    """
    a = _amm_asset_spec(side_a)
    b = _amm_asset_spec(side_b)
    if not a or not b:
        return None
    return [a, b]


def _special_account_self_info(fetcher, account_data, address):
    """Detect whether `address` is a special pseudo-account using its
    AccountRoot's stored ledger fields. Per XRPL spec:
      - AMMID present  → AMM pseudo-account (XLS-30)
      - VaultID present → Single Asset Vault pseudo-account (XLS-65)
    Both fields are set at account creation and immutable, so presence
    alone is definitive — no flag-combo heuristics needed.

    Returns (is_amm, is_vault, amm_pair). For AMM accounts the pair
    label resolves via the local AMM index fast-path, falling back to
    an `amm_info` RPC when the address isn't in the index (which is
    always the case on Render, where amm_index.json is gitignored)."""
    is_amm = bool(account_data.get("AMMID"))
    is_vault = bool(account_data.get("VaultID"))
    amm_pair = None
    amm_assets = None
    if is_amm:
        cached = _amm_by_account().get(address)
        if cached:
            amm_pair = _amm_pair_label(cached.get("Asset", {}), cached.get("Asset2", {}))
            amm_assets = _amm_ordered_assets(
                cached.get("Asset"), cached.get("Asset2"))
        else:
            resp = _safe_request(fetcher, AMMInfo(amm_account=address))
            if resp:
                amm = resp.get("amm") or {}
                amm_pair = _amm_pair_label_from_info(amm)
                amm_assets = _amm_ordered_assets(
                    amm.get("amount"), amm.get("amount2"))
    return is_amm, is_vault, amm_pair, amm_assets


def _compute_pool_flow(txs, amm_account):
    """Walk already-fetched account_tx for an AMM and aggregate the signed
    XRP balance change on its AccountRoot across recent swaps.

    Only Payment / OfferCreate transactions count as swaps — AMMDeposit /
    AMMWithdraw / AMMVote etc. also move the pool's XRP balance but they're
    liquidity events, not trades, so they're excluded so flow numbers
    match how other sites count "volume."

    Returns (xrp_in_drops, xrp_out_drops, swap_count, last_swap_unix,
             span_s, swaps, xrp_in_24h_drops, xrp_out_24h_drops,
             swap_count_24h):
      - xrp_in_drops / xrp_out_drops / swap_count: full sample totals.
      - last_swap_unix: ledger time of the most recent swap.
      - span_s: seconds between first and last swap in the sample.
      - swaps: ordered list of {t, dir, size} dicts. Used by the Exact
               reactor mode to replay real swap timing 1:1.
      - xrp_in_24h_drops / xrp_out_24h_drops / swap_count_24h: same as
        above but filtered to the last 86400 seconds of wall-clock. If
        the sample doesn't reach back 24h, these are undercounts.

    No new XRPL calls — reuses the txs the wallet pipeline already fetched.
    """
    xrp_in = 0
    xrp_out = 0
    count = 0
    last_unix = None
    earliest_unix = None
    raw_events = []
    for t in txs:
        inner = _tx_envelope(t)
        if inner.get("TransactionType") not in ("Payment", "OfferCreate"):
            continue
        ts = _ripple_to_unix(inner.get("date"))
        meta = t.get("meta") or t.get("metaData") or {}
        for node in meta.get("AffectedNodes", []) or []:
            mod = node.get("ModifiedNode") or {}
            if mod.get("LedgerEntryType") != "AccountRoot":
                continue
            ff = mod.get("FinalFields") or {}
            if ff.get("Account") != amm_account:
                continue
            pf = mod.get("PreviousFields") or {}
            prev_bal = pf.get("Balance")
            new_bal = ff.get("Balance")
            if not isinstance(prev_bal, str) or not isinstance(new_bal, str):
                continue
            try:
                delta = int(new_bal) - int(prev_bal)
            except ValueError:
                continue
            if delta > 0:
                xrp_in += delta
                raw_events.append((ts, "in", delta))
            elif delta < 0:
                xrp_out += -delta
                raw_events.append((ts, "out", -delta))
            else:
                break
            count += 1
            if ts:
                if last_unix is None or ts > last_unix:
                    last_unix = ts
                if earliest_unix is None or ts < earliest_unix:
                    earliest_unix = ts
            break
    span = (last_unix - earliest_unix) if (last_unix and earliest_unix) else 0
    if earliest_unix is not None:
        swaps = [
            {
                "t": (ts - earliest_unix) if ts else 0,
                "dir": d,
                "size": s,
            }
            for ts, d, s in sorted(raw_events, key=lambda r: r[0] or 0)
        ]
    else:
        swaps = []

    # 24h aggregates — wall-clock window. Undercounted if the sample
    # doesn't reach back that far.
    cutoff = int(time.time()) - 86400
    xrp_in_24h = 0
    xrp_out_24h = 0
    count_24h = 0
    for ts, d, s in raw_events:
        if not ts or ts < cutoff:
            continue
        if d == "in":
            xrp_in_24h += s
        else:
            xrp_out_24h += s
        count_24h += 1

    return (
        xrp_in, xrp_out, count, last_unix, span, swaps,
        xrp_in_24h, xrp_out_24h, count_24h,
    )


def _ripple_to_unix(rt):
    if rt is None:
        return None
    try:
        return int(rt) + RIPPLE_EPOCH
    except (TypeError, ValueError):
        return None


def _short_addr(addr):
    if not addr:
        return None
    return f"{addr[:6]}…{addr[-4:]}" if len(addr) > 14 else addr


def _age_str(unix_ts):
    if not unix_ts:
        return "—"
    secs = max(0, int(time.time() - unix_ts))
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"~{secs // 60}m ago"
    if secs < 86400:
        return f"~{secs // 3600}h ago"
    days = secs // 86400
    if days < 30:
        return f"{days}d ago"
    if days < 365:
        return f"{days // 30}mo ago"
    return f"{days // 365}y ago"


def _label_pos(ang):
    """Position a label outside a node at the given angle.
    Returns (label_dy, label_dx, anchor). label_dx may be None (= no offset)."""
    a = ang % 360
    if a > 180:
        a -= 360
    if -100 < a < -80:
        return -22, None, "middle"
    if -80 <= a < -10:
        return -14, 14, "start"
    if -10 <= a < 10:
        return 4, 20, "start"
    if 10 <= a < 80:
        return 20, 14, "start"
    if 80 <= a <= 100:
        return 22, None, "middle"
    if 100 < a <= 170:
        return 20, -14, "end"
    if 170 < a or a <= -170:
        return 4, -20, "end"
    return -14, -14, "end"


def _safe_request(fetcher, request):
    """Run an xrpl-py request model through a SovereignFetcher.

    SovereignFetcher speaks raw JSON-RPC (method + params), whereas the
    /wallet helpers are written against xrpl-py typed request models. This
    thin adapter serializes the model to (method, params) — preserving
    api_version:2 so response shapes (delivered_amount, tx_json, DeliverMax)
    are identical to the old JsonRpcClient path — and returns the result
    dict, or None on error / total failure. Never raises."""
    try:
        payload = request.to_dict()
        method = payload.pop("method")
        result = fetcher.call(method, payload)
        if result is None:
            return None
        if isinstance(result, dict) and "error" in result:
            return None
        return result
    except Exception:
        return None


def _fetch_account_info(fetcher, address):
    # signer_lists=True piggybacks multi-sig detection for the /wallet
    # capability block on the same RPC — no extra round-trip.
    return _safe_request(fetcher, AccountInfo(
        account=address, ledger_index="validated", signer_lists=True,
    ))


def _fetch_account_lines(fetcher, address):
    result = _safe_request(fetcher, AccountLines(account=address, ledger_index="validated"))
    return (result or {}).get("lines", []) if result else []


def _build_holdings(lines):
    """Convert raw account_lines into render-ready holdings.

    Each line: {account: issuer, currency: code, balance: str, ...}
    LP tokens: 40-char hex starting with "03" — these represent AMM pool
    shares and we tag them is_lp=True so the template can split them out.
    """
    out = []
    for ln in lines:
        try:
            bal = float(ln.get("balance") or 0)
        except (TypeError, ValueError):
            bal = 0.0
        # Skip dust + negative-balance trustlines (we owe the issuer).
        if abs(bal) < 1e-8:
            continue
        currency = ln.get("currency") or ""
        issuer = ln.get("account") or ""
        is_lp = len(currency) == 40 and currency.startswith("03")

        meta = _TOKEN_BY_KEY.get((currency, issuer)) or {}
        labeled = bool(meta)
        category = meta.get("category") if meta else None

        if is_lp:
            amm = _amm_by_account().get(issuer)
            if amm:
                pair = _amm_pair_label(amm.get("Asset", {}), amm.get("Asset2", {}))
                display = f"LP · {pair}"
            else:
                display = "LP token"
            category = category or "lp"
        elif labeled:
            # SHORT TAG (2026-11-22): same bare-render gap as above.
            display = (token_label.display_labelled(meta, short=True)
                       or currency)
        else:
            display = _decode_currency_hex(currency) or currency[:8] + "…"

        out.append({
            "display": display,
            "currency_raw": currency,
            "issuer": issuer,
            "issuer_short": _short_addr(issuer),
            "balance": bal,
            "category": category,
            "labeled": labeled,
            "is_lp": is_lp,
        })
    # Sort: labeled non-LP first, then unlabeled non-LP, then LP — each by balance desc.
    def _sort_key(h):
        if h["is_lp"]:
            tier = 2
        elif h["labeled"]:
            tier = 0
        else:
            tier = 1
        return (tier, -abs(h["balance"]))
    out.sort(key=_sort_key)
    return out


def _amount_xrp(amount):
    """Return XRP value if `amount` is the XRP side of an AMM pool, else None.
    XRPL encodes XRP as a drops string and IOUs as an {currency,issuer,value} object."""
    if isinstance(amount, str):
        try:
            return int(amount) / 1_000_000
        except ValueError:
            return None
    return None


def _amount_iou(amount):
    """Return (currency, issuer, value_float) if amount is an IOU, else None."""
    if isinstance(amount, dict):
        try:
            v = float(amount.get("value") or 0)
        except (TypeError, ValueError):
            v = 0.0
        return (amount.get("currency"), amount.get("issuer"), v)
    return None


def _pool_24h_metrics(fetcher, amm_account):
    """Estimate the pool's 24h XRP throughput by summing |Balance deltas|
    on the AMM AccountRoot across recent Payment txs. The trading_fee skim
    happens per-swap, so volume × fee_pct ≈ pool fees earned in the window.

    Returns: (volume_xrp_24h, trade_count_24h). 0/0 if the pool isn't XRP-paired
    (we can't price token-token volume in XRP without a quote feed).

    Cached per-pool with a 10-minute TTL (shared across wallets) since pool
    activity is wallet-independent and the same hot pool gets hit by many users."""
    now = time.time()
    with _pool_cache_lock:
        cached = _pool_metrics_cache.get(amm_account)
        if cached and (now - cached[0]) < _POOL_CACHE_TTL:
            return cached[1]
    cutoff = int(time.time()) - 86400
    volume_drops = 0
    count = 0
    marker = None
    # Paginate up to 5×400 = 2000 txs; that covers very busy pools while
    # bounding worst-case latency. We break early once we walk past the cutoff.
    done = False
    for _ in range(5):
        if done:
            break
        kwargs = {"account": amm_account, "limit": 400, "forward": False}
        if marker is not None:
            kwargs["marker"] = marker
        result = _safe_request(fetcher, AccountTx(**kwargs))
        if not result:
            break
        txs = result.get("transactions", []) or []
        for t in txs:
            inner = _tx_envelope(t)
            if inner.get("TransactionType") not in ("Payment", "OfferCreate"):
                continue
            unix_ts = _ripple_to_unix(inner.get("date"))
            if unix_ts is None or unix_ts < cutoff:
                # AccountTx returns newest-first; stop scanning past the window.
                done = True
                break
            meta = t.get("meta") or t.get("metaData") or {}
            for node in meta.get("AffectedNodes", []) or []:
                mod = node.get("ModifiedNode") or {}
                if mod.get("LedgerEntryType") != "AccountRoot":
                    continue
                ff = mod.get("FinalFields") or {}
                if ff.get("Account") != amm_account:
                    continue
                pf = mod.get("PreviousFields") or {}
                prev_bal = pf.get("Balance")
                new_bal = ff.get("Balance")
                if not isinstance(prev_bal, str) or not isinstance(new_bal, str):
                    continue
                try:
                    delta = abs(int(new_bal) - int(prev_bal))
                except ValueError:
                    continue
                volume_drops += delta
                count += 1
                break
        marker = result.get("marker")
        if not marker:
            break
    metrics = (volume_drops / 1_000_000, count)
    with _pool_cache_lock:
        _pool_metrics_cache[amm_account] = (now, metrics)
    return metrics


def _enrich_one_lp(h, fallback_sink=None):
    """Worker for the parallel LP enrichment pool. Each call uses its OWN
    SovereignFetcher — SovereignFetcher is not thread-safe (mutable
    .sourcing + sticky fallback), so one-per-worker is required. Returns
    (result_or_None, sourcing) so the caller can worse_sourcing()-fold every
    LP branch into the page envelope even when a branch yields no position
    (a fallback still counts: the AMMInfo/AccountTx calls hit public).

    fallback_sink routes any cascade into the render's shared
    _FallbackCollector (all LP workers share the "lp" branch label) so the
    page emits a single walker_node_fallback row."""
    fetcher = SovereignFetcher(
        public_url=XRPL_NODE, walker_name="wallet_data",
        fallback_sink=fallback_sink,
    )
    amm_account = h["issuer"]
    my_lp = abs(h["balance"])
    result = _safe_request(fetcher, AMMInfo(amm_account=amm_account))
    if not result:
        return None, fetcher.sourcing
    amm = result.get("amm") or {}
    amount = amm.get("amount")
    amount2 = amm.get("amount2")
    lp_token = amm.get("lp_token") or {}
    try:
        total_lp = float(lp_token.get("value") or 0)
    except (TypeError, ValueError):
        total_lp = 0.0
    if total_lp <= 0 or my_lp <= 0:
        return None, fetcher.sourcing
    share = my_lp / total_lp
    xrp_total = _amount_xrp(amount)
    iou_side = _amount_iou(amount2)
    if xrp_total is None:
        xrp_total = _amount_xrp(amount2)
        iou_side = _amount_iou(amount)
    if xrp_total is None:
        iou_a = _amount_iou(amount)
        iou_b = _amount_iou(amount2)
        if not iou_a or not iou_b:
            return None, fetcher.sourcing
        pair = f"{_short_currency(iou_a[0], iou_a[1])}/{_short_currency(iou_b[0], iou_b[1])}"
        paired_token = pair
        my_xrp = None
        total_xrp = None
    else:
        paired_token = _short_currency(iou_side[0], iou_side[1]) if iou_side else "?"
        pair = f"XRP/{paired_token}"
        my_xrp = share * xrp_total
        total_xrp = xrp_total
    try:
        fee_bps = int(amm.get("trading_fee") or 0)
    except (TypeError, ValueError):
        fee_bps = 0
    fee_pct = fee_bps / 1000.0
    if my_xrp is not None:
        pool_24h_vol_xrp, pool_24h_trades = _pool_24h_metrics(fetcher, amm_account)
        pool_24h_fees_xrp = pool_24h_vol_xrp * (fee_pct / 100.0)
        my_24h_fees_xrp = pool_24h_fees_xrp * share
        est_apr_pct = (my_24h_fees_xrp * 365 / my_xrp * 100) if my_xrp > 0 else 0.0
    else:
        pool_24h_vol_xrp = None
        pool_24h_trades = 0
        pool_24h_fees_xrp = None
        my_24h_fees_xrp = None
        est_apr_pct = None
    return {
        "amm_account": amm_account,
        "pair": pair,
        "paired_token": paired_token,
        "fee_pct": fee_pct,
        "my_lp": my_lp,
        "total_lp": total_lp,
        "my_share_pct": share * 100,
        "my_xrp": my_xrp,
        "total_xrp": total_xrp,
        "pool_24h_volume_xrp": pool_24h_vol_xrp,
        "pool_24h_trades": pool_24h_trades,
        "pool_24h_fees_xrp": pool_24h_fees_xrp,
        "my_24h_fees_xrp": my_24h_fees_xrp,
        "est_apr_pct": est_apr_pct,
    }, fetcher.sourcing


def _enrich_lp_holdings(holdings_lp, fallback_sink=None):
    """Fan out per-LP enrichment over a small thread pool. Each LP requires
    one AMMInfo call + (for XRP-paired pools) up to 5 paginated AccountTx calls
    to compute 24h volume, so total wall-clock for 4 LPs collapses from ~45s
    sequential to ~12s with workers=4.

    Returns (enriched_list, aggregated_sourcing): each worker runs its own
    SovereignFetcher and reports its sourcing, folded worse_sourcing() so a
    fallback on ANY LP branch surfaces on the page envelope. fallback_sink is
    the render's shared collector sink for the "lp" branch — passed to every
    worker so all LP cascades fold into the one row the page emits."""
    if not holdings_lp:
        return [], SOURCING_SOVEREIGN
    enriched = []
    agg_sourcing = SOURCING_SOVEREIGN
    max_workers = min(8, max(1, len(holdings_lp)))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for r, src in ex.map(lambda h: _enrich_one_lp(h, fallback_sink), holdings_lp):
            agg_sourcing = worse_sourcing(agg_sourcing, src)
            if r is not None:
                enriched.append(r)
    enriched.sort(key=lambda x: -(x["my_xrp"] if x["my_xrp"] is not None else -1))
    return enriched, agg_sourcing


def _current_rss_mb() -> float | None:
    """Return the process's peak RSS in MB, or None if unavailable.

    `resource.getrusage.ru_maxrss` is in KB on Linux and bytes on macOS.
    Render runs Linux; we treat the value as KB. On macOS dev boxes it
    misreports (returns bytes); the guard fail-closes rather than fail-
    opens, so a wrong scale on dev disables the escalation locally —
    surfaces as a slower /wallet dev experience, not a crash. Acceptable.
    """
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return None


def _rss_ok_for_wallet_escalation() -> bool:
    """FIX-B guard: return True iff we're safely below the memory ceiling.
    Fail-closed — an unknown RSS returns False so the /wallet route
    stays at MAX_TX_PAGES rather than risking an OOM."""
    rss_mb = _current_rss_mb()
    if rss_mb is None:
        return False
    return rss_mb < WALLET_MEMORY_CEILING_MB


def _fetch_account_tx(fetcher, address, max_pages=MAX_TX_PAGES):
    """Paginated fetch of recent txs. Returns list of tx envelopes.

    Adaptive cap (Charlie ruling 2026-09-21 Mon PM): busy wallets get
    more pages so the label doesn't lie for exchange-scale accounts.
    After the first page we peek at the tx-rate; if the estimated
    daily rate exceeds `EXCHANGE_TX_RATE_THRESHOLD_PER_DAY`, we allow
    up to `HIGH_RATE_MAX_TX_PAGES` pages (20k tx) or 24h of history,
    whichever comes first. Quiet wallets still stop at 1 page as
    early as page 2 has no marker. Median cost measured on Lenovo
    2026-09-21: 5→100 pages on Bitstamp = 2.6s → 8.1s cold render;
    quiet wallets unchanged (~0.6s).
    """
    txs = []
    marker = None
    # Only allow adaptive expansion when the caller passed the default
    # MAX_TX_PAGES; specialized callers (AMM/vault pinned to 1 page)
    # keep their pinned cap. This prevents the exchange-scale branch
    # from stalling AMM renders on a 20k-tx page walk.
    allow_adaptive = (max_pages == MAX_TX_PAGES)
    hard_cap = max_pages
    now_ripple = int(time.time()) - RIPPLE_EPOCH
    for page_idx in range(HIGH_RATE_MAX_TX_PAGES):
        if page_idx >= hard_cap:
            break
        kwargs = {"account": address, "limit": TX_PAGE_LIMIT, "forward": False}
        if marker is not None:
            kwargs["marker"] = marker
        result = _safe_request(fetcher, AccountTx(**kwargs))
        if not result:
            break
        page_txs = result.get("transactions", []) or []
        txs.extend(page_txs)
        marker = result.get("marker")
        if not marker:
            break
        # After page 1, re-decide the hard cap based on rate.
        if page_idx == 0 and page_txs and allow_adaptive:
            rate_per_day = _estimated_tx_rate_per_day(page_txs)
            if rate_per_day is not None and rate_per_day >= EXCHANGE_TX_RATE_THRESHOLD_PER_DAY:
                # FIX-B (2026-09-24): only escalate to 100-page mode if
                # the process has memory headroom. If RSS is already high,
                # this request stays at MAX_TX_PAGES (5 pages = 1000 tx).
                # The label truthfully reads "last 1,000 account_tx
                # entries" for this render; a low-RAM render is better
                # than a worker OOM that dies mid-response.
                if _rss_ok_for_wallet_escalation():
                    hard_cap = HIGH_RATE_MAX_TX_PAGES
        # 24h coverage stop: if the oldest tx we've fetched is already
        # > 24h old, we have full daily coverage — no need to page.
        oldest = _oldest_ripple_ts(txs)
        if oldest is not None and (now_ripple - oldest) > 86400:
            break
    return txs


def _estimated_tx_rate_per_day(page_txs):
    """From a single page, estimate the tx-rate/day of the wallet.
    Returns None if we can't determine (no timestamps)."""
    if not page_txs or len(page_txs) < 2:
        return None
    oldest = None
    newest = None
    for tx in page_txs:
        inner = tx.get("tx") or tx.get("tx_json") or {}
        u = _ripple_to_unix(inner.get("date"))
        if u is None:
            continue
        if oldest is None or u < oldest:
            oldest = u
        if newest is None or u > newest:
            newest = u
    if oldest is None or newest is None or newest == oldest:
        return None
    span_days = (newest - oldest) / 86400.0
    if span_days <= 0:
        return None
    return len(page_txs) / span_days


def _oldest_ripple_ts(txs):
    oldest = None
    for tx in txs:
        inner = tx.get("tx") or tx.get("tx_json") or {}
        d = inner.get("date")
        if d is None:
            continue
        if oldest is None or int(d) < oldest:
            oldest = int(d)
    return oldest


def _tx_envelope(tx):
    """account_tx returns {tx: {...}, meta: {...}, validated: bool}.
    Some node versions use tx_json instead. Return the inner tx dict."""
    return tx.get("tx") or tx.get("tx_json") or {}


def _tx_amount(tx):
    """Return the actual amount that landed for a Payment, preferring the
    delivered_amount from meta (the source of truth post-amendment), then
    falling back to DeliverMax (newer rippled API_VERSION 2+) or Amount
    (older).  Without this, token payments on newer nodes look like None
    because the inner tx dict has DeliverMax instead of Amount.
    """
    meta = tx.get("meta") or tx.get("metaData") or {}
    delivered = meta.get("delivered_amount") if isinstance(meta, dict) else None
    if delivered is not None:
        return delivered
    inner = _tx_envelope(tx)
    return inner.get("Amount") or inner.get("DeliverMax")


def _tx_counterparty(tx, owner_address):
    """Return (counterparty_address, kind) for the tx, or None to skip."""
    inner = _tx_envelope(tx)
    tx_type = inner.get("TransactionType")

    if tx_type == "Payment":
        from_a = inner.get("Account")
        to_a = inner.get("Destination")
        if from_a == owner_address and to_a:
            return (to_a, "payment_out")
        if to_a == owner_address and from_a:
            return (from_a, "payment_in")
        return None

    if tx_type in ("AMMDeposit", "AMMWithdraw", "AMMVote", "AMMBid"):
        a = inner.get("Asset", {}) or {}
        a2 = inner.get("Asset2", {}) or {}
        acct = _amm_by_pair().get(_pair_key(a, a2))
        if acct:
            return (acct, "amm_op")
        return None

    if tx_type == "TrustSet":
        inner_acct = inner.get("Account")
        limit_amt = inner.get("LimitAmount", {}) or {}
        issuer = limit_amt.get("issuer") if isinstance(limit_amt, dict) else None
        # Two directions:
        #   - we set a trustline to an issuer → counterparty is the issuer
        #   - someone sets a trustline to us (we are the issuer) → counterparty is them
        if inner_acct == owner_address and issuer:
            return (issuer, "trustset")
        if issuer == owner_address and inner_acct:
            return (inner_acct, "trustset_inbound")
        return None

    return None


def _tx_actual_span_seconds(txs) -> int | None:
    """Return the real span in seconds between the oldest fetched tx
    and now — the raw quantity that drives both the pulse chart span
    and the human-readable label. None if no timestamps found."""
    if not txs:
        return None
    oldest_unix = None
    for tx in txs:
        inner = tx.get("tx") or tx.get("tx_json") or {}
        u = _ripple_to_unix(inner.get("date"))
        if u is None:
            continue
        if oldest_unix is None or u < oldest_unix:
            oldest_unix = u
    if oldest_unix is None:
        return None
    return max(0, int(time.time()) - int(oldest_unix))


def _tx_actual_span_label(span_sec) -> str | None:
    """Format a span in seconds into a human-readable label. Charlie
    ruling 2026-09-21: sub-day spans must render as minutes/hours, not
    '0.0 days' which is what a naive 1-dp days rounding produced."""
    if span_sec is None:
        return None
    if span_sec < 60:
        return "under 1 min"
    if span_sec < 3600:
        return f"~{span_sec // 60} min"
    if span_sec < 86400:
        h = span_sec / 3600.0
        return f"~{h:.1f} hours" if h < 10 else f"~{int(round(h))} hours"
    d = span_sec / 86400.0
    return f"{d:.1f} days" if d < 10 else f"{int(round(d))} days"


def _build_pulse(txs, lookback_days):
    """Return list of length lookback_days with daily tx count, oldest first.
    Index lookback_days-1 is today; index 0 is (lookback_days-1) days ago."""
    now = int(time.time())
    cutoff = now - lookback_days * 86400
    buckets = [0] * lookback_days
    for tx in txs:
        inner = _tx_envelope(tx)
        unix_ts = _ripple_to_unix(inner.get("date"))
        if unix_ts is None or unix_ts < cutoff:
            continue
        days_ago = (now - unix_ts) // 86400
        idx = lookback_days - 1 - days_ago
        if 0 <= idx < lookback_days:
            buckets[idx] += 1
    return buckets


def _usd_rate_provenance():
    """The XRP/USD rate these USD figures were converted at, and when it
    was sampled: {"rate", "fetched_at", "as_of_hhmm"}.

    WHY THIS EXISTS. `price_oracle.value_amount_usd()` takes an amount and
    nothing else -- there is no timestamp anywhere in the chain -- so a
    payment that settled days ago is converted at whatever the anchor says
    at RENDER time. Two renders minutes apart legitimately disagree: the
    same 185,017,485.5 XRP transfer read $276.9M on one page and $232.1M
    on another (reported 2026-10-30), i.e. $1.4966/XRP vs $1.2545/XRP.
    Neither figure was wrong at the moment it was computed; what was wrong
    is that the page let a reader believe a dollar figure was a property of
    the transfer rather than of the render.

    We cannot price at the transaction's own close time, because XRP/USD is
    never persisted -- `token_prices` stores token->XRP history and
    `oracles_snapshot` is replace-on-write, so no XRP/USD history exists to
    look up. Until it does (see migrations/ for the proposed
    xrp_usd_history), the honest move is to make every USD figure state the
    rate it used and when that rate was sampled, exactly as the nav price
    chip already does.

    Read ONCE per render and passed down, so every figure on the page names
    the same rate. Called immediately before the conversions run, which
    primes price_oracle's ~60s cache -- so the rate reported here is the
    one the conversions then read from that cache.
    """
    try:
        from price_oracle import xrp_usd, xrp_usd_fetched_at
        rate = xrp_usd()
        fetched_at = xrp_usd_fetched_at()
    except Exception:
        return {"rate": None, "fetched_at": None, "as_of_hhmm": None}
    as_of = None
    if fetched_at:
        as_of = time.strftime("%H:%M", time.gmtime(int(fetched_at)))
    return {"rate": rate, "fetched_at": fetched_at, "as_of_hhmm": as_of}


def _build_counterparty_graph(txs, owner_address, lookback_days):
    """Aggregate counterparties from txs within the lookback window.
    Returns top-N list of (address, agg_record) sorted by tx_count desc."""
    cutoff = int(time.time()) - lookback_days * 86400
    by_addr = defaultdict(lambda: {
        "tx_count": 0, "first_seen": None, "last_seen": None,
        "volume_in_drops": 0, "volume_out_drops": 0,
        "in_tx_count": 0, "out_tx_count": 0,
        # USD-priced via price_oracle. Sums across XRP + token payments.
        "volume_in_usd": 0.0, "volume_out_usd": 0.0,
        # Track per-token amounts so the detail card can show e.g.
        # "5 RLUSD + 12 USDC" without re-fetching anything.
        "tokens_in": defaultdict(float),  # (cur, iss) -> total
        "tokens_out": defaultdict(float),
    })
    for tx in txs:
        cp = _tx_counterparty(tx, owner_address)
        if cp is None:
            continue
        addr, kind = cp
        if addr == owner_address:
            continue
        inner = _tx_envelope(tx)
        unix_ts = _ripple_to_unix(inner.get("date"))
        if unix_ts is not None and unix_ts < cutoff:
            continue
        rec = by_addr[addr]
        rec["tx_count"] += 1
        if kind == "payment_in":
            rec["in_tx_count"] += 1
        elif kind == "payment_out":
            rec["out_tx_count"] += 1
        if unix_ts:
            if rec["first_seen"] is None or unix_ts < rec["first_seen"]:
                rec["first_seen"] = unix_ts
            if rec["last_seen"] is None or unix_ts > rec["last_seen"]:
                rec["last_seen"] = unix_ts
        amount = _tx_amount(tx)
        if isinstance(amount, str) and amount.isdigit():
            drops = int(amount)
            if kind == "payment_in":
                rec["volume_in_drops"] += drops
            elif kind == "payment_out":
                rec["volume_out_drops"] += drops
        # Price-aware volume: works for both XRP and token amounts.
        # Imported lazily to avoid a hard dependency cycle and so that
        # missing oracle data degrades gracefully (USD just stays 0).
        if kind in ("payment_in", "payment_out"):
            try:
                from price_oracle import value_amount_usd, _amount_token
                usd = value_amount_usd(amount)
                if usd:
                    if kind == "payment_in":
                        rec["volume_in_usd"] += usd
                    else:
                        rec["volume_out_usd"] += usd
                tok = _amount_token(amount)
                if tok:
                    cur, iss, val = tok
                    bucket = rec["tokens_in"] if kind == "payment_in" else rec["tokens_out"]
                    bucket[(cur, iss)] += val
            except Exception:
                pass
    return _rank_counterparties(by_addr)


def _counterparty_value(rec):
    """(usd, drops) moved with this counterparty, both directions summed.

    USD first because `value_amount_usd` prices BOTH XRP and token
    payments, so it is the one scale that compares an XRP whale with a
    token whale. Drops are the tiebreak for when the price oracle is
    unavailable and every usd is 0.0 -- without it a large XRP mover
    would tie at zero with dust and lose on an arbitrary tiebreak, which
    is the exact failure this function exists to prevent.
    """
    usd = (rec.get("volume_in_usd") or 0.0) + (rec.get("volume_out_usd") or 0.0)
    drops = (rec.get("volume_in_drops") or 0) + (rec.get("volume_out_drops") or 0)
    return (usd, drops)


def _top_counterparty_by_value(counterparties):
    """(index, value-share %) of the highest-VALUE counterparty shown.

    The Wallet Pulse "top" line took `nodes[0]`, which is the ACTIVITY
    ranking (tx_count DESC) and whose `pct` is a share of TX COUNT. On
    rK21t6nGLy4MNDqhvy3pGwcLFy25qgfzMx every counterparty has tx_count=1,
    so "top" named whichever dust address won the tiebreak while a
    185,017,485.5 XRP inflow sat in the same graph. PR #108 stopped that
    counterparty being ranked OUT of the graph; this names it in the
    headline instead of a 1-tx dust address.

    ONE scale is chosen for numerator and denominator together: USD when
    the oracle priced anything in this graph (`value_amount_usd` prices
    XRP and token payments alike), otherwise drops. Mixing them would
    divide a token whale's USD by an XRP total and produce a percentage
    of nothing.

    The share is of the counterparties SHOWN in the graph -- the ranked
    top-N -- because the un-ranked records are not in scope here. It is
    therefore an upper bound on the share of all flow, which is why the
    caller keeps it next to the counterparty's own name rather than
    presenting it as a share of the wallet's whole history.

    Returns None when there is no value anywhere in the graph, so the
    caller can fall back to the existing activity-order behaviour instead
    of inventing a 0% leader.
    """
    if not counterparties:
        return None
    usds, dropss = [], []
    for _addr, rec in counterparties:
        usd, drops = _counterparty_value(rec)
        usds.append(usd)
        dropss.append(drops)
    scale = usds if sum(usds) > 0 else dropss
    total = sum(scale)
    if total <= 0:
        return None
    # Ties resolve to the earliest (most active) index, matching the
    # deterministic ordering _rank_counterparties already established.
    best = max(range(len(scale)), key=lambda i: (scale[i], -i))
    return best, round(100 * scale[best] / total, 1)


def _top_counterparty_label(nodes, counterparties):
    """(label, full address) for the Wallet Pulse "top by value" stat.

    Composed here rather than inline in fetch_wallet_data so the label a
    reader actually sees is reachable from a hermetic test -- the caller
    needs a live node fetch, this does not.

    Picks the highest-VALUE counterparty and states its share of VALUE.
    Falls back to the activity leader (`nodes[0]`, share of tx count)
    only when the graph has no value at all, which is the pre-existing
    behaviour for a wallet whose every counterparty moved 0.
    """
    if not nodes:
        return "\u2014", None
    top = nodes[0]
    top_pct = top["pct"]
    ranked = _top_counterparty_by_value(counterparties)
    if ranked is not None and ranked[0] < len(nodes):
        top = nodes[ranked[0]]
        top_pct = ranked[1]
    return f"{top['name']} \u00b7 {top_pct}%", (top.get("detail") or {}).get("addressFull")


# Capability pills that only mean something for an ISSUER. Labels are the
# exact `label` values _capability_signals emits (check_data.py) -- matched
# by label on purpose, so this filter cannot silently start hiding a
# differently-labelled pill that gets added later.
_ISSUER_ONLY_CAPABILITY_LABELS = frozenset({
    "Freeze capability",
    "Clawback capability",
    "Transfer fee",
})


def _filter_issuer_only_capabilities(capabilities, tokens_issued, trustline_count):
    """Drop issuer-only capability pills for an account that issues nothing.

    Freeze / Clawback / Transfer fee describe what an issuer can do to
    holders of ITS token. On an account that has issued no token and holds
    no trustline there is no such token and no such holder, so the pills
    describe a power with nothing to apply it to -- and "This issuer
    retains the ability to freeze trustlines" reads as a finding about a
    plain wallet.

    Scope is deliberately narrow:

    * **/wallet only.** This is a call-site filter in wallet_data, NOT an
      edit to `_capability_signals`. check_data.py owns that copy under
      the Phase 3 Gate 1 approval, and /token and /check are issuer
      surfaces where the pills are exactly the point -- they keep calling
      `_capability_signals` directly and are unaffected.
    * **No copy edits.** Every surviving pill's label/value/note is
      returned byte-identical; this function only chooses which dicts
      appear.
    * **Both conditions, not either.** `tokens_issued` empty AND
      `trustline_count == 0`. A trustline is enough to make the freeze
      pill meaningful even with nothing issued, so one condition alone
      would hide a relevant fact.

    Everything else in the list (master key, RegularKey, multi-signature,
    DepositAuth) is an account-security fact that applies to any wallet
    and is never filtered.
    """
    if tokens_issued:
        return capabilities
    if (trustline_count or 0) != 0:
        return capabilities
    return [
        c for c in capabilities
        if c.get("label") not in _ISSUER_ONLY_CAPABILITY_LABELS
    ]


def _rank_counterparties(by_addr, top_n=None, reserved=None):
    """Pick which counterparties the graph shows, and in what order.

    Two problems with the previous `sorted(key=-tx_count)[:TOP_N]`:

    1. **Ties fell back to dict insertion order.** `account_tx` returns
       newest-first, so on a wallet where every counterparty has the same
       tx_count the OLDEST counterparty sorted last and was cut first --
       and the oldest is typically the funding/origin payment, i.e. the
       most significant one. Measured on rK21t6nGLy4MNDqhvy3pGwcLFy25qgfzMx
       (2026-10-30): 10 counterparties, ALL at tx_count=1, so the order was
       pure insertion order; five counterparties with 0.0 XRP of volume
       made the cut while a 185,017,485.5 XRP inflow was dropped.
    2. **Activity is not significance.** Even without a tie, a single
       185M XRP payment loses to eight chatty dust counterparties.

    Fix, deliberately additive so no existing page loses a counterparty it
    shows today:

    * Primary order stays tx_count DESC (busy wallets render unchanged),
      but ties now break by value DESC then address ASC -- deterministic,
      never insertion order.
    * Up to `reserved` of the `top_n` slots are guaranteed to the
      highest-value counterparties, so a high-value/low-count mover cannot
      be ranked out by volume of chatter.
    * A zero-value counterparty never consumes a reserved slot -- the
      reservation is for significance, and 0.0 is not significant.
    * Render order is the activity order, so reserving a slot changes WHO
      is shown, not the visual ordering convention.
    """
    top_n = TOP_N_COUNTERPARTIES if top_n is None else top_n
    reserved = VALUE_RESERVED_SLOTS if reserved is None else reserved
    items = list(by_addr.items())

    def _activity_key(kv):
        usd, drops = _counterparty_value(kv[1])
        return (-kv[1]["tx_count"], -usd, -drops, kv[0])

    def _value_key(kv):
        usd, drops = _counterparty_value(kv[1])
        return (-usd, -drops, kv[0])

    by_activity = sorted(items, key=_activity_key)
    if len(by_activity) <= top_n:
        return by_activity

    chosen, seen = [], set()
    for addr, rec in sorted(items, key=_value_key)[:max(0, reserved)]:
        if _counterparty_value(rec) == (0.0, 0):
            break  # nothing of value left to reserve for
        chosen.append((addr, rec))
        seen.add(addr)
    for addr, rec in by_activity:
        if len(chosen) >= top_n:
            break
        if addr in seen:
            continue
        chosen.append((addr, rec))
        seen.add(addr)

    rank = {a: i for i, (a, _) in enumerate(by_activity)}
    return sorted(chosen, key=lambda kv: rank.get(kv[0], len(rank)))


def _layout_nodes(counterparties, total_recent_txs, usd_rate=None,
                  usd_as_of=None):
    """Convert top counterparties → render-ready node dicts (matches the
    shape that wallet.html's JS expects in its `nodes` array).

    `usd_rate` / `usd_as_of` are the XRP/USD anchor and its sample time
    from _usd_rate_provenance(). They ride on every node that carries a
    USD figure so the JS can label it without extra plumbing -- a dollar
    amount on this page is a render-time conversion, and the label is what
    stops a reader treating it as a property of the transfer.
    """
    n = len(counterparties)
    if n == 0:
        return []
    now = int(time.time())
    max_count = max(c["tx_count"] for _, c in counterparties) or 1
    nodes = []
    for i, (addr, c) in enumerate(counterparties):
        ang = -90 + (360 * i / n)
        ntype, name = _classify_address(addr)
        if name is None:
            name = "Unknown account"
        weight = round(c["tx_count"] / max_count, 2)
        pct = round(100 * c["tx_count"] / total_recent_txs, 1) if total_recent_txs else 0
        first_seen = c["first_seen"]
        first_seen_days = (now - first_seen) // 86400 if first_seen else None

        label_dy, label_dx, anchor = _label_pos(ang)

        detail = {
            # `address` is the display-shortened form (rXxx…YyY) used inside
            # the small detail-card tile. `addressFull` is the un-truncated
            # XRPL address used as the click-through URL — needed because
            # /wallet/<address> validates the address strictly and the
            # ellipsis form would 404.
            "address": _short_addr(addr),
            "addressFull": addr,
            "txCount": c["tx_count"],
            "lastSeen": _age_str(c["last_seen"]),
        }
        if first_seen_days is not None:
            detail["firstSeen"] = (
                "today" if first_seen_days == 0 else f"{first_seen_days} days ago"
            )
        if c["volume_in_drops"]:
            detail["volumeIn"] = f"{c['volume_in_drops']/1_000_000:,.0f} XRP"
        if c["volume_out_drops"]:
            detail["volumeOut"] = f"{c['volume_out_drops']/1_000_000:,.0f} XRP"
        # USD-priced totals (sums XRP + tokens). These drive the on-graph
        # label when available — falls back to count if pricing failed.
        usd_in = c.get("volume_in_usd") or 0.0
        usd_out = c.get("volume_out_usd") or 0.0
        if usd_in > 0:
            detail["usdIn"] = usd_in
        if usd_out > 0:
            detail["usdOut"] = usd_out
        # Provenance travels WITH the figure, not just in the envelope, so
        # the detail card cannot render a dollar amount without the rate
        # that produced it.
        if (usd_in > 0 or usd_out > 0) and usd_rate:
            detail["usdRate"] = usd_rate
            if usd_as_of:
                detail["usdAsOf"] = usd_as_of
        # Per-token breakdown for the detail card — useful when most flow
        # was in stablecoins or specific tokens.
        token_lines_in = []
        for (cur, iss), val in (c.get("tokens_in") or {}).items():
            sym = _short_currency(cur, iss)
            token_lines_in.append({"sym": sym, "amount": round(val, 4)})
        token_lines_out = []
        for (cur, iss), val in (c.get("tokens_out") or {}).items():
            sym = _short_currency(cur, iss)
            token_lines_out.append({"sym": sym, "amount": round(val, 4)})
        if token_lines_in:
            detail["tokensIn"] = sorted(token_lines_in, key=lambda x: -x["amount"])
        if token_lines_out:
            detail["tokensOut"] = sorted(token_lines_out, key=lambda x: -x["amount"])
        if ntype == "amm":
            detail["pair"] = name.replace("AMM · ", "")
            detail["action"] = "View pool"
        elif ntype == "exchange":
            detail["action"] = f"View {c['tx_count']} txs"
        elif first_seen_days is not None and first_seen_days < 14:
            detail["action"] = "Investigate"
        else:
            detail["action"] = f"View {c['tx_count']} txs"

        in_v = c["volume_in_drops"]
        out_v = c["volume_out_drops"]
        in_n = c["in_tx_count"]
        out_n = c["out_tx_count"]
        if in_v + out_v > 0:
            ratio = in_v / (in_v + out_v)
        elif in_n + out_n > 0:
            ratio = in_n / (in_n + out_n)
        else:
            ratio = None
        if ratio is None:
            direction = "both"
        elif ratio >= 0.65:
            direction = "in"
        elif ratio <= 0.35:
            direction = "out"
        else:
            direction = "both"

        node = {
            "name": name,
            "ang": round(ang, 1),
            "w": weight,
            "pct": pct,
            "type": ntype,
            "labelDy": label_dy,
            "anchor": anchor,
            "detail": detail,
            "direction": direction,
            "usdIn": usd_in if usd_in > 0 else None,
            "usdOut": usd_out if usd_out > 0 else None,
            # Same rate on every node: one render, one anchor sample.
            "usdRate": usd_rate if (usd_in > 0 or usd_out > 0) else None,
            "usdAsOf": usd_as_of if (usd_in > 0 or usd_out > 0) else None,
        }
        if label_dx is not None:
            node["labelDx"] = label_dx
        # Flag as recently-first-seen if we saw them <30 days ago. The JS
        # uses this to render the amber badge + pulsing ring.
        if first_seen_days is not None and first_seen_days <= 30:
            node["firstSeenDays"] = first_seen_days
        nodes.append(node)
    return nodes


def _fetch_whale_flag(address):
    """True if `address` is in the recent /whales window. Cheap PG lookup
    (indexed), silent failure → False so a Postgres hiccup never breaks
    the wallet view."""
    try:
        return db.read_whale_flag(address, WHALE_WINDOW_DAYS, WHALE_TIER_DROPS)
    except Exception:
        return False


#: LP tokens are exempt from issuer verification entirely -- see
#: token_label.is_lp_token. Tier 0 so they sort above the verified ones
#: rather than being buried under a judgement that does not apply.
TIER_LP = 0


def _token_verification_tier(verified_via, category=None):
    """Sort tier for token issuance list. Lower = surfaces first.
    Tier 0: LP token -- not issuer-verifiable, never judged.
    Tier 1: TOML-attested (verified_via is an http URL we can follow).
    Tier 2: flagged for verification (TODO placeholder or non-URL note).
    Tier 3: unverified (no verified_via at all).

    CATEGORY IS CHECKED FIRST (Charlie, 2026-12-02). An AMM LP token is
    minted by the pool account, which has no domain and cannot publish an
    xrp-ledger.toml. Every LP token carries verified_via='lp_derived', a
    non-URL string, so it fell through to `return 2` and rendered a yellow
    FLAGGED badge reading "identity attestation pending" -- pending an
    attestation that can never arrive. 240 of 240 LP tokens were tier 2.

    category defaults to None so existing callers keep their behaviour; only
    an explicit lp_token short-circuits.
    """
    if token_label.is_lp_token(category):
        return TIER_LP
    if not verified_via:
        return 3
    s = str(verified_via).strip()
    if s.lower().startswith("http"):
        return 1
    return 2


def _fetch_token_issuance(address):
    """Reverse-lookup token_names.json for tokens issued by this address.
    Sorted by verification tier (TOML-verified first), then alphabetically
    by display name within tier. Each entry carries a /token/<hex>/<issuer>
    link so the wallet view can hand off to the canonical token-detail
    page for any token surfaced here."""
    issued = []
    for entry in _TOKENS_RAW.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("issuer") != address:
            continue
        currency_hex = entry.get("currency_hex")
        if not currency_hex:
            continue
        verified_via = entry.get("verified_via")
        issued.append({
            "currency_hex": currency_hex,
            # SHORT TAG (2026-11-22): the issuance list is a list context.
            # A SUPPRESSED entry is still in this lookup -- _TOKEN_BY_KEY is
            # built from the RAW file with no suppression filter -- so it
            # rendered the name BARE with every caveat stripped. Withheld
            # for impersonation risk; otherwise the name plus "unverified".
            "currency_display": (
                token_label.suppressed_display(entry)
                if entry.get("suppressed")
                else (token_label.display_labelled(entry, short=True)
                      or currency_hex[:6])),
            "category": entry.get("category") or "other",
            "verified_via": verified_via,
            "verification_tier": _token_verification_tier(
                verified_via, entry.get("category")),
            # Pair label for the neutral LP line, e.g. "XRP/RLUSD". None for
            # everything else, so the template renders the bare label.
            "lp_pair_label": token_label.lp_pair_label(entry),
            "detail_url": "/token/{0}/{1}".format(currency_hex, address),
        })
    issued.sort(key=lambda e: (
        e["verification_tier"],
        (e["currency_display"] or "").lower(),
    ))
    return issued


# ─────────────────────────────────────────────────────────────────────
# Phase 2 — escrows / offers / MPT holdings
# ─────────────────────────────────────────────────────────────────────

# MPT issuance metadata is held as one JSONB blob in mpt_snapshot.payload
# (no per-holder index — that's what account_objects type=mptoken on the
# focal wallet gives us). We pull the issuances array once and key it by
# MPTokenIssuanceID for an in-memory join at render time.
_MPT_INDEX_TTL = 600
_mpt_index_lock = threading.Lock()
_mpt_index_cache = None  # (fetched_at_unix, {issuance_id: meta_dict})


def _load_mpt_issuance_index():
    """Lazy-load + TTL-refresh the MPT issuance index. Returns a dict
    keyed by issuance_id. Fail-soft on any PG / shape error so a missing
    enrichment never breaks wallet render — MPT holdings will just show
    truncated IDs instead of token names."""
    global _mpt_index_cache
    now = time.time()
    with _mpt_index_lock:
        if _mpt_index_cache and (now - _mpt_index_cache[0]) < _MPT_INDEX_TTL:
            return _mpt_index_cache[1]
    try:
        with db.pg_connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT payload FROM mpt_snapshot WHERE id=1")
            row = cur.fetchone()
        payload = (row[0] if row else None) or {}
        issuances = payload.get("issuances") or []
        idx = {}
        for iss in issuances:
            if isinstance(iss, dict) and iss.get("issuance_id"):
                idx[iss["issuance_id"]] = iss
    except Exception:
        idx = {}
    with _mpt_index_lock:
        _mpt_index_cache = (now, idx)
    return idx


def _fetch_escrows(fetcher, address):
    """Return {sent_external: [...], self_locks: [...]}.

    account_objects only returns escrows the focal account *owns* (paid
    owner reserve for) — i.e. Account == focal. Inbound escrows (where
    focal is Destination but not Account) live in the sender's directory
    and would need a tx-history scan to surface; deferred to Phase 3.

    Self-lock = Account == Destination == focal (the Ripple-vesting
    pattern). Sent-external = Account == focal, Destination != focal.
    """
    out = {"sent_external": [], "self_locks": []}
    result = _safe_request(
        fetcher,
        AccountObjects(account=address, type=AccountObjectType.ESCROW, ledger_index="validated"),
    )
    if not result:
        return out
    for obj in result.get("account_objects") or []:
        owner = obj.get("Account")
        dest = obj.get("Destination")
        if owner != address:
            continue  # defensive — account_objects shouldn't return foreign-owned
        amount_raw = obj.get("Amount")
        try:
            amount_xrp = int(amount_raw) / 1_000_000 if amount_raw else 0.0
        except (TypeError, ValueError):
            amount_xrp = 0.0
        finish_after_unix = _ripple_to_unix(obj.get("FinishAfter"))
        cancel_after_unix = _ripple_to_unix(obj.get("CancelAfter"))
        conditional = bool(obj.get("Condition"))
        entry = {
            "amount_xrp": amount_xrp,
            "finish_after_unix": finish_after_unix,
            "cancel_after_unix": cancel_after_unix,
            "conditional": conditional,
        }
        if dest == address:
            out["self_locks"].append(entry)
        else:
            entry["destination"] = dest
            entry["destination_short"] = _short_addr(dest)
            _, dest_name = _classify_address(dest) if dest else (None, None)
            entry["destination_name"] = dest_name
            out["sent_external"].append(entry)
    # Sort each bucket: largest amounts first, then earliest unlock first.
    out["sent_external"].sort(key=lambda e: (-e["amount_xrp"], e["finish_after_unix"] or 0))
    out["self_locks"].sort(key=lambda e: (-e["amount_xrp"], e["finish_after_unix"] or 0))
    return out


def _format_amount_display(amount):
    """Render an XRPL amount as a short human label. XRP = drops string
    → '12,345.67 XRP'. IOU = dict → '12.34 SYMBOL'."""
    if isinstance(amount, str):
        try:
            return "{:,.2f} XRP".format(int(amount) / 1_000_000)
        except ValueError:
            return amount
    if isinstance(amount, dict):
        try:
            v = float(amount.get("value") or 0)
        except (TypeError, ValueError):
            v = 0.0
        sym = _short_currency(amount.get("currency"), amount.get("issuer"))
        return "{:,.4f} {}".format(v, sym)
    return "?"


def _fetch_offers(fetcher, address):
    """Return [{seq, taker_gets_display, taker_pays_display, ...}, ...].

    Pending DEX limit orders. The wallet account is the maker on each —
    taker_gets is what the maker is offering, taker_pays is what they
    want in return. Either side can be XRP (drops string) or IOU dict.
    """
    out = []
    result = _safe_request(
        fetcher,
        AccountOffers(account=address, ledger_index="validated"),
    )
    if not result:
        return out
    for off in result.get("offers") or []:
        gets = off.get("taker_gets")
        pays = off.get("taker_pays")
        expiration_unix = _ripple_to_unix(off.get("expiration"))
        out.append({
            "seq": off.get("seq"),
            "taker_gets_display": _format_amount_display(gets),
            "taker_pays_display": _format_amount_display(pays),
            "expiration_unix": expiration_unix,
        })
    # Newest first by sequence — recent offers tend to be the most
    # interesting; old standing offers slide down.
    out.sort(key=lambda o: -(o.get("seq") or 0))
    return out


def _fetch_mpt_holdings(fetcher, address):
    """Return [{issuance_id, amount_display, name, ticker, ...}, ...].

    account_objects type=mptoken gives the focal wallet's MPToken
    objects directly — symmetric with escrows/offers, no PG holder
    index required. Enrichment (name, ticker, icon, asset_scale)
    joins in-memory against mpt_snapshot.payload.issuances; falls
    back to truncated MPTokenIssuanceID + /mpt/<id> link when an
    issuance is uncatalogued.
    """
    out = []
    result = _safe_request(
        fetcher,
        AccountObjects(account=address, type=AccountObjectType.MPTOKEN, ledger_index="validated"),
    )
    if not result:
        return out
    index = _load_mpt_issuance_index()
    for obj in result.get("account_objects") or []:
        issuance_id = obj.get("MPTokenIssuanceID")
        if not issuance_id:
            continue
        try:
            raw_amount = int(obj.get("MPTAmount") or 0)
        except (TypeError, ValueError):
            raw_amount = 0
        meta = index.get(issuance_id) or {}
        labeled = bool(meta)
        try:
            asset_scale = int(meta.get("asset_scale") or 0)
        except (TypeError, ValueError):
            asset_scale = 0
        if asset_scale > 0:
            display_amount = raw_amount / (10 ** asset_scale)
        else:
            display_amount = float(raw_amount)
        issuer = meta.get("issuer")
        out.append({
            "issuance_id": issuance_id,
            "issuance_id_short": (issuance_id[:8] + "…" + issuance_id[-4:]) if len(issuance_id) > 14 else issuance_id,
            "raw_amount": raw_amount,
            "display_amount": display_amount,
            "display_amount_str": "{:,.{}f}".format(display_amount, min(asset_scale, 6)) if asset_scale > 0 else "{:,.0f}".format(display_amount),
            "name": meta.get("name"),
            "ticker": meta.get("ticker"),
            "icon": meta.get("icon"),
            "asset_scale": asset_scale,
            "classification": meta.get("classification"),
            "issuer": issuer,
            "issuer_short": _short_addr(issuer) if issuer else None,
            "issuer_name": meta.get("issuer_name"),
            "labeled": labeled,
            "detail_url": "/mpt/{}".format(issuance_id),
        })
    # Display-labeled first (has ticker or name) by ticker/name, then
    # everything else by raw amount desc — same sort tier as wallet
    # token holdings so the precedence reads consistently.
    def _named(e):
        return bool(e.get("ticker") or e.get("name"))
    out.sort(key=lambda e: (
        0 if _named(e) else 1,
        (e["ticker"] or e["name"] or "").lower() if _named(e) else "",
        -e["raw_amount"],
    ))
    return out


def fetch_wallet_data(address, lookback_days=LOOKBACK_DAYS):
    # Thin wrapper: owns the request-scoped fallback collector and flushes
    # exactly ONE walker_node_fallback row for the whole render. try/finally
    # guarantees the flush across both the not-found early return and the
    # normal return (and any unexpected raise), so a cascade is never lost.
    collector = _FallbackCollector()
    try:
        return _fetch_wallet_data_impl(address, lookback_days, collector)
    finally:
        collector.flush(db.write_walker_node_fallback, "wallet_data")


def _fetch_wallet_data_impl(address, lookback_days, collector):
    # Main sequential path shares ONE fetcher (sticky fallback: once it
    # cascades to public, all later main-path calls stay public). The
    # concurrent branches below (LP enrichment + escrow/offer/MPT pool) each
    # get their own fetcher — SovereignFetcher is not thread-safe. Every
    # branch's sourcing is worse_sourcing()-folded into the page envelope,
    # and every branch's cascade (if any) records into `collector` via its
    # fallback_sink so the wrapper emits a single fallback row per page load.
    main = SovereignFetcher(
        public_url=XRPL_NODE, walker_name="wallet_data",
        fallback_sink=collector.sink("main"),
    )
    info = _fetch_account_info(main, address)
    if info is None:
        return {
            "error": "Account not found on the XRP Ledger.",
            "address": address,
            "address_short": _short_addr(address),
            "self_info": _self_info(address),
            "wallet_badge": _wallet_badge(address),
            "rwa_family_attribution": _rwa_family_attribution(address),
            "is_amm": False,
            "is_vault": False,
            "amm_pair": None,
            # The template tests these; a MISSING key is Jinja-undefined and
            # therefore falsy, so omitting them here would make the pool and
            # vault badges silently never render on this early-return path.
            "issuer_kind": issuer_kind.KIND_ACCOUNT,
            "is_protocol_account": False,
            "is_blackholed": False,
            "is_blackholed_via_regular_key": False,
            "blackhole_regular_key": None,
            "is_zero_account": False,
            "master_disabled": False,
            "balance_xrp": 0.0, "available_xrp": 0.0, "reserved_xrp": 0.0,
            "base_reserve_xrp": BASE_RESERVE_XRP,
            "owner_reserve_xrp": OWNER_RESERVE_XRP,
            "pct_locked": 0.0, "owner_count": 0, "trustline_count": 0,
            "tx_count_30d": 0, "active_days_30d": 0,
            "lookback_days": lookback_days,
            # Audit #58 (2026-09-28): the error path was missing the
            # 2026-09-21 span/fetch-cap fields wallet.html unconditionally
            # reads, so any not-found/unreachable address crashed the page
            # with UndefinedError instead of rendering the error state.
            "tx_fetch_cap": 0, "tx_fetch_capped": False,
            "tx_actual_span_days": None, "tx_actual_span_label": None,
            "last_seen": "—", "top_counterparty_label": "—",
            "top_counterparty_addr": None,
            "pulse": [0] * lookback_days, "nodes": [], "tx_sample_size": 0,
            "usd_rate": None, "usd_rate_as_of_hhmm": None,
            "holdings": [], "holdings_lp": [],
            "amm_positions": [], "amm_total_xrp": 0.0,
            "amm_24h_fees_xrp": 0.0, "amm_blended_apr": 0.0,
            "pool_flow": None,
            "whale_flag": False,
            "tokens_issued": [],
            "escrows": {"sent_external": [], "self_locks": []},
            "offers": [],
            "mpt_holdings": [],
            "capabilities": [],
            "sourcing": main.sourcing,
        }
    account_data = info.get("account_data", {})
    is_amm, is_vault, amm_pair, amm_assets = _special_account_self_info(
        main, account_data, address)
    # Blackhole detection (Charlie ruling 2026-09-21 Mon PM): true
    # blackhole = master key disabled AND no RegularKey set. Common with
    # token issuers that want to guarantee no more issuance. The
    # AccountID=0 zero-account (rrrrrrrrrrrrrrrrrrrrrhoLvTp / rrrrrrr…BZbvji
    # variants) is a different case — it may have Flags=0 with no key
    # but its address decodes to the zero AccountID, so anyone with the
    # canonical zero-key could sign. Flag both, differently.
    _flags = int(account_data.get("Flags", 0))
    _regular_key = account_data.get("RegularKey") or None
    _master_disabled = bool(_flags & 0x00100000)   # lsfDisableMaster

    # ── SHARED VERDICT (2026-11-29) ─────────────────────────────────
    #
    # This page and issuer_facts used to decide "is this blackholed" from the
    # same AccountRoot with DIFFERENT rules:
    #   here          _master_disabled and not _regular_key
    #   issuer_facts  DisableMaster AND no SignerList
    #                 AND (RegularKey in sinks OR absent)
    # so a master-disabled account WITH a SignerList read blackholed here and
    # False there. The signer list is the point: those signers can still
    # sign, so "supply is frozen" was a false statement on a public page.
    #
    # signer_lists=True is ALREADY on _fetch_account_info (see :743), so this
    # costs no extra round-trip -- the response is already in `info`.
    _kind = issuer_kind.classify(account_data)
    _has_signers = issuer_kind.has_signer_list(info)
    _verdict = issuer_kind.blackholed_verdict(
        account_data, _has_signers, _kind)

    # None for protocol accounts (pool/vault), so these stay strictly False
    # and no blackhole badge can render for them.
    is_blackholed = _verdict is True
    is_blackholed_via_regular_key = issuer_kind.blackholed_via_sink_key(
        account_data, _has_signers, _kind)

    # Derived FROM the shared classifier so the greeting and the badge row
    # can never disagree about what this account is.
    is_amm = _kind == issuer_kind.KIND_AMM_POOL
    is_vault = _kind == issuer_kind.KIND_VAULT
    is_protocol_account = issuer_kind.is_protocol_account(_kind)

    # SEPARATE CONCEPT, deliberately NOT narrowed to the two canonical sinks.
    # is_zero_account asks "is this ADDRESS itself one nobody holds key
    # material for", which is not the same question as "is this account
    # blackholed". It keeps the three-entry folklore list, including the
    # bitmap NAME address, because that address really is un-signable even
    # though it is not a canonical blackhole RegularKey. The shared module
    # narrowed only the SINK list used for the blackholed verdict, where
    # treating an unfamiliar key as a sink would publish a controllable
    # issuer as unable to mint.
    _WELL_KNOWN_BLACKHOLE_KEYS = {
        "rrrrrrrrrrrrrrrrrrrrrhoLvTp",   # ACCID_ZERO (zero-key)
        "rrrrrrrrrrrrrrrrrrrrBZbvji",    # ACCID_ONE
        "rrrrrrrrrrrrrrrrrNAMEtxvNvQ",   # bitmap "name" null-key sink
    }
    # Zero-account itself (its OWN address is one of the well-known
    # zero-keys). Flag separately — it's not blackholed, it's just an
    # address nobody controls the key material for.
    is_zero_account = address in _WELL_KNOWN_BLACKHOLE_KEYS
    balance_drops = int(account_data.get("Balance", "0"))
    owner_count = int(account_data.get("OwnerCount", 0))
    balance_xrp = balance_drops / 1_000_000
    base_reserve_xrp, owner_reserve_xrp = _fetch_server_reserves(main)
    reserved_xrp = base_reserve_xrp + owner_reserve_xrp * owner_count
    available_xrp = max(0.0, balance_xrp - reserved_xrp)
    pct_locked = (reserved_xrp / balance_xrp) if balance_xrp > 0 else 0.0

    lines = _fetch_account_lines(main, address)
    trustline_count = len(lines)
    holdings = _build_holdings(lines)
    holdings_token = [h for h in holdings if not h["is_lp"]]
    holdings_lp = [h for h in holdings if h["is_lp"]]
    # Skip the per-LP enrichment (AMMInfo + 5 paginated AccountTx per LP)
    # when the focal address is itself an AMM pool — the wallet view
    # renders a "Pool reserves" card instead of the AMM-allocation block,
    # so the enrichment output is unused. Without this short-circuit a
    # pool with N LP-bearing trustlines stalls the page for 5–25s on cold
    # cache because each enrichment is sequentially expensive.
    if is_amm or is_vault:
        amm_positions, lp_sourcing = [], SOURCING_SOVEREIGN
    else:
        amm_positions, lp_sourcing = _enrich_lp_holdings(
            holdings_lp, fallback_sink=collector.sink("lp"),
        )
    amm_total_xrp = sum(p["my_xrp"] for p in amm_positions if p["my_xrp"] is not None)
    amm_24h_fees_xrp = sum(
        p["my_24h_fees_xrp"] for p in amm_positions if p["my_24h_fees_xrp"] is not None
    )
    amm_blended_apr = (
        (amm_24h_fees_xrp * 365 / amm_total_xrp * 100) if amm_total_xrp > 0 else 0.0
    )

    # AMM pool accounts have very high tx volume (every swap = a tx) and
    # each AccountTx page is ~5s against a public node. Cap to a single
    # page for AMM views — keeps the recent-swappers graph meaningful
    # without paginating thousands of historic swaps. Regular wallets
    # still get the full 5-page lookback for the 30-day pulse.
    txs = _fetch_account_tx(main, address, max_pages=1 if (is_amm or is_vault) else MAX_TX_PAGES)
    pulse = _build_pulse(txs, lookback_days)
    # Sample the anchor BEFORE the conversions so the rate we label with is
    # the one they read out of price_oracle's cache (see
    # _usd_rate_provenance for why a label is needed at all).
    usd_prov = _usd_rate_provenance()
    counterparties = _build_counterparty_graph(txs, address, lookback_days)
    total_recent_txs = sum(pulse)
    active_days = sum(1 for x in pulse if x > 0)
    nodes = _layout_nodes(
        counterparties, total_recent_txs,
        usd_rate=usd_prov["rate"], usd_as_of=usd_prov["as_of_hhmm"],
    )

    last_seen_unix = None
    if txs:
        inner = _tx_envelope(txs[0])
        last_seen_unix = _ripple_to_unix(inner.get("date"))
    last_seen = _age_str(last_seen_unix)

    # Phase 2 — escrows / offers / MPT holdings. Three independent RPCs
    # fanned out in parallel with a generous per-call timeout; any one
    # failing degrades to that section being empty (the template hides
    # empty sections), so a transient node hiccup never 500s the page.
    escrows = {"sent_external": [], "self_locks": []}
    offers = []
    mpt_holdings = []
    # One fetcher per branch — SovereignFetcher isn't thread-safe, so the
    # three concurrent workers can't share one. We read each fetcher's
    # .sourcing AFTER its future resolves (the worker thread is done, so no
    # race on the mutable field) and fold it into the page envelope.
    esc_fetcher = SovereignFetcher(
        public_url=XRPL_NODE, walker_name="wallet_data",
        fallback_sink=collector.sink("escrow"),
    )
    off_fetcher = SovereignFetcher(
        public_url=XRPL_NODE, walker_name="wallet_data",
        fallback_sink=collector.sink("offer"),
    )
    mpt_fetcher = SovereignFetcher(
        public_url=XRPL_NODE, walker_name="wallet_data",
        fallback_sink=collector.sink("mpt"),
    )
    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_escrows = ex.submit(_fetch_escrows, esc_fetcher, address)
        fut_offers = ex.submit(_fetch_offers, off_fetcher, address)
        fut_mpts = ex.submit(_fetch_mpt_holdings, mpt_fetcher, address)
        for label, fut, default in (
            ("escrows", fut_escrows, escrows),
            ("offers", fut_offers, offers),
            ("mpt_holdings", fut_mpts, mpt_holdings),
        ):
            try:
                value = fut.result(timeout=7)
            except Exception:
                value = default
            if label == "escrows":
                escrows = value
            elif label == "offers":
                offers = value
            else:
                mpt_holdings = value

    # Aggregate sourcing across every fetch this render performed — main
    # sequential path + LP enrichment pool + the 3 Phase-2 branches. Any
    # single fallback taints the whole page (disclosure symmetry rule); the
    # envelope `sourcing` is what the billing-pause middleware and the
    # wallet.html banner both key off.
    page_sourcing = main.sourcing
    for branch_sourcing in (
        lp_sourcing, esc_fetcher.sourcing,
        off_fetcher.sourcing, mpt_fetcher.sourcing,
    ):
        page_sourcing = worse_sourcing(page_sourcing, branch_sourcing)

    # "top" is the highest-VALUE counterparty with its share of VALUE --
    # not nodes[0], which is the busiest and whose pct is a share of tx
    # count. See _top_counterparty_by_value. The name is whatever
    # _layout_nodes already got from _classify_address; no second lookup.
    top_label, top_addr_full = _top_counterparty_label(nodes, counterparties)

    # AMM-only: aggregate the recent flow direction so the pool widget
    # can bias its slosh to match what's actually happening on-chain.
    pool_flow = None
    if is_amm:
        (
            xrp_in_drops, xrp_out_drops, swap_count, last_swap_unix,
            span_s, swap_events,
            xrp_in_24h_drops, xrp_out_24h_drops, swap_count_24h,
        ) = _compute_pool_flow(txs, address)
        # ── which assets does this pool actually hold? ───────────────────
        #
        # ~7,887 pools are token/token and have NO XRP side at all. The old
        # code assumed one side was always XRP: it took holdings_token[0]
        # (the LARGEST holding) as "the paired token" and divided by
        # balance_xrp. On a token/token pool balance_xrp is the account
        # reserve, near zero, so a visitor saw "Spot price 1 XRP = 0.0000",
        # "XRP reserve 0 XRP", and a claim that the XRP balance WAS the
        # pool reserve. All three were false.
        #
        # has_xrp_side drives every downstream branch. XRP pools keep the
        # exact fields and values they had before, so their rendering is
        # untouched.
        has_xrp_side = True
        if amm_assets:
            has_xrp_side = any(a["is_xrp"] for a in amm_assets)

        def _reserve_for(spec):
            """Trustline balance for one declared pool asset, by identity.

            Matched on (currency, issuer) -- NOT by size. Order comes from
            the pool's own Asset/Asset2, so USD.Bitstamp/RLUSD cannot flip
            to RLUSD/USD.Bitstamp when the second reserve happens to be
            larger.
            """
            for h in holdings_token:
                if (h.get("currency_raw") == spec["currency"]
                        and h.get("issuer") == spec["issuer"]):
                    return abs(h["balance"]), h["display"]
            # Declared by the pool but absent from account_lines: report 0
            # against its real label rather than dropping the side, so a
            # drained pool still shows both assets.
            return 0.0, _short_currency(spec["currency"], spec["issuer"])

        if has_xrp_side:
            # UNCHANGED PATH. Token reserve = the largest non-LP holding
            # (an XRP-paired AMM holds only its two assets, so this is the
            # paired-token side).
            token_holding = holdings_token[0] if holdings_token else None
            token_reserve = abs(token_holding["balance"]) if token_holding else 0.0
            token_label = token_holding["display"] if token_holding else "?"
            # Implied price = token per 1 XRP (constant-product spot price).
            current_price = (token_reserve / balance_xrp) if balance_xrp > 0 else 0.0
            reserve_a = balance_xrp
            reserve_b = token_reserve
            label_a = "XRP"
            label_b = token_label
        else:
            # TOKEN/TOKEN. Both reserves read from their own trustlines, in
            # the pool's declared order.
            reserve_a, label_a = _reserve_for(amm_assets[0])
            reserve_b, label_b = _reserve_for(amm_assets[1])
            token_reserve = reserve_b
            token_label = label_b
            # Spot price is "1 A = X B". Guarded: a drained A side would
            # divide by zero, and a pool with no A reserve has no spot price
            # to state -- None renders as "unavailable", not as 0.0000.
            current_price = (reserve_b / reserve_a) if reserve_a > 0 else None
        last_swap_age_s = (
            int(time.time() - last_swap_unix) if last_swap_unix else None
        )
        # Convert swap drops → XRP for the JS replay, drop the size field
        # if drops==0 (shouldn't happen, but defensive).
        swaps_xrp = [
            {"t": float(s["t"]), "dir": s["dir"], "size": s["size"] / 1_000_000}
            for s in swap_events
        ]
        pool_flow = {
            "xrp_in": xrp_in_drops / 1_000_000,
            "xrp_out": xrp_out_drops / 1_000_000,
            "swap_count": swap_count,
            "xrp_in_24h": xrp_in_24h_drops / 1_000_000,
            "xrp_out_24h": xrp_out_24h_drops / 1_000_000,
            "swap_count_24h": swap_count_24h,
            "volume_24h_xrp": (xrp_in_24h_drops + xrp_out_24h_drops) / 1_000_000,
            "window_seconds": span_s,
            "current_price": current_price,
            "last_swap_age_s": last_swap_age_s,
            "xrp_reserve": balance_xrp,
            "token_reserve": token_reserve,
            "token_label": token_label,
            "swaps": swaps_xrp,
            # Pool-agnostic view of the same two reserves, in the pool's own
            # order. XRP pools get reserve_a = the XRP side, so existing
            # XRP-named fields above stay identical and their rendering is
            # byte-for-byte unchanged.
            "has_xrp_side": has_xrp_side,
            "reserve_a": reserve_a,
            "reserve_b": reserve_b,
            "label_a": label_a,
            "label_b": label_b,
        }

    # Hoisted out of the dict literal below so the capability filter can
    # read tokens_issued -- _fetch_token_issuance still runs exactly once.
    # This is the /wallet-only issuer-pill filter call site; check_data's
    # _capability_signals is untouched, so /token and /check are unaffected.
    tokens_issued = _fetch_token_issuance(address)
    capabilities = _filter_issuer_only_capabilities(
        _capability_signals(account_data), tokens_issued, trustline_count,
    )

    return {
        "error": None,
        "address": address,
        "address_short": _short_addr(address),
        "self_info": _self_info(address),
        "wallet_badge": _wallet_badge(address),
        "rwa_family_attribution": _rwa_family_attribution(address),
        "is_amm": is_amm,
        "is_vault": is_vault,
        "amm_pair": amm_pair,
        "issuer_kind": _kind,
        "is_protocol_account": is_protocol_account,
        "is_blackholed": is_blackholed,
        "is_blackholed_via_regular_key": is_blackholed_via_regular_key,
        "blackhole_regular_key": _regular_key if is_blackholed_via_regular_key else None,
        "is_zero_account": is_zero_account,
        "master_disabled": _master_disabled,
        "balance_xrp": balance_xrp,
        "available_xrp": available_xrp,
        "reserved_xrp": reserved_xrp,
        "base_reserve_xrp": base_reserve_xrp,
        "owner_reserve_xrp": owner_reserve_xrp,
        "pct_locked": pct_locked,
        "owner_count": owner_count,
        "trustline_count": trustline_count,
        "tx_count_30d": total_recent_txs,
        "active_days_30d": active_days,
        "lookback_days": lookback_days,
        # Charlie ruling 2026-09-21 Mon PM: the pulse chart's "Last 30
        # days" label is FALSE for busy accounts. We fetch at most
        # MAX_TX_PAGES × TX_PAGE_LIMIT tx envelopes; a whale with 1000+
        # tx/day fills that quota in <1 day, so the 29 leading zero
        # buckets in `pulse` reflect the FETCH CAP, not real
        # inactivity. Expose the real span (oldest fetched tx → now)
        # + a cap flag so the template can label honestly.
        # The effective fetch cap is HIGH_RATE for exchange-scale
        # wallets, MAX for everyone else — we report the value that
        # actually applied so the label matches what the user sees.
        "tx_fetch_cap": (HIGH_RATE_MAX_TX_PAGES * TX_PAGE_LIMIT
                        if len(txs) > MAX_TX_PAGES * TX_PAGE_LIMIT
                        else MAX_TX_PAGES * TX_PAGE_LIMIT),
        "tx_fetch_capped": (
            len(txs) >= HIGH_RATE_MAX_TX_PAGES * TX_PAGE_LIMIT
            or (len(txs) >= MAX_TX_PAGES * TX_PAGE_LIMIT
                and len(txs) < HIGH_RATE_MAX_TX_PAGES * TX_PAGE_LIMIT
                and (_tx_actual_span_seconds(txs) or 0) < 86400)
        ),
        "tx_actual_span_days": (_tx_actual_span_seconds(txs) / 86400.0) if _tx_actual_span_seconds(txs) is not None else None,
        "tx_actual_span_label": _tx_actual_span_label(_tx_actual_span_seconds(txs)),
        "last_seen": last_seen,
        "top_counterparty_label": top_label,
        "top_counterparty_addr": top_addr_full,
        "pulse": pulse,
        "nodes": nodes,
        # The anchor every USD figure on this render was converted at, and
        # when it was sampled. Rendered as a caption under the graph so a
        # dollar amount is never presented as a property of the transfer.
        "usd_rate": usd_prov["rate"],
        "usd_rate_as_of_hhmm": usd_prov["as_of_hhmm"],
        "tx_sample_size": len(txs),
        "holdings": holdings_token,
        "holdings_lp": holdings_lp,
        "amm_positions": amm_positions,
        "amm_total_xrp": amm_total_xrp,
        "amm_24h_fees_xrp": amm_24h_fees_xrp,
        "amm_blended_apr": amm_blended_apr,
        "pool_flow": pool_flow,
        "whale_flag": _fetch_whale_flag(address),
        "tokens_issued": tokens_issued,
        "escrows": escrows,
        "offers": offers,
        "mpt_holdings": mpt_holdings,
        "capabilities": capabilities,
        "sourcing": page_sourcing,
    }


def fetch_wallet_data_cached(address, lookback_days=LOOKBACK_DAYS, ttl=None):
    ttl = ttl if ttl is not None else CACHE_TTL
    key = (address, lookback_days)
    now = time.time()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and (now - cached[0]) < ttl:
            data = dict(cached[1])
            data["cached_age_seconds"] = round(now - cached[0], 1)
            return data
        fresh = fetch_wallet_data(address, lookback_days)
        _cache[key] = (now, fresh)
        result = dict(fresh)
        result["cached_age_seconds"] = 0.0
        return result


if __name__ == "__main__":
    import sys
    addr = sys.argv[1] if len(sys.argv) > 1 else "rwietsevLFg8XSmG3bEZzFein1g8RBqWDZ"
    print(f"fetching {addr}...")
    t0 = time.time()
    data = fetch_wallet_data(addr)
    elapsed = time.time() - t0
    print(f"  fetched in {elapsed:.1f}s")
    if data.get("error"):
        print(f"  ERROR: {data['error']}")
        sys.exit(1)
    print(f"  sourcing: {data.get('sourcing')}")
    print(f"  balance: {data['balance_xrp']:,.2f} XRP")
    print(f"  reserved: {data['reserved_xrp']:.2f} XRP ({data['pct_locked']*100:.2f}% locked)")
    print(f"  trustlines: {data['trustline_count']}")
    print(f"  tx sample: {data['tx_sample_size']}")
    print(f"  30d txs: {data['tx_count_30d']} · active days: {data['active_days_30d']}/{data['lookback_days']}")
    print(f"  last seen: {data['last_seen']}")
    print(f"  pulse: {data['pulse']}")
    print(f"  nodes ({len(data['nodes'])}):")
    for n in data["nodes"]:
        flag = f" [NEW · {n['firstSeenDays']}d]" if "firstSeenDays" in n else ""
        print(f"    {n['type']:9s} {n['name'][:30]:30s} ang={n['ang']:+6.1f} w={n['w']:.2f} pct={n['pct']:5.1f}%{flag}")
