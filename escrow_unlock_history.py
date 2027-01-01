"""Monthly escrow release history — read + shape layer for /cold-storage.

Backs the "monthly release history" section on /cold-storage and its machine
twin /cold-storage/unlocks.json. The existing locked/liquid hero is untouched
and keeps reading escrows_snapshot via escrow_snapshot.py.

Everything in here that does arithmetic or time conversion is a PURE function
over db.read_escrow_unlock_events() output, so the Sept-2026 fixture and the
DST pair in tests/test_escrow_unlock_history.py run with no database. Only
fetch_unlock_history_from_db() touches Postgres.

WHY THE MONTH LABEL IS UTC-BASED
--------------------------------
The monthly cohort unlock lands at 00:00:10 UTC on the 1st, which is the
PREVIOUS EVENING in ET (8:00:10 PM EDT on the 31st/30th). Grouping by ET
would file a September unlock under August and disagree with every explorer
and with Ripple's own schedule. So the month bucket is the generated
`unlock_month` column (date_trunc over close_time AT TIME ZONE 'UTC') and the
ET time is shown per-transaction as a courtesy, with an explicit badge
wherever the two calendar dates disagree.

The ET abbreviation is DERIVED from the zone (%Z over America/New_York), not
chosen by month-number arithmetic: a 00:00 UTC finish in early November is
EDT or EST depending on which side of the DST switch it lands, and the
switch date moves year to year.
"""
from __future__ import annotations

import threading
import time
import zoneinfo
from datetime import datetime, timezone

import db

UTC = timezone.utc
ET_ZONE = zoneinfo.ZoneInfo("America/New_York")

DROPS_PER_XRP = 1_000_000

# How much history the page and the JSON twin show.
HISTORY_MONTHS = 12

CACHE_TTL = 300  # 5 min, matching the other /cold-storage read layers

# The two transaction types this surface understands. EscrowFinish releases
# locked XRP into circulation; EscrowCreate by a cohort account puts it back.
TX_RELEASED = "EscrowFinish"
TX_RE_ESCROWED = "EscrowCreate"

_cache_lock = threading.Lock()
_cache: dict = {"fetched_at": 0.0, "data": None}


