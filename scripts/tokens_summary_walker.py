#!/usr/bin/env python3
"""tokens_summary_walker -- precompute /tokens' heavy inputs into one row.

House pattern from /nfts (nft_activity_walker --mode summary). Every 300 s:

  1. ensure_tokens_summary_table()  (single owner; SET lock_timeout first)
  2. compute, using the SAME app.py functions the route used live:
       aggregates_24h / _7d / _all   ranked lists, 50 rows each
       hero                          _compute_hero_30d over the 30-day list
       bucket_stats                  (min, max, distinct hour buckets)
       warnings_recent               3 h / 15 rows
       tier_lookup, price_map        the two lookup maps
       label_lookup_json             the ~7,300-pair inferred-label JSON,
                                     built ONCE here instead of per request
       latest_bucket                 drives the page's data-age label
  3. write only the columns whose content hash changed (computed_at always
     advances so the route's staleness label stays honest).

WHY. On 2026-10-19 the live Server-Timing showed /tokens cold-worker
requests at 7-12 s TTFB: three Render dynos x three gunicorn workers each
held a private 60 s ttl_cache, so most visitors paid the full compute. A
single precomputed row makes every request the warm case, and the walker
has a walker_health row so the L1 pager notices if it stops -- which a
per-worker cache never could.

Normalisation on write: Decimal -> float, tuple rows -> lists, tuple dict
keys -> 'cur|iss'. The route decodes the pair keys back.

Runs from the Mac via launchd (launchd/run_tokens_summary_walker.sh).
"""
from __future__ import annotations

import argparse
import datetime
import decimal
import json
import logging
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [tokens_summary_walker] %(levelname)s %(message)s")
log = logging.getLogger("tokens_summary_walker")

WALKER_NAME = "tokens_summary_walker"
CADENCE_SECONDS = 300
RANGES = {"aggregates_24h": 24, "aggregates_7d": 24 * 7, "aggregates_all": None}
LIST_LIMIT = 50

# ---------------------------------------------------------------------------
# aggregates_all is refreshed HOURLY, not every 300 s (Charlie, 2027-01-02).
#
# WHY. aggregates_all passes hours_back=None, so it aggregates ALL of
# token_volume -- 2,659,948 rows / 878 MB -- with no time predicate. Measured
# that morning it ran mean 7.6 s / max 24.4 s against the walker's 25 s
# statement_timeout set in the db module, i.e. ~3 s of headroom, and the tick was
# doing ~22 s of DB work every 300 s. On 2027-01-02 it tipped over and the
# walker logged QueryCanceled five times between 13:08 and 13:28 UTC.
#
# An INDEX cannot fix this: there is no selective predicate to index, and
# 878 MB cannot stay in a 128 MB shared_buffers. The real fix is an
# incremental rollup (the nft_activity_type_rollup pattern in the db module)
# -- that is follow-up (a). This is (b): stop recomputing an ALL-TIME aggregate
# twelve times an hour, when by definition it can barely move in five minutes.
#
# NOTE ON THE COMMENT WORDING: do not write the db module's filename with its
# extension anywhere in this file. tests/test_tokens_summary.py's
# test_walker_references_only_existing_helpers regexes every `db.<name>` out of
# this source and asserts the attribute exists, so that literal resolves to a
# nonexistent attribute and fails CI. It caught exactly that on 2027-01-02.
#
# 24h and 7d stay at 300 s: those are the figures that actually change.
ALL_RANGE_MIN_INTERVAL_S = 3600
ALL_RANGE_COL = "aggregates_all"

# Deliberately NOT a schema change -- (b) ships without touching tokens_summary.
# A local state file is enough because this walker is Mac-only and single
# instance under launchd. (a) replaces this with through_bucket in the DB.
_STATE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "launchd_logs", "tokens_summary_walker")
_STATE_PATH = os.path.join(_STATE_DIR, "aggregates_all_state.json")


def _all_range_last_computed() -> float:
    """Epoch seconds of the last aggregates_all compute, 0.0 if unknown.
    A missing/corrupt state file reads as 0.0 -> compute, never skip: the
    failure direction must be 'do the work', not 'serve a stale column'."""
    try:
        with open(_STATE_PATH, "r", encoding="utf-8") as fh:
            return float(json.load(fh).get("computed_at_epoch") or 0.0)
    except Exception:
        return 0.0


