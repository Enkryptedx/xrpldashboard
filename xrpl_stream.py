"""
Long-lived XRPL WebSocket subscriber. One connection, multiple handlers.

Active handlers:
    amm_create_handler   — AMMCreate txns → amm_index_incremental.json
                           (separate from bootstrap scan output to avoid
                           write races with scan_all_amms.py)
    whale_handler        — large XRP transfers + watchlisted accounts →
                           events.db (see WHALE_WATCH.md)
    token_event_handler  — token Payments + AMM deposit/withdraw →
                           volumes.db hourly buckets (see TOKEN_ECONOMY.md
                           Phase 0; volume_xrp is a 0.0 placeholder until
                           token_prices.py exists)
    new_token_handler    — TrustSet to an unseen (currency, issuer) →
                           log + state["seen_tokens"]

Run as a long-running background process. Reconnects with exponential
backoff on disconnect.

Usage:
    SSL_CERT_FILE=$(python -m certifi) python xrpl_stream.py

Outputs (next to this script):
    amm_index_incremental.json   — AMMs created since stream start
    events.db / volumes.db       — sqlite stores (init via init_dbs.py)
    xrpl_stream.log              — progress log + reconnect events
    xrpl_stream_state.json       — last seen ledger_index, counters,
                                   seen-tokens index
"""

from xrpl.clients import WebsocketClient
from xrpl.models.requests import Subscribe, StreamParameter, ServerInfo, Ledger
from datetime import datetime, timezone
import certifi
import json
import os
import sqlite3
import sys
import threading
import socket
import time

import db as pgbridge
import stream_watchdog
import stream_backfill

# Default to certifi's CA bundle if the env doesn't already point somewhere.
# Without this, wss:// connections fail on stock macOS Python with a cert
# verification error.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

XRPL_WS_NODE = os.environ.get("XRPL_LOCAL_WS_NODE", "wss://s2.ripple.com")
_HOST_LABEL = socket.gethostname()
RECONNECT_BACKOFF_BASE = 2.0
RECONNECT_BACKOFF_MAX = 60.0
HEARTBEAT_EVERY_SECONDS = 300   # write a heartbeat log line every 5 min
STATE_SAVE_EVERY_SECONDS = 60   # persist counters to disk every minute
# Watchdog knobs. The decision itself lives in stream_watchdog.py (pure, no
# third-party imports) so it is testable without a socket or a node; these
# names stay here because the rest of this file and its logs read them.
#
# IDLE_KILL_SECONDS was raised from 90s → 180s on 2026-09-08 after 2 benign
# restarts (Sep 07 18:58Z, Sep 08 13:58Z) traced to rippled consensus-`establish`
# phases legitimately quieting the tx-subscribe channel for 100-150s.
# Ledger-stream subscription (proper fix, adds ~4s heartbeat) queued for
# post-freeze — see triage/WATCHDOG_V2_PLAN.md.
#
# STARTUP grace added 2026-12-09: the watchdog exited 180s after a `subscribe`
# ack with ZERO stream messages, because last_msg_at is seeded at connect and
# the node had not begun publishing yet (06:47:51Z; same 3m00s shape on Nov 11
# and twice on Nov 14). All three are env-overridable and clamped — see
# stream_watchdog.py for the bounds and why both of them are required.
WATCHDOG = stream_watchdog.SETTINGS
IDLE_KILL_SECONDS = WATCHDOG.idle_kill_seconds              # default 180
WATCHDOG_STARTUP_GRACE_SECONDS = WATCHDOG.startup_grace_seconds  # default 600
WATCHDOG_MIN_MESSAGES = WATCHDOG.min_messages               # default 5
WATCHDOG_TICK_SECONDS = 10      # how often the watchdog checks for idle
WATCHDOG_GRACE_LOG_EVERY_SECONDS = 60   # throttle the "still in grace" line

HERE = os.path.dirname(os.path.abspath(__file__))
INCREMENTAL_AMM_PATH = os.path.join(HERE, "amm_index_incremental.json")
STATE_PATH = os.path.join(HERE, "xrpl_stream_state.json")
LOG_PATH = os.path.join(HERE, "xrpl_stream.log")
EVENTS_DB_PATH = os.path.join(HERE, "events.db")
VOLUMES_DB_PATH = os.path.join(HERE, "volumes.db")
NAMED_ACCOUNTS_PATH = os.path.join(HERE, "named_accounts.json")
AMM_RANKED_PATH = os.path.join(HERE, "amm_ranked.json")

# Conservative threshold locked in WHALE_WATCH.md. Override via env if the
# feed is too sparse — never tighten without a public note.
WHALE_XRP_THRESHOLD_DROPS = int(
    float(os.environ.get("WHALE_XRP_THRESHOLD_XRP", "50000")) * 1_000_000
)

# Long-lived sqlite connections. WAL mode lets the dashboard read these
# files while the stream is writing. autocommit (isolation_level=None) keeps
# writes flushing immediately so a crash loses at most the in-flight tx.
def _open_db(path):
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


_events_conn = _open_db(EVENTS_DB_PATH)
_volumes_conn = _open_db(VOLUMES_DB_PATH)

# Idempotent SQLite migration: add magnitude_xrp_drops to amm_pool_events for
# existing installs. Fresh installs get the column via init_dbs.py EVENTS_SCHEMA.
# SQLite has no ADD COLUMN IF NOT EXISTS, so we swallow the "duplicate column"
# OperationalError on re-run.
try:
    _events_conn.execute(
        "ALTER TABLE amm_pool_events ADD COLUMN magnitude_xrp_drops INTEGER"
    )
except sqlite3.OperationalError:
    pass


def _load_named_accounts():
    if not os.path.exists(NAMED_ACCOUNTS_PATH):
        return {}
    try:
        with open(NAMED_ACCOUNTS_PATH) as f:
            return json.load(f) or {}
    except Exception as e:
        print(f"WARN named_accounts load failed: {e}", file=sys.stderr)
        return {}


NAMED_ACCOUNTS = _load_named_accounts()


def _load_treasury_watch():
    """Addresses whose EVERY payment is recorded regardless of size, taken
    from institutional_treasuries.WALLETS itself -- not by copying them into
    named_accounts.json, which would also label them on /whales and the
    homepage (owner 2026-10-20). Until this existed the /institutional card
    could only show moves above WHALE_XRP_THRESHOLD_XRP: a 10 XRP internal
    transfer between two treasury wallets on 2026-10-20 was never captured.
    Import failure degrades to an empty set, never a crash: the stream must
    keep running even if the treasury module is broken."""
    try:
        from institutional_treasuries import WALLETS
        return frozenset(a for a, _label in WALLETS if a)
    except Exception as e:  # noqa: BLE001
        print(f"WARN treasury watch load failed: {e}", file=sys.stderr)
        return frozenset()


TREASURY_WATCH = _load_treasury_watch()
_NAMED_ACCOUNTS_MTIME = (
    os.path.getmtime(NAMED_ACCOUNTS_PATH)
    if os.path.exists(NAMED_ACCOUNTS_PATH) else 0
)
_NAMED_ACCOUNTS_LAST_CHECK = 0.0
_NAMED_ACCOUNTS_CHECK_INTERVAL_S = 10