def _as_utc(dt: datetime) -> datetime:
    """Normalise a close_time to aware UTC.

    psycopg hands back an aware datetime for TIMESTAMPTZ, but a naive value
    can arrive from a test fixture or a hand-built row. Treating naive as UTC
    is correct here because close_time is only ever written from ledger
    metadata, which is UTC by definition.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_tx_times(close_time: datetime) -> dict:
    """Return the UTC and ET renderings of one transaction's close time.

    `et_abbrev` is read off the zone (EDT or EST), never inferred from the
    month. `date_differs` is the data-driven badge flag: True exactly when
    the UTC calendar date and the ET calendar date are not the same day,
    which is what makes a 1st-of-the-month 00:00 UTC unlock show up as the
    previous evening for a US reader.
    """
    utc_dt = _as_utc(close_time)
    et_dt = utc_dt.astimezone(ET_ZONE)
    return {
        "close_time_utc": utc_dt.isoformat().replace("+00:00", "Z"),
        "utc_date": utc_dt.strftime("%Y-%m-%d"),
        "utc_time": utc_dt.strftime("%H:%M:%S"),
        "utc_display": utc_dt.strftime("%-d %b %Y, %H:%M:%S UTC"),
        "et_date": et_dt.strftime("%Y-%m-%d"),
        "et_time": et_dt.strftime("%H:%M:%S"),
        "et_abbrev": et_dt.strftime("%Z"),
        "et_display": et_dt.strftime("%-d %b %Y, %-I:%M:%S %p ") + et_dt.strftime("%Z"),
        "date_differs": utc_dt.strftime("%Y-%m-%d") != et_dt.strftime("%Y-%m-%d"),
    }


def shape_tx(row: dict) -> dict:
    """Shape one DB row into the per-transaction dict the page renders."""
    out = {
        "tx_hash": row["tx_hash"],
        "tx_type": row["tx_type"],
        "ledger_index": row["ledger_index"],
        "denom": row["denom"],
        "amount_drops": row.get("amount_drops"),
        "amount_xrp": (
            row["amount_drops"] / DROPS_PER_XRP
            if row.get("amount_drops") is not None
            else None
        ),
        "escrow_owner": row["escrow_owner"],
        "escrow_destination": row.get("escrow_destination"),
        "submitter": row.get("submitter"),
        "tx_result": row["tx_result"],
        "source": row["source"],
        "is_released": row["tx_type"] == TX_RELEASED,
        "is_re_escrowed": row["tx_type"] == TX_RE_ESCROWED,
    }
    out.update(format_tx_times(row["close_time"]))
    return out


def _month_key(row: dict) -> str:
    """UTC month bucket for a row, as 'YYYY-MM'.

    Prefers the generated `unlock_month` column when present so the page and
    the database agree by construction; falls back to deriving it from
    close_time for hand-built rows in tests.
    """
    um = row.get("unlock_month")
    if um is not None:
        return um.strftime("%Y-%m")
    return _as_utc(row["close_time"]).strftime("%Y-%m")


def group_by_month(rows: list[dict]) -> list[dict]:
    """Group observed rows into month blocks, NEWEST MONTH FIRST.

    Per month: released drops (EscrowFinish), re-escrowed drops
    (EscrowCreate by a cohort account) and net released = released minus
    re-escrowed. Net is reported as a signed number and is NOT clamped at
    zero: a month where the cohort re-locked more than it released is a real
    outcome and is labelled as a net re-escrow rather than hidden as "0".

    IOU/MPT escrows carry no amount_drops (the column is NULL by constraint),
    so they cannot enter the XRP sums. They are counted in `non_xrp_count`
    so the section can disclose their presence instead of dropping them.
    """
    buckets: dict[str, list[dict]] = {}
    for row in rows:
        buckets.setdefault(_month_key(row), []).append(row)

    months = []
    for key in sorted(buckets.keys(), reverse=True):
        txs = [shape_tx(r) for r in buckets[key]]
        # Newest transaction first within the month, hash as the tiebreak so
        # the ordering is total and the JSON twin is byte-stable between runs.
        txs.sort(key=lambda t: (t["close_time_utc"], t["tx_hash"]), reverse=True)

        released = sum(
            t["amount_drops"] for t in txs
            if t["is_released"] and t["amount_drops"] is not None
        )
        re_escrowed = sum(
            t["amount_drops"] for t in txs
            if t["is_re_escrowed"] and t["amount_drops"] is not None
        )
        non_xrp = sum(1 for t in txs if t["amount_drops"] is None)
        month_start = datetime.strptime(key + "-01", "%Y-%m-%d").replace(tzinfo=UTC)

        months.append({
            "month": key,
            "month_display": month_start.strftime("%B %Y"),
            "released_drops": released,
            "re_escrowed_drops": re_escrowed,
            "net_released_drops": released - re_escrowed,
            "released_xrp": released / DROPS_PER_XRP,
            "re_escrowed_xrp": re_escrowed / DROPS_PER_XRP,
            "net_released_xrp": (released - re_escrowed) / DROPS_PER_XRP,
            "is_net_re_escrow": (released - re_escrowed) < 0,
            "tx_count": len(txs),
            "non_xrp_count": non_xrp,
            "any_date_differs": any(t["date_differs"] for t in txs),
            "sources": sorted({t["source"] for t in txs}),
            "transactions": txs,
        })
    return months


def _et_clock(dt: datetime) -> str:
    """`6:50 AM` — ET clock time, no seconds, no leading zero."""
    et = _as_utc(dt).astimezone(ET_ZONE)
    return et.strftime("%-I:%M %p")


def _et_daystamp(dt: datetime) -> str:
    """`Jan 1` — ET calendar date, which is what a US reader means by 'when'.

    Deliberately the ET date, not the UTC one: the monthly tranche closes at
    00:00 UTC on the 1st, which is the PREVIOUS EVENING in ET. Labelling that
    release 'Dec 1' would be wrong for every US reader, and labelling it
    'Nov 30' without the UTC clock would contradict the rest of the page -- so
    callers render both.
    """
    et = _as_utc(dt).astimezone(ET_ZONE)
    return et.strftime("%b ") + et.strftime("%-d")


def _owner_names() -> dict:
    """named_accounts.json, for resolving an escrow owner to its cohort label.

    Reuses cold_storage._load_named() rather than re-reading the file, so the
    page and the walker cannot disagree about who is in the cohort. Returns {}
    on any failure -- a missing name drops the clause, it never blocks the box.
    """
    try:
        from cold_storage import _load_named
        return _load_named() or {}
    except Exception:
        return {}


def _resolve_owner_name(address, names) -> str | None:
    """Friendly cohort name for an escrow owner, or None.

    Falls back to None rather than the raw r-address: the copy reads
    "from Ripple Escrow #02", and a 34-character address dropped into that
    sentence is worse than omitting the clause entirely.
    """
    entry = (names or {}).get(address)
    if isinstance(entry, dict):
        return entry.get("name") or None
    return None


def _summarise_leg(txs: list[dict], names=None) -> dict | None:
    """Collapse one month's releases (or re-escrows) into a single phrase.

    Events sharing an ET clock time render as one stamp; a spread renders as a
    range. The 2026-12 tranche is the worked example both ways: four
    EscrowFinish rows all at 7:00 PM ET Nov 30 collapse to one stamp, while
    two EscrowCreate rows at 1:52 and 1:55 PM ET Dec 1 become a range.
    """
    if not txs:
        return None
    total = sum(t["amount_xrp"] for t in txs if t.get("amount_xrp") is not None)
    times = sorted({_et_clock(t["_close"]) for t in txs})
    days = sorted({_et_daystamp(t["_close"]) for t in txs})
    owners = {_resolve_owner_name(t.get("escrow_owner"), names) for t in txs}
    owners.discard(None)
    return {
        "xrp": total,
        "count": len(txs),
        "et_day": days[0] if len(days) == 1 else f"{days[0]}\u2013{days[-1]}",
        "et_time": times[0] if len(times) == 1 else None,
        "et_time_from": times[0] if len(times) > 1 else None,
        "et_time_to": times[-1] if len(times) > 1 else None,
        "utc_stamp": _as_utc(txs[0]["_close"]).strftime("%Y-%m-%d %H:%M") + " UTC",
        # Range case needs a UTC SPAN, not one endpoint: quoting a single
        # stamp beside "between 6:50 AM and 8:02 AM ET" silently attributes
        # the whole group to the first event's minute.
        "utc_span": (
            _as_utc(min(t["_close"] for t in txs)).strftime("%H:%M")
            + "\u2013"
            + _as_utc(max(t["_close"] for t in txs)).strftime("%H:%M")
            + " UTC"
        ) if len({_et_clock(t["_close"]) for t in txs}) > 1 else None,
        "owner_name": next(iter(owners)) if len(owners) == 1 else None,
    }


def build_latest_movement(rows: list[dict], now_utc: datetime | None = None,
                          names: dict | None = None) -> dict:
    """Plain-language summary of the newest month's escrow movement. Pure.

    Always returns a renderable payload -- the box shows on quiet months too
    (Charlie 2027-01-01), because 'nothing moved' is itself the answer a reader
    came for. `has_data` False only when no rows exist at all.

    `month_complete` distinguishes the two shapes the copy needs: a month with
    releases but no re-escrow yet is still in progress; one with both is done
    and gets the net figure. Net is computed, never typed.
    """
    now_utc = now_utc or datetime.now(UTC)
    if not rows:
        return {"has_data": False, "month": None, "month_complete": False,
                "released": None, "re_escrowed": None, "net_xrp": None}

    newest_key = _month_key(rows[0])
    in_month = []
    for r in rows:
        if _month_key(r) != newest_key:
            continue
        t = shape_tx(r)
        t["_close"] = r["close_time"]
        in_month.append(t)

    released = _summarise_leg([t for t in in_month if t["is_released"]], names)
    re_escrowed = _summarise_leg([t for t in in_month if t["is_re_escrowed"]], names)
    net = None
    if released and re_escrowed:
        net = released["xrp"] - re_escrowed["xrp"]

    # Newest ledger among the facts this box actually states. The box used to
    # print escrows_snapshot's ledger, which is a DIFFERENT and usually older
    # observation than the release events it describes -- so it stamped
    # ledger 109,385,013 beside a release that happened at 109,385,199.
    ledgers = [t["ledger_index"] for t in in_month if t.get("ledger_index")]

    return {
        "has_data": True,
        "ledger_index": max(ledgers) if ledgers else None,
        "month": newest_key,
        "month_name": datetime.strptime(newest_key, "%Y-%m").strftime("%B"),
        "month_complete": bool(released and re_escrowed),
        "released": released,
        "re_escrowed": re_escrowed,
        "net_xrp": net,
    }


def build_history(rows: list[dict]) -> dict:
    """Assemble the full section payload from raw DB rows. Pure."""
    months = group_by_month(rows)
    return {
        "months": months,
        "months_observed": len(months),
        "tx_count": sum(m["tx_count"] for m in months),
        "window_months": HISTORY_MONTHS,
        "newest_month": months[0]["month"] if months else None,
        "oldest_month": months[-1]["month"] if months else None,
        # A month label present with zero rows is impossible by construction
        # (buckets come from rows), so an empty list means "nothing observed
        # yet" and the section renders its empty state, never a 0 XRP claim.
        "has_data": bool(months),
        # Latest-movement box (2027-01-01). Same raw rows, no extra query.
        # Names injected so the pure function stays DB- and file-free.
        "latest_movement": build_latest_movement(rows, names=_owner_names()),
    }


def fetch_unlock_history_from_db(months: int = HISTORY_MONTHS) -> dict:
    """Cached read of the observed release history. 5-min TTL, thread-safe.

    Never touches the XRPL node: /cold-storage reads rows the walker wrote
    from our own node, same as every other section on that page.
    """
    now = time.time()
    with _cache_lock:
        cached = _cache["data"]
        if cached is not None and (now - _cache["fetched_at"]) < CACHE_TTL:
            out = dict(cached)
            out["cached_age_seconds"] = round(now - _cache["fetched_at"], 1)
            return out

    rows = db.read_escrow_unlock_events(months=months)
    data = build_history(rows)
    data["cached_age_seconds"] = 0.0

    with _cache_lock:
        _cache["data"] = data
        _cache["fetched_at"] = time.time()
    return dict(data)
