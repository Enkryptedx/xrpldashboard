"""Cached read layer over the escrows_snapshot Postgres table.

The walker (escrow_walker.py) writes to Postgres on a 30-min launchd
cadence. This module reads from Postgres and caches for 5 min so
reloads don't hammer PG when /cold-storage traffic bunches. Thread-safe.

Never touches the XRPL node — that's the walker's job. If PG is empty
or unreachable, returns an empty page shape so the template can render
a "no data yet" state instead of 500'ing.
"""

import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import db
from escrow_headline import build_escrow_headline

RIPPLE_EPOCH = 946684800  # 2000-01-01 UTC — XRPL "ripple time" offset

CACHE_TTL = int(os.environ.get("ESCROW_SNAPSHOT_CACHE_TTL", "300"))

_cache_lock = threading.Lock()
_cache = {"fetched_at": 0.0, "data": None}


def _short_addr(addr):
    if not addr or len(addr) < 12:
        return addr or ""
    return f"{addr[:6]}…{addr[-4:]}"


def _to_utc_iso(ripple_seconds):
    """Convert ripple-time seconds to UTC ISO 8601. Returns None on
    invalid input (defensive — callers may skip the field)."""
    if ripple_seconds is None:
        return None
    try:
        return datetime.fromtimestamp(
            int(ripple_seconds) + RIPPLE_EPOCH, tz=timezone.utc
        ).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def releasable_since_label(finish_after):
    """Eastern-first label for a PASSED FinishAfter, per the house time rule.

    Renders e.g. `7:00 PM ET Dec 31 (2027-01-01 00:00 UTC)`. Both clocks are
    shown on purpose: the 2027-01-01 tranche became releasable at 00:00 UTC,
    which is the PREVIOUS EVENING in ET -- so an ET-only label reads as the
    wrong month and a UTC-only label contradicts the rest of the page. The
    existing UTC/ET caveat further down cold_storage.html warns about exactly
    this boundary.

    Returns None when the timestamp is missing or unparseable, so the template
    can omit the clause rather than print a half-formed date.
    """
    if finish_after is None:
        return None
    try:
        secs = int(finish_after) + RIPPLE_EPOCH
        utc = datetime.fromtimestamp(secs, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    try:
        et = utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return utc.strftime("%Y-%m-%d %H:%M UTC")
    hour = et.strftime("%I").lstrip("0") or "12"
    day = et.strftime("%d").lstrip("0") or "1"
    return (f"{hour}:{et.strftime('%M')} {et.strftime('%p')} ET "
            f"{et.strftime('%b')} {day} "
            f"({utc.strftime('%Y-%m-%d %H:%M')} UTC)")


def _decorate_row(r):
    """Attach display-shaped fields the template renders directly. Keeps
    Jinja tidy and centralizes the ripple-time conversion in Python."""
    finish_iso = _to_utc_iso(r.get("finish_after"))
    cancel_iso = _to_utc_iso(r.get("cancel_after"))
    idx_hash = r.get("ledger_index_hash") or ""
    return {
        **r,
        "owner_short": _short_addr(r.get("owner")),
        "destination_short": _short_addr(r.get("destination")),
        "hash_short": (idx_hash[:6] + "…" + idx_hash[-4:]) if len(idx_hash) >= 12 else idx_hash,
        "finish_after_iso": finish_iso,
        "cancel_after_iso": cancel_iso,
        "amount_xrp": (r["amount_drops"] / 1_000_000
                       if r.get("amount_drops") is not None else None),
    }


def _month_bucket(ripple_seconds):
    """Group upcoming releases by YYYY-MM for the calendar panel."""
    if ripple_seconds is None:
        return None
    try:
        dt = datetime.fromtimestamp(
            int(ripple_seconds) + RIPPLE_EPOCH, tz=timezone.utc
        )
        return dt.strftime("%Y-%m")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _escrow_cohort_size():
    """How many accounts the escrow walk COVERS (20), as opposed to how many
    currently own an escrow object (8) or how many liquid balances we track
    (21, which includes the RLUSD issuer). Read through cold_storage's loader
    so the cohort rule has exactly one definition."""
    try:
        from cold_storage import _load_named
        named = _load_named()
    except Exception:
        return None
    return sum(
        1 for meta in named.values()
        if isinstance(meta, dict) and meta.get("category") == "ripple"
        and "RLUSD" not in (meta.get("name") or "")
    ) or None


def exclude_finished(releasable, finish_events):
    """Drop snapshot rows whose escrow already has an EscrowFinish. Pure.

    escrows_snapshot lags up to 1800s behind escrow_walker, so between a
    release landing and the next pass a finished escrow is still listed here
    with its FinishAfter in the past. On 2027-01-01 that made the box read
    "1,000,000,000 released" and "500,000,000 still waiting" about overlapping
    escrows. escrow_unlock_events is written from the ledger and is the
    fresher of the two, so a finish event wins over a stale snapshot row.

    COUNT-AWARE, deliberately. Neither table stores OfferSequence or the
    deleted escrow's LedgerIndex, so (owner, amount_drops) is the only key
    available -- and as a plain set it would erase BOTH of two same-sized
    escrows on one account when only one was released (Charlie, 2027-01-01).
    Consuming one finish event per matched row instead means two 300M escrows
    plus one 300M finish leaves exactly one still waiting.

    Follow-up (not done here): persist the EscrowFinish metadata's
    DeletedNode.LedgerIndex, which equals escrows_snapshot.ledger_index_hash
    and gives an exact 1:1 identity instead of this composite. Needs a schema
    migration plus a walker change.
    """
    remaining = {}
    for ev in finish_events or []:
        if (ev or {}).get("tx_type") != "EscrowFinish":
            continue
        key = (ev.get("escrow_owner"), ev.get("amount_drops"))
        remaining[key] = remaining.get(key, 0) + 1
    if not remaining:
        return list(releasable or [])
    kept = []
    for r in releasable or []:
        key = (r.get("owner"), r.get("amount_drops"))
        if remaining.get(key, 0) > 0:
            remaining[key] -= 1
            continue
        kept.append(r)
    return kept


def _build_page_data():
    snap = db.read_escrows_snapshot()
    rows = [_decorate_row(r) for r in snap.get("rows") or []]

    upcoming_raw = db.read_upcoming_escrow_releases(limit=200)
    upcoming = [_decorate_row(r) for r in upcoming_raw]

    # 2027-01-01: the third state. `upcoming` is FinishAfter > now and the
    # history section is observed-EscrowFinish only, so an escrow that is
    # finishable-but-unclaimed belonged to neither -- 1,000,000,000 XRP went
    # invisible on 2027-01-01. Same snapshot rows, no extra node load.
    releasable = []
    for r in db.read_releasable_unclaimed_escrows(limit=200):
        row = _decorate_row(r)
        row["releasable_since_label"] = releasable_since_label(r.get("finish_after"))
        releasable.append(row)
    # Never claim the same XRP is both released AND still waiting.
    try:
        finish_events = db.read_escrow_unlock_events(months=2)
    except Exception:
        finish_events = []
    releasable = exclude_finished(releasable, finish_events)

    releasable_total_xrp = sum(
        r["amount_xrp"] for r in releasable if r.get("amount_xrp") is not None)
    releasable_owner_count = len({r.get("owner") for r in releasable if r.get("owner")})

    # Next unlock: the AGGREGATE of every upcoming escrow sharing the earliest
    # future FinishAfter. The Latest movement box says "The next N XRP becomes
    # claimable at ...", so it must sum that group -- quoting upcoming[0]
    # alone would understate a tranche split across several escrows (January's
    # was 500M + 200M + 300M).
    next_unlock = None
    if upcoming:
        first_fa = upcoming[0].get("finish_after")
        group = [r for r in upcoming if r.get("finish_after") == first_fa]
        next_unlock = {
            "xrp": sum(r["amount_xrp"] for r in group
                       if r.get("amount_xrp") is not None),
            "count": len(group),
            # Same renderer as the releasable label: it formats a timestamp,
            # and the Eastern-first convention is identical either side of now.
            "label": releasable_since_label(first_fa),
        }

    # Month-grouped calendar for the template. Aggregates XRP totals and
    # object counts per month; per-escrow rows are also carried so the
    # template can expand a month into its releases without a second query.
    months = {}
    for r in upcoming:
        key = _month_bucket(r.get("finish_after"))
        if key is None:
            continue
        bucket = months.setdefault(key, {
            "month_key": key,
            "total_xrp": 0.0,
            "object_count": 0,
            "releases": [],
        })
        bucket["object_count"] += 1
        if r.get("amount_xrp") is not None:
            bucket["total_xrp"] += r["amount_xrp"]
        bucket["releases"].append(r)
    calendar = sorted(months.values(), key=lambda b: b["month_key"])

    return {
        "rows": rows,
        "upcoming": upcoming,
        "releasable_unclaimed": releasable,
        "releasable_total_xrp": releasable_total_xrp,
        "releasable_owner_count": releasable_owner_count,
        "next_unlock": next_unlock,
        "calendar": calendar,
        "token_escrow_observed": snap.get("token_escrow_observed", False),
        "snapshot_fetched_at": snap.get("fetched_at"),
        "snapshot_age_seconds": snap.get("snapshot_age_seconds"),
        "snapshot_ledger_index": snap.get("snapshot_ledger_index"),
        "row_count": len(rows),
        "tracked_owner_count": len({r["owner"] for r in rows}),
        # 2026-11-13: the live headline both /cold-storage and the homepage
        # publish. Composed here, once, from the same rows the browser below
        # renders — so the hero figure and the per-escrow table can never
        # disagree, and neither can the two pages.
        "headline": build_escrow_headline(
            snap, escrow_cohort_size=_escrow_cohort_size()
        ),
    }


def fetch_escrow_snapshot_cached(ttl=None):
    """Thread-safe cached read. Returns a page-shaped dict even when PG
    is empty (row_count == 0)."""
    ttl = ttl if ttl is not None else CACHE_TTL
    now = time.time()
    with _cache_lock:
        if _cache["data"] is not None and (now - _cache["fetched_at"]) < ttl:
            data = dict(_cache["data"])
            data["cache_age_seconds"] = round(now - _cache["fetched_at"], 1)
            return data
        fresh = _build_page_data()
        # Cache empty results too — an empty snapshot is a valid state
        # (walker hasn't run yet on first boot); recomputing every request
        # buys nothing.
        _cache["fetched_at"] = now
        _cache["data"] = fresh
        result = dict(fresh)
        result["cache_age_seconds"] = 0.0
        return result


if __name__ == "__main__":
    d = fetch_escrow_snapshot_cached(ttl=0)
    print(f"rows: {d['row_count']}")
    print(f"tracked owners with escrows: {d['tracked_owner_count']}")
    print(f"upcoming: {len(d['upcoming'])}")
    print(f"calendar months: {len(d['calendar'])}")
    print(f"token_escrow_observed: {d['token_escrow_observed']}")
    print(f"snapshot_age_seconds: {d['snapshot_age_seconds']}")
    for m in d["calendar"][:6]:
        print(f"  {m['month_key']}: {m['object_count']} objects, "
              f"{m['total_xrp']:,.0f} XRP")