def _maybe_reload_named_accounts():
    """Cheap mtime-based hot reload of named_accounts.json — picks up new
    watchlist entries within ~10s of the file changing, no restart required.
    Auditor 2026-05-12: workers used to load this once at boot, so editing
    the JSON had no effect until launchctl kickstart."""
    global NAMED_ACCOUNTS, _NAMED_ACCOUNTS_MTIME, _NAMED_ACCOUNTS_LAST_CHECK
    now = time.time()
    if now - _NAMED_ACCOUNTS_LAST_CHECK < _NAMED_ACCOUNTS_CHECK_INTERVAL_S:
        return
    _NAMED_ACCOUNTS_LAST_CHECK = now
    if not os.path.exists(NAMED_ACCOUNTS_PATH):
        return
    try:
        mtime = os.path.getmtime(NAMED_ACCOUNTS_PATH)
    except OSError:
        return
    if mtime == _NAMED_ACCOUNTS_MTIME:
        return
    new_named = _load_named_accounts()
    added = len(set(new_named) - set(NAMED_ACCOUNTS))
    removed = len(set(NAMED_ACCOUNTS) - set(new_named))
    NAMED_ACCOUNTS = new_named
    _NAMED_ACCOUNTS_MTIME = mtime
    log(f"named_accounts hot-reload: {len(NAMED_ACCOUNTS)} entries "
        f"(+{added} / -{removed})")


_SEEN_TOKEN_SET = None  # lazily populated from state["seen_tokens"]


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
        log(f"WARN failed to load {path}: {e}")
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def extract_tx(msg):
    """
    Stream messages have shifted shape across xrpl-py / rippled api versions.
    The tx body might live under 'transaction' or 'tx_json'. Normalise.
    """
    return msg.get("transaction") or msg.get("tx_json") or {}


# ---------------------------------------------------------------------------
# Handlers — pure functions of (message, state). Each returns None.
# Add new ones to HANDLERS at the bottom.
# ---------------------------------------------------------------------------

def amm_create_handler(msg, state):
    tx = extract_tx(msg)
    if tx.get("TransactionType") != "AMMCreate":
        return
    if msg.get("validated") is False:
        # Only count validated txns. Belt-and-suspenders — the 'transactions'
        # stream is supposed to be validated-only, but be explicit.
        return

    asset = tx.get("Amount") or tx.get("Asset")
    asset2 = tx.get("Amount2") or tx.get("Asset2")
    fee = tx.get("TradingFee")
    account = tx.get("Account")
    tx_hash = msg.get("hash") or tx.get("hash")
    ledger = msg.get("ledger_index") or tx.get("ledger_index")

    # Resolve the new AMM's account from transaction metadata where available.
    # (The AMM gets its own account; the tx 'Account' is the creator, not the
    # AMM. We may not have the AMM account directly in the stream message —
    # it ends up in metadata.AffectedNodes. Capture what we can and mark
    # for later resolution.)
    new_amm = {
        "tx_hash": tx_hash,
        "ledger_index": ledger,
        "creator_account": account,
        "asset": asset,
        "asset2": asset2,
        "trading_fee": fee,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }

    incremental = load_json(INCREMENTAL_AMM_PATH, [])
    # Dedup by tx_hash (in case the stream re-delivers).
    if any(a.get("tx_hash") == tx_hash for a in incremental):
        return
    incremental.append(new_amm)
    save_json(INCREMENTAL_AMM_PATH, incremental)

    state["amm_creates_seen"] = state.get("amm_creates_seen", 0) + 1
    log(f"new AMM detected: tx={tx_hash[:12]}... ledger={ledger} "
        f"by {account} (total since start: {state['amm_creates_seen']})")


def whale_handler(msg, state):
    """Large XRP transfers + any tx involving a watchlisted account → events.db.

    Three event categories per WHALE_WATCH.md:
      'large_xfer' — XRP Payment ≥ WHALE_XRP_THRESHOLD_DROPS
      'tagged'    — any tx whose Account or Destination is in NAMED_ACCOUNTS
                    or in TREASURY_WATCH (institutional_treasuries.WALLETS)
      'trustset'  — TrustSet from a watchlisted account (large-balance filter
                    deferred — needs an extra balance lookup per source)
    """
    _maybe_reload_named_accounts()
    tx = extract_tx(msg)
    ttype = tx.get("TransactionType")
    if not ttype:
        return
    tx_hash = msg.get("hash") or tx.get("hash")
    ledger = msg.get("ledger_index") or tx.get("ledger_index")
    if not tx_hash or not ledger:
        return

    from_addr = tx.get("Account")
    to_addr = tx.get("Destination")
    event_type = None
    amount_drops = None
    currency = None
    issuer = None

    # Resolve "what actually moved" for a Payment.
    #   - delivered_amount (in meta) is the post-tx truth when present:
    #       * string  → XRP delivered, in drops
    #       * dict    → token delivered (currency/issuer/value)
    #   - When delivered_amount is absent, that means either:
    #       * pure same-currency XRP payment → Amount/DeliverMax IS the truth
    #       * non-Payment tx                  → no amount applies
    #   - Critically: if SendMax is present, this is a cross-currency payment
    #     and Amount/DeliverMax is only the upper bound — never use it as the
    #     amount. delivered_amount is the only valid source in that case.
    def _resolved_amount():
        delivered_in_meta = (msg.get("meta") or {}).get("delivered_amount")
        if delivered_in_meta is not None:
            return delivered_in_meta
        if "SendMax" in tx:
            return None
        return tx.get("Amount") or tx.get("DeliverMax")

    payment_amount = _resolved_amount() if ttype == "Payment" else None
    tx_succeeded = msg.get("engine_result") == "tesSUCCESS"

    if ttype == "Payment" and tx_succeeded and isinstance(payment_amount, str):
        try:
            drops = int(payment_amount)
        except ValueError:
            drops = 0
        if drops >= WHALE_XRP_THRESHOLD_DROPS:
            event_type = "large_xfer"
            amount_drops = drops
            currency = "XRP"

    if event_type is None and (
        from_addr in NAMED_ACCOUNTS or to_addr in NAMED_ACCOUNTS
        or from_addr in TREASURY_WATCH or to_addr in TREASURY_WATCH
    ):
        event_type = "tagged"
        if isinstance(payment_amount, str):
            try:
                amount_drops = int(payment_amount)
                currency = "XRP"
            except ValueError:
                pass
        elif isinstance(payment_amount, dict):
            currency = payment_amount.get("currency")
            issuer = payment_amount.get("issuer")
            # Token amount is a decimal string; not convertible to drops.
            # Leave amount_drops NULL and let the renderer pull `value` from
            # raw_json. We still record currency + issuer for indexing.

    if event_type is None and ttype == "TrustSet" and from_addr in NAMED_ACCOUNTS:
        limit = tx.get("LimitAmount") or {}
        if isinstance(limit, dict):
            currency = limit.get("currency")
            issuer = limit.get("issuer")
        event_type = "trustset"

    if event_type is None:
        return

    now_ts = int(time.time())
    raw_json = json.dumps(msg, default=str)
    try:
        _events_conn.execute(
            "INSERT OR IGNORE INTO events "
            "(tx_hash, ledger_index, ts, type, from_addr, to_addr, "
            " amount_drops, currency, issuer, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tx_hash, ledger, now_ts, event_type,
                from_addr, to_addr, amount_drops, currency, issuer,
                raw_json,
            ),
        )
    except Exception as e:
        log(f"whale_handler db error: {e}")
        return

    pgbridge.write_event(
        tx_hash, ledger, now_ts, event_type,
        from_addr, to_addr, amount_drops, currency, issuer, raw_json,
    )

    state["whale_events_seen"] = state.get("whale_events_seen", 0) + 1


