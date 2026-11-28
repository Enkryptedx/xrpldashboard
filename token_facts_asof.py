"""The real as-of date of `token_facts`, for honest display.

WHY THIS EXISTS
---------------
`token_facts` has no writer. Measured 2026-11-28: all 16,742 rows carry one
microsecond-identical `observed_at` of 2026-09-07 00:19:40 UTC -- a single
bulk load, never refreshed, 82 days stale. No inserter exists anywhere in
the repo and the table has no `walker_health` row, so nothing noticed.

Two surfaces were asserting otherwise:

  * `/tokens` orders its ranking by `tf.trades_30d DESC` and renders
    `decoded_name` and `ticker_collision` from the same table, with no
    indication the numbers were months old.
  * the agent-tier inventory advertised `get_tokens` as
    `"freshness": "≤ 30min"` -- wrong by 82 days.

So this module reads the table's own `max(observed_at)` and renders it.
Nothing here fabricates a date: if the table is empty or unreadable the
answer is None and the caller omits the stamp rather than guessing.

THE YEAR IS NOT OPTIONAL. The site's existing stamp helper
(escrow_headline.format_as_of_stamp) prints "Nov 28, 1:16 PM ET" with no
year, which is right for a 30-minute source. This source is already 82 days
old and will keep ageing, so "as of Sep 7" would be ambiguous today and
actively misleading next September. Hence the year-bearing form.

SELF-CORRECTING BY CONSTRUCTION. The string is derived from the data, so the
day a writer lands and the table refreshes, both surfaces start telling the
truth with no code change and no flag to remember to flip.
"""

from __future__ import annotations

import datetime as dt
import threading
import time

# A hot page must not pay a round-trip per request for a value that changes,
# at most, once a day. /tokens is one of the heavier routes and its siblings
# already cache (amendments, wallet, cold-storage, lending all pass
# cache_ttl_seconds). 10 minutes is far below any plausible refresh cadence
# for this table and bounds the staleness of the stamp itself.
CACHE_TTL_SECONDS = 600

_lock = threading.Lock()
_cache: dict[str, object] = {"fetched_at": 0.0, "value": None, "ok": False}


def _query_max_observed_at():
    """max(observed_at) from token_facts, or None. Never raises."""
    try:
        import db
        if not db.pg_available():
            return None
        with db.pg_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT max(observed_at) FROM token_facts")
                row = cur.fetchone()
        return row[0] if row else None
    except Exception:
        return None


def read_as_of(force: bool = False):
    """Cached max(observed_at) for token_facts, as a datetime or None.

    A failed read is cached as None for the same TTL on purpose: a page
    render must not retry Postgres on every request while it is down.
    """
    now = time.time()
    with _lock:
        if (not force
                and _cache["ok"]
                and now - float(_cache["fetched_at"]) < CACHE_TTL_SECONDS):
            return _cache["value"]
    value = _query_max_observed_at()
    with _lock:
        _cache.update({"fetched_at": now, "value": value, "ok": True})
    return value


def format_as_of(value) -> str | None:
    """"Sep 7, 2026" for a datetime/date, else None.

    Year-bearing and date-only: the underlying figure is a 30-day trade
    count, so an hour-level stamp would imply a precision the data does not
    have.
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        value = value.date()
    if not isinstance(value, dt.date):
        return None
    # %-d is a GNU/BSD extension for a non-padded day; both macOS and the
    # Linux CI image support it, and it matches the site's existing stamps.
    return value.strftime("%b %-d, %Y")


def ranking_stamp(value=None) -> str | None:
    """The reader-visible line beside the /tokens ranking.

    Scoped deliberately to the RANKING. token_facts also supplies
    decoded_name and ticker_collision, but the ORDER BY is what a reader is
    actually looking at when they see a sorted table, and overclaiming the
    scope of a staleness notice is its own kind of inaccuracy.
    """
    stamp = format_as_of(read_as_of() if value is None else value)
    return f"trade ranking as of {stamp}" if stamp else None


def freshness_label(value=None) -> str:
    """The agent-tier inventory's `freshness` value for get_tokens.

    Replaces a hardcoded "≤ 30min". Falls back to naming the table as
    unrefreshed rather than to a cadence we cannot honour.
    """
    stamp = format_as_of(read_as_of() if value is None else value)
    return f"as of {stamp}" if stamp else "unknown (token_facts unreadable)"