def _stamp_all_range_computed(now: float | None = None) -> None:
    now = time.time() if now is None else now
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
        tmp = _STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"computed_at_epoch": now,
                       "computed_at_iso": datetime.datetime.utcfromtimestamp(now).isoformat() + "Z"}, fh)
        os.replace(tmp, _STATE_PATH)
    except Exception as e:  # noqa: BLE001
        # Losing the stamp only costs one extra recompute next tick.
        log.warning("could not stamp aggregates_all state: %s", e)


def all_range_due(prior_hashes, force: bool = False, now: float | None = None):
    """(should_compute, reason). Compute when forced, when the column has
    never been written, or when the last compute is >= the interval."""
    if force:
        return True, "forced"
    if not (prior_hashes or {}).get(ALL_RANGE_COL):
        # No stored hash => the column has never been populated. Must compute,
        # or the fresh-row INSERT path would seed a NULL all-time column.
        return True, "never-computed"
    age = (time.time() if now is None else now) - _all_range_last_computed()
    if age >= ALL_RANGE_MIN_INTERVAL_S:
        return True, f"due age={age:.0f}s"
    return False, f"skip age={age:.0f}s < {ALL_RANGE_MIN_INTERVAL_S}s"


def _jsonable(o):
    """Deep-convert to what JSONB can hold losslessly for the route."""
    if isinstance(o, decimal.Decimal):
        return float(o)
    if isinstance(o, (datetime.datetime, datetime.date)):
        return o.isoformat()
    if isinstance(o, dict):
        return {(k if isinstance(k, str) else "|".join(map(str, k)) if isinstance(k, tuple) else str(k)):
                _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def compute_summary(app_mod, db_mod, compute_all: bool = True):
    """Return the dict of column -> value for write_tokens_summary.
    Uses the route's own loaders so the row cannot drift from live.

    When compute_all is False, aggregates_all is OMITTED from the returned
    dict rather than set to None. write_tokens_summary treats an absent key as
    'leave this column alone'; an explicit None would blank it."""
    t0 = time.perf_counter()
    stages = {}

    def mark(name):
        stages[name] = round((time.perf_counter() - t0) * 1000)

    values = {}
    for col, hours in RANGES.items():
        if col == ALL_RANGE_COL and not compute_all:
            continue
        values[col] = _jsonable(app_mod._cached_token_volume_aggregates(hours_back=hours, limit=LIST_LIMIT))
    mark("aggregates")

    stats = app_mod._cached_token_volume_bucket_stats()
    values["bucket_stats"] = _jsonable(list(stats)) if stats else None
    values["latest_bucket"] = int(stats[1]) if stats and stats[1] is not None else None
    mark("stats")

    tokens_meta = app_mod._load_token_names_dict()
    hero_snapshot = app_mod._load_d1_hero_snapshot()
    hero_enriched = app_mod._build_hero_enriched_30d(tokens_meta)
    values["hero"] = _jsonable(app_mod._compute_hero_30d(hero_enriched, hero_snapshot))
    mark("hero")

    tier_lookup, _src = app_mod._cached_tier_lookup_map()
    values["tier_lookup"] = _jsonable(tier_lookup)
    values["price_map"] = _jsonable(app_mod._cached_token_prices_map())
    mark("maps")

    inferred = app_mod._cached_token_category_inferred_map()
    values["label_lookup_json"] = json.dumps(
        app_mod._build_inferred_label_lookup(
            inferred, tier_lookup, app_mod._load_token_names_dict()),
        separators=(",", ":"))
    mark("labels")

    values["warnings_recent"] = _jsonable(app_mod._cached_token_warnings_recent(hours_back=3, limit=15))
    mark("warnings")
    return values, stages


def _record_xrp_usd_sample(db_mod, dry_run: bool) -> str:
    """Append this tick's XRP/USD observation to xrp_usd_history.

    WHY HERE. The anchor is otherwise never persisted -- it lives in
    price_oracle's ~60s in-memory cache and nowhere else -- so there is no
    way to answer "what was XRP worth when this payment closed?". /wallet
    can therefore only label its dollar figures as render-time
    conversions: the same 185,017,485.5 XRP transfer read $276.9M on one
    page and $232.1M on another (2026-10-30). This walker is the write
    point because it already ticks every 300s, which bounds a future
    tx-time lookup to +/-2.5 min of a payment's close.

    THIS IS A PASSENGER. The walker's job is the /tokens summary row; a
    price-history failure must not mark the tick failed, because that
    pages L1 for an unrelated concern and would let one bad oracle sample
    suppress the summary that the route actually serves. But a silent
    failure is just as bad, so the status string is returned and folded
    into the walker_health message -- visible in the row, without
    flipping ok.

    A missing table is a normal pre-DDL state, not an error: this code
    ships before the owner pastes the migration, and until then every
    tick reports skipped_no_table and writes nothing.
    """
    try:
        from price_oracle import xrp_usd_sample
        sample = xrp_usd_sample()
    except Exception as e:  # noqa: BLE001 -- reported, never fails the tick
        log.warning("xrp_usd sample failed: %s", e)
        return f"xrp_usd=oracle_error:{type(e).__name__}"

    rate = sample.get("chosen_rate")
    shape = "rate=" + (f"{rate:.4f}" if rate is not None else "none")
    if sample.get("check_failed"):
        shape += ",check_failed"

    if dry_run:
        return f"xrp_usd=dry-run({shape})"
    try:
        status = db_mod.write_xrp_usd_history_sample(sample)
    except Exception as e:  # noqa: BLE001 -- reported, never fails the tick
        log.warning("xrp_usd_history write failed: %s", e)
        return f"xrp_usd=error:{type(e).__name__}"
    return f"xrp_usd={status}({shape})"


def run(dry_run: bool = False, force_all: bool = False) -> tuple[bool, str]:
    import db
    os.environ.setdefault("TOKENS_SUMMARY_WALKER", "1")
    import app as app_mod  # the route's loaders; heavy import, done once per tick

    if not dry_run:
        ensured = db.ensure_tokens_summary_table()
        log.info("ensure_tokens_summary_table -> %s", ensured)
        if not ensured:
            return False, "ensure_tokens_summary_table failed (see db error log)"

    # Read prior hashes BEFORE computing: the all-time gate needs to know
    # whether that column has ever been written.
    prior = {} if dry_run else db.read_tokens_summary_hashes()
    compute_all, all_reason = all_range_due(prior, force=force_all)

    values, stages = compute_summary(app_mod, db, compute_all=compute_all)
    sizes = {c: len(json.dumps(v, default=str)) if v is not None else 0 for c, v in values.items()}
    xrp_usd_status = _record_xrp_usd_sample(db, dry_run)
    if dry_run:
        return True, (f"dry-run all_range={all_reason} stages_ms={stages} "
                      f"bytes={sizes} {xrp_usd_status}")

    changed = db.write_tokens_summary(values, prior_hashes=prior)
    if compute_all:
        _stamp_all_range_computed()
    msg = (f"wrote={len(changed)}/{len(db.TOKENS_SUMMARY_COLUMNS)} changed={changed} "
           f"all_range={all_reason} "
           f"label_bytes={sizes.get('label_lookup_json', 0)} stages_ms={stages} "
           f"{xrp_usd_status}")
    return True, msg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="compute, report sizes, write nothing")
    ap.add_argument("--force-all", action="store_true",
                    help="recompute aggregates_all even if the hourly interval has not elapsed")
    args = ap.parse_args()
    import db

    if not args.dry_run:
        db.write_walker_health_start(WALKER_NAME, cadence_seconds=CADENCE_SECONDS)
    ok, message = False, None
    t = time.time()
    try:
        ok, message = run(dry_run=args.dry_run, force_all=args.force_all)
    except Exception as e:  # noqa: BLE001 -- recorded, never swallowed
        ok, message = False, f"{type(e).__name__}: {str(e)[:200]}"
        log.exception("tick failed")
    finally:
        message = f"{message} elapsed={time.time() - t:.1f}s"
        if not args.dry_run:
            db.write_walker_health_end(WALKER_NAME, ok=ok, message=message)
    log.info("end ok=%s %s", ok, message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
