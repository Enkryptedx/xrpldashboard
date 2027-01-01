"""Hot / idle / deferred gate for escrow_unlock_walker.

2027-01-01. Ripple's monthly tranche became finishable at 00:00 UTC and sat
unclaimed for hours; the walker's daily 04:20 ET slot meant a release could go
unrecorded for up to ~24h. Charlie asked for 15-minute coverage on the 1st and
2nd "or until all finishable cohort escrows are finished", daily otherwise.

That second clause is a DATA condition, not a calendar one -- Ripple has run
past the 2nd before -- so this gate keys off the ledger rather than the date.

Three modes:

  hot       do the full walk. Something is finishable-but-unfinished, or a
            previously-future FinishAfter has now passed, or today has had no
            successful full walk yet (the daily baseline).
  idle      exit without touching the node or the DB. Nothing is claimable and
            today's baseline walk already succeeded.
  deferred  inside a protected window (see below). Skip this tick.

WHY `deferred` EXISTS. The plist used to carry StartCalendarInterval {4,20}
precisely so the job would stay clear of other scheduled work, and its own
comment listed what it must not overlap. Moving to StartInterval 900 fires 96x
a day and WILL land inside all of them, so the windows the wall-clock slot used
to dodge are enforced here instead:

    signed leaf        21:00 ET
    pg_backup          22:00 ET (~19 min; holds ACCESS SHARE on every table)
    refresh_ofac_sdn   ~01:35 ET (commits AND pushes from this tree)
    b2_backup          03:00 ET
    auto_pull_mac      05:20 ET (ff-only pull of this checkout)

Cost of deferring is one 15-minute tick inside ~35 min/day; the alternative is
a walker contending with a full pg_dump or firing mid-`git push`.

THE IDLE GATE MUST BE FREE. An earlier sketch re-queried the 20-account cohort
every tick to decide -- ~1,920 RPCs/day to learn nothing. Instead the walker
caches `next_finishable_utc` and `finishable_open` after each full walk, and
the gate compares against that. Zero RPC, zero DB on an idle tick.

Pure functions only: no I/O beyond the small JSON state file, so the decision
table is unit-testable without a node, a DB, or a clock.
"""

from __future__ import annotations

import json
import os
import zoneinfo
from datetime import datetime, timezone

ET_ZONE = zoneinfo.ZoneInfo("America/New_York")

MODE_HOT = "hot"
MODE_IDLE = "idle"
MODE_DEFERRED = "deferred"

# (name, start_hh, start_mm, end_hh, end_mm) in ET, end-exclusive.
# Margins are deliberately wider than each job's nominal runtime.
PROTECTED_WINDOWS = (
    ("refresh_ofac_sdn", 1, 30, 1, 45),
    ("b2_backup", 3, 0, 3, 10),
    ("auto_pull_mac", 5, 15, 5, 30),
    ("signed_leaf", 21, 0, 21, 5),
    ("pg_backup", 22, 0, 22, 25),
)


def protected_window(now_et: datetime) -> str | None:
    """Return the name of the protected window `now_et` falls inside, else None."""
    minutes = now_et.hour * 60 + now_et.minute
    for name, sh, sm, eh, em in PROTECTED_WINDOWS:
        if (sh * 60 + sm) <= minutes < (eh * 60 + em):
            return name
    return None


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def decide_mode(now_utc: datetime, state: dict | None,
                now_et: datetime | None = None) -> tuple[str, str]:
    """Return (mode, human-readable reason).

    Order matters: the protected-window check comes FIRST, so a hot tranche can
    never stampede a pg_dump. A deferred tick is re-evaluated 15 minutes later
    and goes hot then.
    """
    state = state or {}
    if now_et is None:
        now_et = now_utc.astimezone(ET_ZONE)

    window = protected_window(now_et)
    if window:
        return MODE_DEFERRED, f"inside protected window {window}"

    open_count = state.get("finishable_open")
    if isinstance(open_count, int) and open_count > 0:
        return MODE_HOT, f"{open_count} finishable escrow(s) still unfinished"

    nxt = _parse_iso(state.get("next_finishable_utc"))
    if nxt is not None and nxt <= now_utc:
        return MODE_HOT, f"next_finishable_utc {nxt.isoformat()} has passed"

    today = now_utc.strftime("%Y-%m-%d")
    if state.get("last_full_walk_date_utc") != today:
        return MODE_HOT, f"no successful full walk yet on {today}"

    return MODE_IDLE, "nothing claimable and today's baseline walk already done"


def load_state(path: str) -> dict:
    """Read the cache. A missing or corrupt file returns {} so the gate falls
    through to the daily-baseline branch and does a full walk -- never silently
    idles on unreadable state."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict) -> bool:
    """Write the cache atomically. Returns False on failure rather than raising:
    a lost cache costs one extra full walk, which must never fail the run."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def build_state(now_utc: datetime, finishable_open: int,
                next_finishable_utc, walked: bool) -> dict:
    """Shape the cache a full walk leaves behind for the next tick."""
    if isinstance(next_finishable_utc, datetime):
        next_iso = next_finishable_utc.astimezone(timezone.utc).isoformat()
    else:
        next_iso = next_finishable_utc or None
    return {
        "finishable_open": int(finishable_open),
        "next_finishable_utc": next_iso,
        "last_full_walk_date_utc": now_utc.strftime("%Y-%m-%d") if walked else None,
        "updated_utc": now_utc.astimezone(timezone.utc).isoformat(),
    }