# In-process XRP-per-token price cache, refreshed from the token_prices
# table populated by rank_amms → token_prices.py (dust-gated at
# MIN_POOL_XRP_RESERVE per that module's editorial floor). Absent price
# is the deliberate signal — write 0.0, never fabricate.
_TOKEN_PRICE_CACHE = {}
_TOKEN_PRICE_CACHE_LAST_REFRESH = 0.0
_TOKEN_PRICE_CACHE_TTL_SECS = 300  # 5 min

# Hard sanity ceiling on per-leg XRP-equivalent. 1e11 XRP = total XRPL
# supply (100B). Any leg computing above this is definitionally impossible
# and gets skipped with a log line so we can see if the ceiling ever fires
# in normal operation. Codified 2026-07-03 after Gate 4 exposed 1.66e+95
# writes from max-IOU-exponent Amount.value leaks.
_XRP_DELTA_CEILING = 1e11
_XRP_DELTA_CEILING_HITS = 0


def _refresh_token_price_cache_if_stale():
    """Reload _TOKEN_PRICE_CACHE from token_prices if TTL expired. Records
    a walker_health row so the /walker_health page tracks this refresher.
    Safe to call every event — the TTL check is the throttle."""
    global _TOKEN_PRICE_CACHE, _TOKEN_PRICE_CACHE_LAST_REFRESH
    now = time.time()
    if now - _TOKEN_PRICE_CACHE_LAST_REFRESH < _TOKEN_PRICE_CACHE_TTL_SECS:
        return
    pgbridge.write_walker_health_start(
        "token_price_ratio_cache",
        cadence_seconds=_TOKEN_PRICE_CACHE_TTL_SECS,
    )
    try:
        fresh = pgbridge.read_token_prices_map() or {}
        _TOKEN_PRICE_CACHE = fresh
        _TOKEN_PRICE_CACHE_LAST_REFRESH = now
        pgbridge.write_walker_health_end(
            "token_price_ratio_cache",
            ok=True,
            message=f"loaded {len(fresh)} priced tokens",
        )
    except Exception as e:
        pgbridge.write_walker_health_end(
            "token_price_ratio_cache",
            ok=False,
            message=str(e)[:200],
        )


def _payment_xrp_delta(cur, iss, amount_value):
    """Return the XRP-equivalent for a Payment leg, or 0.0 when the pair
    has no priced row (no XRP pool above the dust gate). 0.0 is the honest
    signal — never fabricate a value from stale or derived data.

    Skip and log any leg whose computed xrp_delta > _XRP_DELTA_CEILING
    (100B XRP = total supply). That upper bound is definitionally
    impossible and typically comes from max-IOU-exponent limit shapes
    that leaked past the delivered-amount check."""
    global _XRP_DELTA_CEILING_HITS
    if amount_value is None:
        return 0.0
    price = _TOKEN_PRICE_CACHE.get((cur, iss))
    if price is None:
        return 0.0
    try:
        delta = float(amount_value) * float(price)
    except (TypeError, ValueError):
        return 0.0
    if delta > _XRP_DELTA_CEILING or delta < 0.0:
        _XRP_DELTA_CEILING_HITS += 1
        log(
            f"xrp_delta ceiling: cur={cur} iss={iss[:12]}... "
            f"value={amount_value} price={price} delta={delta:.3e} skipped"
        )
        return 0.0
    return delta


_PATH_TYPE_AMM = "AMM"
_PATH_TYPE_CLOB = "CLOB"
_PATH_TYPE_MIXED = "MIXED"
_PATH_TYPE_DIRECT = "DIRECT"
_PATH_TYPE_AMM_LP = "AMM_LP"
_PATH_TYPE_UNKNOWN = "UNKNOWN"


def classify_payment_path(meta, amm_account_set):
    """Return path_type ∈ {AMM, CLOB, MIXED, DIRECT, UNKNOWN} for a Payment.

    Walks meta.AffectedNodes:
      - LedgerEntryType == "AMM" (created/modified/deleted) → AMM touched
      - LedgerEntryType == "Offer" (created/modified/deleted) → CLOB touched
      - LedgerEntryType == "AccountRoot" whose Account is in
        amm_account_set → AMM touched (fallback for AMM shapes that don't
        surface a dedicated AMM ledger entry, or AMM account as an
        intermediate hop)

    Returns:
      - MIXED if both AMM and CLOB flags set
      - AMM  / CLOB if exactly one flag set
      - DIRECT if AffectedNodes present but no AMM/Offer nodes (plain
        wallet-to-wallet or issuer-to-holder transfer with no routing)
      - UNKNOWN if meta is missing or malformed (never guessed as DIRECT)

    Codified 2026-08-02 per docs/FLOOR_RERUN_2026-08.md — the
    denominator statement for value-weighted CLOB/AMM share analysis.
    """
    if not isinstance(meta, dict) or "AffectedNodes" not in meta:
        return _PATH_TYPE_UNKNOWN
    nodes = meta.get("AffectedNodes") or []
    if not isinstance(nodes, list):
        return _PATH_TYPE_UNKNOWN
    saw_amm = False
    saw_clob = False
    for node in nodes:
        if not isinstance(node, dict):
            continue
        for change_type in ("CreatedNode", "ModifiedNode", "DeletedNode"):
            entry = node.get(change_type)
            if not isinstance(entry, dict):
                continue
            let = entry.get("LedgerEntryType")
            if let == "AMM":
                saw_amm = True
            elif let == "Offer":
                saw_clob = True
            elif let == "AccountRoot" and amm_account_set:
                fields = entry.get("FinalFields") or entry.get("NewFields") or {}
                if isinstance(fields, dict):
                    acct = fields.get("Account")
                    if acct and acct in amm_account_set:
                        saw_amm = True
    if saw_amm and saw_clob:
        return _PATH_TYPE_MIXED
    if saw_amm:
        return _PATH_TYPE_AMM
    if saw_clob:
        return _PATH_TYPE_CLOB
    return _PATH_TYPE_DIRECT


def token_event_handler(msg, state):
    """Token Payments + AMM deposit/withdraw → volumes.db hourly buckets.

    Payments: read the TRUE delivered amount, look up XRP-per-token in
    the cached token_prices map, write both trade_count += 1 and
    volume_xrp += (delivered × price). When no priced row exists for the
    pair (thin pool or no XRP pool), volume_xrp += 0.0 — the deliberate
    absence signal from token_prices.py.

    Amount source discipline (same as whale_handler._resolved_amount):
      - meta.delivered_amount when present (post-tx truth, respects
        tfPartialPayment; the ONLY correct value for cross-currency)
      - else Amount / DeliverMax when SendMax is absent
      - if SendMax is set and delivered_amount is missing → skip
        (Amount is only an upper bound, using it fabricates value)

    Also gated by _payment_xrp_delta's 100B-XRP ceiling for defense in
    depth against max-IOU-exponent leaks. Codified after Gate 4 caught
    1.66e+95 XRP writes with the naive Amount.value path.

    AMM deposit/withdraw: still counts as one trade per token side, but
    volume_xrp += 0.0 (Asset/Asset2 identify the pair without carrying
    a per-leg amount; pricing those is deferred).

    Path-tagging (2026-08-02): each Postgres row now carries a path_type
    ∈ {AMM, CLOB, MIXED, DIRECT, AMM_LP, UNKNOWN} classifying the
    settlement venue. Rows written before this ship stay NULL (past isn't
    taggable). The SQLite mirror at volumes.db stays as an untagged
    aggregate for now (its readers — /tokens, /token — don't need the
    breakdown; Postgres is the floor-analysis source-of-truth).

    Scope statement for the floor analysis denominator: this handler
    captures IOU-token Payment settlements (both currency + issuer
    non-XRP) plus AMM liquidity ops (AMMDeposit/AMMWithdraw, tagged
    AMM_LP with volume_xrp=0). It does NOT capture pure DEX OfferCreate
    fills that never became a Payment — that's a deliberate deferred
    ship, not a silent gap. Any downstream floor-share computation
    should filter path_type IN ('AMM','CLOB','MIXED') to exclude
    non-trading rows (DIRECT transfers, AMM_LP liquidity ops).
    """
    tx = extract_tx(msg)
    ttype = tx.get("TransactionType")

    entries = []  # list of (cur, iss, xrp_delta, path_type)
    if ttype == "Payment":
        delivered = (msg.get("meta") or {}).get("delivered_amount")
        if delivered is not None:
            amount = delivered
        elif "SendMax" in tx:
            amount = None  # cross-currency w/o delivered_amount → skip
        else:
            amount = tx.get("Amount") or tx.get("DeliverMax")
        if isinstance(amount, dict):
            cur = amount.get("currency")
            iss = amount.get("issuer")
            val = amount.get("value")
            if cur and iss:
                _refresh_token_price_cache_if_stale()
                path_type = classify_payment_path(
                    msg.get("meta") or {},
                    _AMM_ACCOUNT_SET or set(),
                )
                entries.append(
                    (cur, iss, _payment_xrp_delta(cur, iss, val), path_type)
                )
    elif ttype in ("AMMDeposit", "AMMWithdraw"):
        for key in ("Asset", "Asset2"):
            asset = tx.get(key) or {}
            if isinstance(asset, dict):
                cur = asset.get("currency")
                iss = asset.get("issuer")
                if cur and cur != "XRP" and iss:
                    entries.append((cur, iss, 0.0, _PATH_TYPE_AMM_LP))

    if not entries:
        return

    hour_bucket = int(time.time() // 3600)
    try:
        for cur, iss, xrp_delta, _path_type in entries:
            _volumes_conn.execute(
                "INSERT INTO token_volume "
                "(currency, issuer, hour_bucket, volume_xrp, trade_count) "
                "VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(currency, issuer, hour_bucket) DO UPDATE SET "
                "trade_count = trade_count + 1, "
                "volume_xrp = volume_xrp + excluded.volume_xrp",
                (cur, iss, hour_bucket, xrp_delta),
            )
    except Exception as e:
        log(f"token_event_handler db error: {e}")
        return

    for cur, iss, xrp_delta, path_type in entries:
        pgbridge.upsert_token_volume(
            cur, iss, hour_bucket, path_type,
            trade_delta=1, volume_xrp_delta=xrp_delta,
        )

    state["token_events_seen"] = state.get("token_events_seen", 0) + len(entries)


def new_token_handler(msg, state):
    """First-seen detection for (currency, issuer) pairs via TrustSet.

    Maintains an in-memory set across the run, persisted as a list in
    state["seen_tokens"] so restarts don't re-fire on every known token.
    Persistence to a real token_index.json is deferred to token_catalog.py.
    """
    global _SEEN_TOKEN_SET
    tx = extract_tx(msg)
    if tx.get("TransactionType") != "TrustSet":
        return
    limit = tx.get("LimitAmount") or {}
    if not isinstance(limit, dict):
        return
    cur = limit.get("currency")
    iss = limit.get("issuer")
    if not cur or not iss:
        return
    key = f"{cur}:{iss}"

    if _SEEN_TOKEN_SET is None:
        _SEEN_TOKEN_SET = set(state.get("seen_tokens", []))

    if key in _SEEN_TOKEN_SET:
        return
    _SEEN_TOKEN_SET.add(key)
    state.setdefault("seen_tokens", []).append(key)
    log(f"new token detected: {key}")
    state["new_tokens_seen"] = state.get("new_tokens_seen", 0) + 1


_PULSE_INSERTS_SINCE_PRUNE = 0
PULSE_CAP_ROWS = 1500
PULSE_PRUNE_EVERY = 200


def pulse_handler(msg, _state):
    """Every successful Payment → tx_pulse ring buffer in events.db.

    Powers the homepage globe. Captures any size, any currency — the globe
    represents the whole ledger, not just whale activity. Periodically
    prunes the table to PULSE_CAP_ROWS so growth stays bounded.
    """
    global _PULSE_INSERTS_SINCE_PRUNE

    tx = extract_tx(msg)
    if tx.get("TransactionType") != "Payment":
        return
    if msg.get("engine_result") != "tesSUCCESS":
        return

    delivered = (msg.get("meta") or {}).get("delivered_amount")
    if delivered is None and "SendMax" not in tx:
        delivered = tx.get("Amount") or tx.get("DeliverMax")

    amount_drops = None
    currency = None
    if isinstance(delivered, str):
        try:
            amount_drops = int(delivered)
            currency = "XRP"
        except ValueError:
            return
    elif isinstance(delivered, dict):
        currency = delivered.get("currency")
    else:
        return

    try:
        _events_conn.execute(
            "INSERT INTO tx_pulse (ts, amount_drops, currency) VALUES (?, ?, ?)",
            (int(time.time()), amount_drops, currency),
        )
    except Exception as e:
        log(f"pulse_handler db error: {e}")
        return

    _PULSE_INSERTS_SINCE_PRUNE += 1
    if _PULSE_INSERTS_SINCE_PRUNE >= PULSE_PRUNE_EVERY:
        _PULSE_INSERTS_SINCE_PRUNE = 0
        try:
            _events_conn.execute(
                "DELETE FROM tx_pulse WHERE id <= "
                "(SELECT MAX(id) - ? FROM tx_pulse)",
                (PULSE_CAP_ROWS,),
            )
        except Exception as e:
            log(f"pulse_handler prune error: {e}")


# ---------------------------------------------------------------------------
# AMM-pool activity → events.db / amm_pool_events
# Powers the live constellation comets on /pools. We watch any tx whose
# metadata touches a known AMM account (loaded from amm_ranked.json) and
# label it deposit / withdraw / swap. Caps at AMM_POOL_CAP_ROWS like tx_pulse.
# ---------------------------------------------------------------------------

_AMM_ACCOUNT_SET = None
_AMM_ACCOUNT_SET_LAST_RELOAD = 0.0
_AMM_ACCOUNT_SET_RELOAD_INTERVAL_S = 60
_AMM_ACCOUNT_SET_SNAPSHOT_TS = None
_AMM_POOL_INSERTS_SINCE_PRUNE = 0
AMM_POOL_CAP_ROWS = 5000
AMM_POOL_PRUNE_EVERY = 250


def _load_amm_account_set():
    """Populate the watched AMM account set. Prefers Postgres so the Render
    worker (where amm_ranked.json is gitignored and absent) still sees the
    Mac ranker's snapshot. Falls back to the local file when PG is empty or
    unavailable."""
    global _AMM_ACCOUNT_SET, _AMM_ACCOUNT_SET_LAST_RELOAD, _AMM_ACCOUNT_SET_SNAPSHOT_TS
    accounts = set()
    if pgbridge.pg_available():
        try:
            # Cheap freshness probe first: one row (MAX(snapshot_ts)). The
            # ranker rewrites the table hourly, so 59 of every 60 reloads
            # can stop here. Neon egress finding 2026-09-30.
            snap = pgbridge.read_amm_snapshot_ts()
            if (snap is not None and _AMM_ACCOUNT_SET is not None
                    and snap == _AMM_ACCOUNT_SET_SNAPSHOT_TS):
                _AMM_ACCOUNT_SET_LAST_RELOAD = time.time()
                return
            accounts, snap = pgbridge.read_amm_account_set()
            if accounts:
                _AMM_ACCOUNT_SET_SNAPSHOT_TS = snap
                log(f"amm_pool_event_handler: tracking {len(accounts)} "
                    f"AMM accounts (postgres, snapshot_ts={snap})")
        except Exception as e:
            log(f"amm_pool_event_handler: pg load failed ({e}); "
                f"falling back to file")
            accounts = set()
    if not accounts:
        pools = load_json(AMM_RANKED_PATH, [])
        accounts = {
            p.get("amm_account") for p in pools if p.get("amm_account")
        }
        log(f"amm_pool_event_handler: tracking {len(accounts)} "
            f"AMM accounts (file)")
    _AMM_ACCOUNT_SET = accounts
    _AMM_ACCOUNT_SET_LAST_RELOAD = time.time()


def _maybe_reload_amm_account_set():
    """Refresh the watched-AMM set every minute. Without this the worker
    silently missed any AMM created after boot — the ranker would record
    the new pool in amm_ranked_pools, but the in-process set stayed frozen
    until launchctl kickstart. Auditor flagged 2026-05-12."""
    global _AMM_ACCOUNT_SET
    if _AMM_ACCOUNT_SET is None:
        _load_amm_account_set()
        return
    if time.time() - _AMM_ACCOUNT_SET_LAST_RELOAD < _AMM_ACCOUNT_SET_RELOAD_INTERVAL_S:
        return
    prev = _AMM_ACCOUNT_SET
    _load_amm_account_set()
    added = len(_AMM_ACCOUNT_SET - prev)
    removed = len(prev - _AMM_ACCOUNT_SET)
    if added or removed:
        log(f"amm_account_set hot-reload: {len(_AMM_ACCOUNT_SET)} entries "
            f"(+{added} / -{removed})")


def _extract_amm_xrp_delta_drops(affected_nodes, amm_account):
    """XRP-side balance delta for the AMM's AccountRoot in this tx, in drops.

    Returns absolute |Balance_final - Balance_prev| as a positive int. Returns
    None for IOU/IOU AMMs (no XRP Balance field), for events that touched the
    AccountRoot without moving its Balance (single-sided IOU events on mixed
    pools), and for parse errors.

    Single helper works for all four event types (AMMDeposit, AMMWithdraw,
    Payment-through-AMM, OfferCreate-against-AMM) because the AMM's XRP
    AccountRoot Balance always shifts by the swap/deposit/withdraw amount,
    regardless of which tx type triggered it.
    """
    for node in affected_nodes:
        wrapper = (node.get("ModifiedNode")
                   or node.get("CreatedNode")
                   or node.get("DeletedNode"))
        if not wrapper:
            continue
        if wrapper.get("LedgerEntryType") != "AccountRoot":
            continue
        final = wrapper.get("FinalFields") or {}
        new = wrapper.get("NewFields") or {}
        acct = final.get("Account") or new.get("Account")
        if acct != amm_account:
            continue

        prev = wrapper.get("PreviousFields") or {}
        final_bal_str = final.get("Balance")
        prev_bal_str = prev.get("Balance")

        if final_bal_str is not None and prev_bal_str is not None:
            try:
                return abs(int(final_bal_str) - int(prev_bal_str))
            except (TypeError, ValueError):
                return None

        if new.get("Balance") is not None:
            try:
                return abs(int(new["Balance"]))
            except (TypeError, ValueError):
                return None

        return None

    return None


def amm_pool_event_handler(msg, state):
    """Per-pool AMM activity → amm_pool_events ring buffer in events.db.

    Watches AMMDeposit, AMMWithdraw, Payment (swap-through-AMM), and
    OfferCreate (offer-filled-by-AMM). Matches by walking AffectedNodes
    for an AccountRoot whose Account is in our known AMM set. Any tx that
    doesn't touch a tracked AMM is ignored.
    """
    global _AMM_ACCOUNT_SET, _AMM_POOL_INSERTS_SINCE_PRUNE

    _maybe_reload_amm_account_set()
    if not _AMM_ACCOUNT_SET:
        return
    if msg.get("engine_result") != "tesSUCCESS":
        return

    tx = extract_tx(msg)
    ttype = tx.get("TransactionType")
    if ttype not in ("AMMDeposit", "AMMWithdraw", "Payment", "OfferCreate"):
        return

    affected = (msg.get("meta") or {}).get("AffectedNodes") or []
    matched_account = None
    for node in affected:
        wrapper = (node.get("ModifiedNode")
                   or node.get("CreatedNode")
                   or node.get("DeletedNode"))
        if not wrapper:
            continue
        if wrapper.get("LedgerEntryType") != "AccountRoot":
            continue
        fields = (wrapper.get("FinalFields")
                  or wrapper.get("NewFields")
                  or {})
        acct = fields.get("Account")
        if acct and acct in _AMM_ACCOUNT_SET:
            matched_account = acct
            break

    if not matched_account:
        return

    if ttype == "AMMDeposit":
        event_type = "deposit"
    elif ttype == "AMMWithdraw":
        event_type = "withdraw"
    else:
        event_type = "swap"

    mag_drops = _extract_amm_xrp_delta_drops(affected, matched_account)

    now_ts = int(time.time())
    try:
        _events_conn.execute(
            "INSERT INTO amm_pool_events "
            "(ts, amm_account, event_type, magnitude_xrp_drops) "
            "VALUES (?, ?, ?, ?)",
            (now_ts, matched_account, event_type, mag_drops),
        )
    except Exception as e:
        log(f"amm_pool_event_handler db error: {e}")
        return

    pgbridge.write_amm_pool_event(now_ts, matched_account, event_type, mag_drops)

    state["amm_pool_events_seen"] = state.get("amm_pool_events_seen", 0) + 1
    _AMM_POOL_INSERTS_SINCE_PRUNE += 1
    if _AMM_POOL_INSERTS_SINCE_PRUNE >= AMM_POOL_PRUNE_EVERY:
        _AMM_POOL_INSERTS_SINCE_PRUNE = 0
        try:
            _events_conn.execute(
                "DELETE FROM amm_pool_events WHERE id <= "
                "(SELECT MAX(id) - ? FROM amm_pool_events)",
                (AMM_POOL_CAP_ROWS,),
            )
        except Exception as e:
            log(f"amm_pool_event_handler prune error: {e}")
        pgbridge.prune_amm_pool_events(AMM_POOL_CAP_ROWS)


# In-memory batching for tx_type_hourly. Every validated tx increments a
# (tx_type, hour_bucket) counter here; we flush to Postgres every
# TX_TYPE_FLUSH_SECONDS. Batching matters at ~10-15 tps mainnet — one PG
# round-trip per tx would drown the writer connection.
_TX_TYPE_DELTAS: dict[tuple[str, int], int] = {}
_TX_TYPE_LAST_FLUSH = 0.0
TX_TYPE_FLUSH_SECONDS = 30

# Sensor 2 — the never-blind guarantee. Per-type buckets carry the batch's
# earliest and latest observation so first_seen_* is stamped from actual
# sighting, not the flush moment (up to 30s later). Same 30s cadence as
# _TX_TYPE_DELTAS. Keyed by name only — buckets absorb every observation
# within the window and emit one upsert row per type per flush.
_ENTRY_TYPE_DELTAS: dict[str, dict] = {}
_TX_TYPE_SEEN_DELTAS: dict[str, dict] = {}
_NOVELTY_LAST_FLUSH = 0.0
NOVELTY_FLUSH_SECONDS = 30
# Heartbeat counter — flat across two heartbeats = handler dead (every
# validated tx touches at least one AffectedNode, no innocent explanation).
_NOVELTY_FLUSHED_SINCE_HEARTBEAT = 0


def tx_type_bucket_handler(msg, state):
    """Every validated tx → (TransactionType, hour_bucket) counter → PG.

    Feeds the "Ledger activity" section on /network. Count-only — the
    honest measure is "share of transactions", NOT dollar value, and the
    /network template labels it as such. See tx_type_mix.py for the
    plain-English category mapping.

    Batches in-memory for TX_TYPE_FLUSH_SECONDS then flushes via one
    executemany. Failed flushes drop the writer conn but keep the batch,
    so the next tick retries automatically.
    """
    global _TX_TYPE_LAST_FLUSH

    if msg.get("validated") is False:
        return
    if msg.get("engine_result") != "tesSUCCESS":
        # Only count successful txns; failed txns still consume ledger
        # space but shouldn't skew "what is the network being used for".
        return
    tx = extract_tx(msg)
    ttype = tx.get("TransactionType")
    if not ttype:
        return

    hour_bucket = int(time.time()) // 3600
    key = (ttype, hour_bucket)
    _TX_TYPE_DELTAS[key] = _TX_TYPE_DELTAS.get(key, 0) + 1
    state["tx_type_counts_batched"] = state.get("tx_type_counts_batched", 0) + 1

    now = time.time()
    if now - _TX_TYPE_LAST_FLUSH < TX_TYPE_FLUSH_SECONDS:
        return

    try:
        pgbridge.upsert_tx_type_counts(_TX_TYPE_DELTAS)
        state["tx_type_counts_flushed"] = (
            state.get("tx_type_counts_flushed", 0) + sum(_TX_TYPE_DELTAS.values())
        )
        _TX_TYPE_DELTAS.clear()
    except Exception as e:
        log(f"tx_type_bucket_handler flush error: {e}")
        # Keep _TX_TYPE_DELTAS intact — the next tick retries the same
        # batch. Bounded because hour_bucket rollover naturally caps the
        # dict at (num_types × hours_since_last_success).
    _TX_TYPE_LAST_FLUSH = now


def _bump_type_delta(bucket, key, ledger, ts, count_field):
    """Accumulate a per-type observation into a batch bucket.
    first_seen becomes min(observed); last_seen becomes max(observed).
    Both are computed from the actual sighting, not the flush moment."""
    row = bucket.get(key)
    if row is None:
        bucket[key] = {
            "min_ledger": ledger, "min_ts": ts,
            "max_ledger": ledger, "max_ts": ts,
            "count_created": 0, "count_modified": 0, "count_deleted": 0,
            "count_total": 0,
        }
        row = bucket[key]
    if ledger < row["min_ledger"]:
        row["min_ledger"] = ledger
        row["min_ts"] = ts
    if ledger > row["max_ledger"]:
        row["max_ledger"] = ledger
        row["max_ts"] = ts
    row[count_field] += 1


def _fire_novelty_result(kind, name, was_insert, first_seen_ledger):
    """After upsert, decide which loud line (if any) to emit.

    kind: "tx" | "entry".  name: type name.
    was_insert True = first-time observation of this type ever.

    Three outcomes:
      * defined + first-seen   → NEW TYPE OBSERVED (defined) — expected
        milestone when an amendment activates. Loud because it's genuine.
      * undefined + first-seen → SEEN-BUT-UNDEFINED — the write-time canary.
        Our node validated a tx whose type our node's definitions don't
        declare. Should never fire; not rate-limited.
      * definitions unreachable + first-seen → CANARY CHECK UNAVAILABLE.
        Distinct third tag so a broken lookup path never cries wolf on
        the loudest alarm nor silently skips.
      * known type, subsequent observation → no log.
    """
    if not was_insert:
        return
    defined = pgbridge.check_type_defined(kind, name)
    label = "tx_type" if kind == "tx" else "entry_type"
    if defined is None:
        log(f"[ledger_awareness] !!! CANARY CHECK UNAVAILABLE "
            f"{label}={name} first_seen_ledger={first_seen_ledger} "
            f"(ledger_definitions singleton unreachable or empty; "
            f"Phase 0 walker health?)")
    elif defined:
        log(f"[ledger_awareness] !!! NEW TYPE OBSERVED (defined) "
            f"{label}={name} first_seen_ledger={first_seen_ledger}")
    else:
        log(f"[ledger_awareness] !!! SEEN-BUT-UNDEFINED "
            f"{label}={name} first_seen_ledger={first_seen_ledger} "
            f"(node vocab doesn't declare this type — node skew or "
            f"parser corruption; NOT a routine amendment activation)")


def ledger_entry_type_witness_handler(msg, state):
    """Sensor 2 of Total Ledger Awareness.

    For every validated tx, walk meta.AffectedNodes and count each
    LedgerEntryType touched (created / modified / deleted). Also bucket
    the tx's own TransactionType with a first-seen ledger. Batches for
    NOVELTY_FLUSH_SECONDS then upserts, firing loud logs on first
    observation per type.

    Zero additional RPC calls — the metadata is already in every message.
    Rejected txns still get counted for novelty purposes: a failed tx of
    a brand-new type still tells us the type exists on-chain (the whole
    point of never-blind is "did the ledger vocabulary just grow", not
    "was this particular tx successful").
    """
    global _NOVELTY_LAST_FLUSH, _NOVELTY_FLUSHED_SINCE_HEARTBEAT

    if msg.get("validated") is False:
        return

    tx = extract_tx(msg)
    ledger = msg.get("ledger_index") or tx.get("ledger_index")
    if not isinstance(ledger, int):
        # Every validated stream message carries ledger_index; missing it
        # means the message shape is unexpected. Skip rather than stamp
        # a fabricated 0 into first_seen_ledger.
        return
    ts = int(time.time())

    ttype = tx.get("TransactionType")
    if ttype:
        _bump_type_delta(_TX_TYPE_SEEN_DELTAS, ttype, ledger, ts, "count_total")

    for node in (msg.get("meta") or {}).get("AffectedNodes") or []:
        wrapper = (node.get("CreatedNode")
                   or node.get("ModifiedNode")
                   or node.get("DeletedNode"))
        if not wrapper:
            continue
        etype = wrapper.get("LedgerEntryType")
        if not etype:
            continue
        if "CreatedNode" in node:
            field = "count_created"
        elif "DeletedNode" in node:
            field = "count_deleted"
        else:
            field = "count_modified"
        _bump_type_delta(_ENTRY_TYPE_DELTAS, etype, ledger, ts, field)

    now = time.time()
    if now - _NOVELTY_LAST_FLUSH < NOVELTY_FLUSH_SECONDS:
        return

    # Flush both novelty tables together.
    entry_deltas = [
        {"entry_type": name, **row}
        for name, row in _ENTRY_TYPE_DELTAS.items()
    ]
    tx_deltas = [
        {"tx_type": name, **row}
        for name, row in _TX_TYPE_SEEN_DELTAS.items()
    ]
    try:
        entry_results = pgbridge.upsert_ledger_entry_type_seen(entry_deltas)
        tx_results = pgbridge.upsert_tx_type_seen(tx_deltas)
        for r in entry_results:
            _fire_novelty_result("entry", r["entry_type"],
                                 r["was_insert"], r["first_seen_ledger"])
        for r in tx_results:
            _fire_novelty_result("tx", r["tx_type"],
                                 r["was_insert"], r["first_seen_ledger"])
        _NOVELTY_FLUSHED_SINCE_HEARTBEAT += (
            sum(row["count_created"] + row["count_modified"] + row["count_deleted"]
                for row in _ENTRY_TYPE_DELTAS.values())
        )
        _ENTRY_TYPE_DELTAS.clear()
        _TX_TYPE_SEEN_DELTAS.clear()
    except Exception as e:
        log(f"ledger_entry_type_witness_handler flush error: {e}")
        # Buckets kept intact — next tick retries.
    _NOVELTY_LAST_FLUSH = now


HANDLERS = [
    amm_create_handler,
    whale_handler,
    token_event_handler,
    new_token_handler,
    pulse_handler,
    amm_pool_event_handler,
    tx_type_bucket_handler,
    ledger_entry_type_witness_handler,
]


# Identity of the progress row. Host-scoped like the heartbeat, so moving the
# stream between hosts (Mac -> Lenovo, as happened 2026-11-11) starts a fresh
# mark instead of replaying against another host's progress.
_PROGRESS_WORKER = f"xrpl_stream:{_HOST_LABEL}"


def _replay_handlers():
    """Only the handlers proven safe to re-run over an already-seen ledger.

    Resolved by NAME from stream_backfill.REPLAY_SAFE rather than hardcoded
    here, so the exclusion list lives in one place next to the measured
    reason for each exclusion -- and a test asserts the two agree.
    """
    by_name = {h.__name__: h for h in HANDLERS}
    return [by_name[n] for n in stream_backfill.REPLAY_SAFE if n in by_name]


def replay_messages_for_ledger(client, ledger_index):
    """Fetch one historical ledger from OUR node and yield stream-shaped msgs.

    The handlers were written against live `transactions` stream messages, so
    the replayed dict has to carry the same keys they read: `transaction`,
    `meta`, `hash`, `ledger_index`, `validated`. Feeding a differently-shaped
    dict would silently match nothing and look like a clean backfill.
    """
    resp = client.request(Ledger(ledger_index=ledger_index,
                                 transactions=True, expand=True))
    result = getattr(resp, "result", None) or {}
    ledger = result.get("ledger") or {}
    for entry in ledger.get("transactions") or []:
        if not isinstance(entry, dict):
            continue
        meta = entry.get("metaData") or entry.get("meta") or {}
        tx = {k: v for k, v in entry.items() if k not in ("metaData", "meta")}
        yield {
            "transaction": tx,
            "meta": meta,
            "metaData": meta,
            "hash": entry.get("hash") or tx.get("hash"),
            "ledger_index": int(ledger_index),
            "validated": True,
            "engine_result": (meta or {}).get("TransactionResult"),
            "type": "transaction",
            "_replayed": True,
        }


def run_startup_backfill(client, state):
    """Replay ledgers missed while this process was down, then return.

    Charlie's ruling 2026-12-09: restarts stay automatic, so the code has to
    make them harmless. The gap is taken from the durable mark only -- never
    inferred from `events`, which holds just 8.7% of ledgers and whose
    healthy sparsity gaps (max 139) are larger than a real outage (80).
    """
    mark = pgbridge.read_stream_progress(_PROGRESS_WORKER)
    state["progress_mark"] = mark

    info = (getattr(client.request(ServerInfo()), "result", None) or {})
    sinfo = info.get("info") or {}
    server_state = sinfo.get("server_state")
    complete = (sinfo.get("complete_ledgers") or "")
    validated = ((sinfo.get("validated_ledger") or {}).get("seq"))
    # Dec 9 lesson: the stream subscribed while rippled was still syncing and
    # got zero messages for 4 minutes. 'full'/'proposing' are the only states
    # whose history we trust for a replay.
    synced = server_state in ("full", "proposing", "validating")

    if validated is None:
        log("startup backfill: node reported no validated ledger; skipping")
        return

    plan = stream_backfill.missed_range(mark, validated, complete,
                                        node_synced=synced)

    if plan.reason != stream_backfill.OK:
        log(f"startup backfill: no replay ({plan.reason}; "
            f"mark={mark} validated={validated} gap={plan.count} "
            f"server_state={server_state})")
        # Establish the mark so the NEXT restart has a lower bound, even
        # though this one could not replay.
        if mark is None:
            pgbridge.advance_stream_progress(_PROGRESS_WORKER, validated)
            state["progress_mark"] = validated
        return

    handlers = _replay_handlers()
    log(f"startup backfill: replaying ledgers {plan.start}-{plan.end} "
        f"({plan.count}) through {[h.__name__ for h in handlers]}; "
        f"excluded={sorted(stream_backfill.REPLAY_EXCLUDED)}")

    replayed = txns = 0
    for idx in range(plan.start, plan.end + 1):
        try:
            for msg in replay_messages_for_ledger(client, idx):
                txns += 1
                for handler in handlers:
                    try:
                        handler(msg, state)
                    except Exception as e:
                        log(f"backfill handler {handler.__name__} error: {e}")
            replayed += 1
        except Exception as e:
            # Stop at the first unreadable ledger and keep the mark at the
            # last fully-replayed one, so we never record progress over a
            # ledger we did not actually process.
            log(f"startup backfill: ledger {idx} failed ({e}); stopping replay")
            break

    through = plan.start + replayed - 1 if replayed else mark
    if replayed:
        pgbridge.advance_stream_progress(_PROGRESS_WORKER, through,
                                         backfilled_through=through)
        state["progress_mark"] = stream_backfill.advance_mark(mark, through)
    log(f"startup backfill: done, {replayed}/{plan.count} ledgers, "
        f"{txns} txns, mark now {state.get('progress_mark')}")


def run_session(state):
    """
    One websocket session. Returns when the connection drops; caller
    reconnects.

    A watchdog thread monitors `last_msg_at` and force-closes the client
    if no message arrives for IDLE_KILL_SECONDS. Without this, a silently
    dead socket can stall the iterator indefinitely (no exception raised),
    bypassing the reconnect loop entirely.

    During startup the kill is held off until the stream proves itself —
    WATCHDOG_MIN_MESSAGES stream messages, or WATCHDOG_STARTUP_GRACE_SECONDS
    since connect, whichever comes first. The `subscribe` ack does not count:
    it refreshes `last_msg_at` but is a 'response', not a stream message.
    The decision is stream_watchdog.should_kill_for_idle(); this thread owns
    no copy of it.
    """
    log(f"connecting to {XRPL_WS_NODE}")
    last_heartbeat = time.time()
    last_state_save = time.time()
    txns_at_last_heartbeat = state.get("txns_seen", 0)

    with WebsocketClient(XRPL_WS_NODE) as client:
        # Replay what we missed while down, BEFORE subscribing. Ordering is
        # the whole point: subscribing first would start the live feed at the
        # current ledger and the gap would be lost for good.
        try:
            run_startup_backfill(client, state)
        except Exception as e:
            # A failed backfill must never stop the stream from starting --
            # a gap is bad, no live feed is worse.
            log(f"startup backfill error (continuing to subscribe): {e}")

        client.send(Subscribe(streams=[StreamParameter.TRANSACTIONS]))
        log("subscribed to transactions stream")

        # Stamp an immediate heartbeat so prod /health doesn't wait the full
        # HEARTBEAT_EVERY_SECONDS window to learn the worker is back up.
        pgbridge.write_heartbeat(
            f"xrpl_stream:{_HOST_LABEL}",
            txns_seen=state.get("txns_seen"),
            last_ledger=state.get("last_ledger_index"),
            extra={
                "event": "session_start",
                "started_at": state.get("started_at"),
                "amm_creates_seen": state.get("amm_creates_seen", 0),
                "whale_events_seen": state.get("whale_events_seen", 0),
                "token_events_seen": state.get("token_events_seen", 0),
                "new_tokens_seen": state.get("new_tokens_seen", 0),
                "entry_type_deltas_flushed_since_last_heartbeat": 0,
            },
        )

        connected_at = time.time()
        last_msg_at = [connected_at]
        # STREAM messages only — the subscribe ack is excluded on purpose.
        stream_msgs_seen = [0]
        watchdog_stop = threading.Event()
        log(f"watchdog: idle_kill={IDLE_KILL_SECONDS}s "
            f"startup_grace={WATCHDOG_STARTUP_GRACE_SECONDS}s "
            f"min_messages={WATCHDOG_MIN_MESSAGES}")

        def watchdog():
            last_grace_log = [0.0]
            while not watchdog_stop.wait(WATCHDOG_TICK_SECONDS):
                now = time.time()
                idle = now - last_msg_at[0]
                if not stream_watchdog.should_kill_for_idle(
                    now, connected_at, last_msg_at[0], stream_msgs_seen[0],
                    settings=WATCHDOG,
                ):
                    if (idle > IDLE_KILL_SECONDS
                            and now - last_grace_log[0] >= WATCHDOG_GRACE_LOG_EVERY_SECONDS):
                        log(f"watchdog: idle {idle:.0f}s but holding — startup grace "
                            f"(stream msgs {stream_msgs_seen[0]}/{WATCHDOG_MIN_MESSAGES}, "
                            f"{now - connected_at:.0f}s/{WATCHDOG_STARTUP_GRACE_SECONDS}s "
                            f"since connect)")
                        last_grace_log[0] = now
                    continue
                log(f"watchdog: no msg in {idle:.0f}s "
                    f"(stream msgs seen {stream_msgs_seen[0]}, "
                    f"{now - connected_at:.0f}s since connect) "
                    f"— closing socket and exiting for launchd restart")
                try:
                    client.close()
                except Exception as e:
                    log(f"watchdog close error: {e}")
                # client.close() alone doesn't unblock the iterator on a
                # silently dead socket; hard-exit so launchd KeepAlive restarts.
                os._exit(1)

        wd = threading.Thread(target=watchdog, daemon=True, name="ws-watchdog")
        wd.start()

        try:
            for msg in client:
                last_msg_at[0] = time.time()
                # `for msg in client` yields every incoming message. The first
                # one is usually the subscribe ack ('response' type) — skip.
                if msg.get("type") == "response":
                    continue

                # Releases the watchdog's startup grace once it reaches
                # WATCHDOG_MIN_MESSAGES — proof the node is actually publishing.
                stream_msgs_seen[0] += 1
                state["txns_seen"] = state.get("txns_seen", 0) + 1

                tx = extract_tx(msg)
                ledger = msg.get("ledger_index") or tx.get("ledger_index")
                if ledger:
                    state["last_ledger_index"] = ledger
                    # Durable, monotonic mark. Advanced only when the ledger
                    # index actually moves, so this is a handful of writes a
                    # minute rather than one per transaction.
                    prev = state.get("progress_mark")
                    nxt = stream_backfill.advance_mark(prev, ledger)
                    if nxt != prev:
                        # In-memory mark stays exact, every ledger.
                        state["progress_mark"] = nxt
                        # The DB write is THROTTLED (default 60s). Ledgers
                        # close every ~3.86s, so writing each one was ~15.5
                        # UPDATEs/min forever for a value only the next
                        # process start ever reads. A trailing mark is safe:
                        # the next startup re-replays at most one interval of
                        # ledgers (~15) and the only replayed sink is
                        # `events`, which is ON CONFLICT (tx_hash) DO
                        # NOTHING. Trailing is also the SAFE direction -- a
                        # mark ahead of what was processed would skip ledgers
                        # permanently and nothing later could detect it.
                        now_f = time.time()
                        if stream_backfill.should_flush_mark(
                                now_f, state.get("mark_flushed_at")):
                            pgbridge.advance_stream_progress(
                                _PROGRESS_WORKER, nxt)
                            state["mark_flushed_at"] = now_f
                            state["mark_flushed_value"] = nxt

                for handler in HANDLERS:
                    try:
                        handler(msg, state)
                    except Exception as e:
                        log(f"handler {handler.__name__} error: {e}")

                now = time.time()
                if now - last_state_save >= STATE_SAVE_EVERY_SECONDS:
                    save_json(STATE_PATH, state)
                    last_state_save = now

                if now - last_heartbeat >= HEARTBEAT_EVERY_SECONDS:
                    window_txns = state["txns_seen"] - txns_at_last_heartbeat
                    rate = window_txns / (now - last_heartbeat)
                    log(f"heartbeat: txns_seen={state['txns_seen']:,} "
                        f"last_ledger={state.get('last_ledger_index')} "
                        f"amm_creates={state.get('amm_creates_seen', 0)} "
                        f"whales={state.get('whale_events_seen', 0)} "
                        f"token_evts={state.get('token_events_seen', 0)} "
                        f"new_tokens={state.get('new_tokens_seen', 0)} "
                        f"rate={rate:.1f} tx/s")
                    # Cross-machine liveness signal: Render reads this row
                    # to know the Mac-hosted worker is alive (local file
                    # mtimes don't cross hosts).
                    global _NOVELTY_FLUSHED_SINCE_HEARTBEAT
                    pgbridge.write_walker_health_start(
                        "xrpl_stream", cadence_seconds=HEARTBEAT_EVERY_SECONDS
                    )
                    pgbridge.write_heartbeat(
                        f"xrpl_stream:{_HOST_LABEL}",
                        txns_seen=state.get("txns_seen"),
                        last_ledger=state.get("last_ledger_index"),
                        extra={
                            "rate_tx_s": round(rate, 2),
                            "started_at": state.get("started_at"),
                            "amm_creates_seen": state.get("amm_creates_seen", 0),
                            "whale_events_seen": state.get("whale_events_seen", 0),
                            "token_events_seen": state.get("token_events_seen", 0),
                            "new_tokens_seen": state.get("new_tokens_seen", 0),
                            "entry_type_deltas_flushed_since_last_heartbeat":
                                _NOVELTY_FLUSHED_SINCE_HEARTBEAT,
                        },
                    )
                    pgbridge.write_walker_health_end(
                        "xrpl_stream", ok=True,
                        message=(f"rate={rate:.1f}tx/s whales={state.get('whale_events_seen',0)} "
                                 f"token_evts={state.get('token_events_seen',0)} "
                                 f"ledger={state.get('last_ledger_index')}"),
                    )
                    _NOVELTY_FLUSHED_SINCE_HEARTBEAT = 0
                    last_heartbeat = now
                    txns_at_last_heartbeat = state["txns_seen"]
        finally:
            watchdog_stop.set()
            wd.join(timeout=2)


def main():
    state = load_json(STATE_PATH, {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "txns_seen": 0,
        "amm_creates_seen": 0,
        "last_ledger_index": None,
    })
    log(f"xrpl_stream starting — txns_seen so far: {state['txns_seen']:,}")

    backoff = RECONNECT_BACKOFF_BASE
    while True:
        try:
            run_session(state)
            log("session ended cleanly (unexpected) — reconnecting")
            backoff = RECONNECT_BACKOFF_BASE
        except KeyboardInterrupt:
            log("interrupted — saving state and exiting")
            save_json(STATE_PATH, state)
            return 130
        except Exception as e:
            log(f"session error: {e} — reconnect in {backoff:.1f}s")
            save_json(STATE_PATH, state)
            time.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)


if __name__ == "__main__":
    sys.exit(main())
