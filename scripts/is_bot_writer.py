#!/usr/bin/env python3
"""is_bot column writer — forward classification + backfill.

Scope: reads page_views; writes page_views.is_bot; reads/writes
page_view_classification_meta, page_view_bot_hashes,
page_view_scanner_combos, burst_cohort_days. Writes walker_health.

Runs every 5 minutes via launchd. Idempotent — multiple runs produce
the same result. A lockfile (via flock in the wrapper script) prevents
concurrent instances.

Classification logic mirrors _bot_filter_sql exactly when
_bot_hash_table_ready = True (the table-subquery path). The #2 tables
(page_view_bot_hashes, page_view_scanner_combos) are refreshed at the
start of each run so the UPDATE uses fresh session-spread data.

Reconciliation triggers checked on every run:
  1. BOT_CLASSIFIER_VERSION mismatch → full table resync (bidirectional)
  2. burst_cohort_days max(classified_at) advance → date-range TRUE-only re-stamp
  3. page_view_scanner_combos_confirmed max(confirmed_at) advance →
     combo-targeted TRUE-only re-stamp
  4. page_view_bot_hashes content-hash advance → hash-targeted TRUE-only
     re-stamp. Expected to fire most cycles due to ip_day_hash day-scoping
     — idempotent, measured (~30ms/fire). See
     docs/IS_BOT_RECONCILIATION_SURFACES.md.

Backfill: processes one day's oldest unclassified rows per run (rows
with is_bot IS NULL and ts < forward-pass watermark). Once all
historical rows are stamped, sets backfill_complete=true in meta.
"""
import os
import sys
import time
import logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db

logging.basicConfig(
    format="%(asctime)s [is_bot_writer] %(levelname)s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

WALKER_NAME = "is_bot_writer"
WALKER_CADENCE_SECONDS = 300  # 5 minutes

# Backfill: one day of history per writer run, oldest first. At ~200-500
# rows/day and one day per run, the historical backfill completes in ~100-200
# launchd cycles (~8-17 hours). Heartbeat after each day keeps it visible.
BACKFILL_DAYS_PER_RUN = 1
BACKFILL_CHUNK_ROWS = 1000
BACKFILL_SLEEP_SECS = 1.0  # polite pause between chunks

# Forward-pass overlap: re-process rows up to 10 minutes behind the watermark
# to catch session-spread edge cases (a new bot row classifying an earlier
# row in the same session).
FORWARD_OVERLAP_SECS = 600

# ── Re-stamp attempt ledger (2026-12-12) ──────────────────────────────────
# The bot-hashes re-stamp (§5c) used to publish its progress ONLY by writing
# last_bot_hashes_version AFTER the UPDATE committed. Any failure of that
# UPDATE therefore left no trace at all: the next tick read the identical
# `from` fingerprint, rebuilt the identical statement, and died the same way.
# Measured 2026-12-12: 40 consecutive ticks from 01:38 ET, every one logging
# the same `from` fingerprint dec149a4f0a6, every one burning the full 25s
# statement_timeout. A hot retry loop with zero recorded progress.
#
# The ledger below is written BEFORE the UPDATE, on its own connection, and
# commits immediately — so it survives a statement_timeout, an exception, and
# a hard kill (launchd SIGKILL / pulled plug) where no except branch ever
# runs. Each tick therefore either does new work, or backs off a recorded
# amount; it can no longer repeat the same attempt at full cadence forever.
#
# The backoff is keyed on the consecutive-failure STREAK, never on the
# fingerprint. That is deliberate: page_view_bot_hashes is day-scoped
# (ip_day_hash), so the `to` fingerprint changes nearly every cycle (see the
# EXPECTED TO FIRE MOST CYCLES note in §5c). A per-fingerprint counter would
# reset to 1 on every tick and back off never. Only a success clears it.
RESTAMP_BACKOFF_BASE_SECS = 300  # = one cadence; attempt 1 gets no penalty
RESTAMP_BACKOFF_MAX_SECS = 3600  # ceiling: retry at least hourly

# Ceiling on how much wall-clock the bidirectional forward pass covers in one
# tick. Dormant in steady state (a 5-minute cadence plus the 10-minute
# overlap is ~900s), it only engages after the walker has been stopped or
# failing for over an hour — exactly the state 40 aborted ticks left behind,
# with last_classified_ts frozen at 01:38 ET while `now` ran away from it.
# Without the clamp the first recovered tick would run the ELSE NULL arm of
# _bot_update_sql across hours of history in one statement: the LANDMINE
# WARNING in run(), and a slow statement that records nothing if it times
# out. Clamped, every tick advances last_classified_ts by at most an hour and
# COMMITS that advance, so a long gap is closed monotonically, ~12 ticks per
# hour of backlog, with no step ever repeated.
FORWARD_MAX_WINDOW_SECS = 3600


def _restamp_backoff_secs(fail_streak):
    """Seconds to wait before the next re-stamp attempt, given the number of
    consecutive attempts that have not reported success.

    Attempt 1 waits one cadence (no penalty — a single slow tick is normal),
    then doubles to the hourly ceiling: 300, 600, 1200, 2400, 3600, 3600…
    """
    n = max(1, int(fail_streak))
    return min(RESTAMP_BACKOFF_BASE_SECS * (2 ** (n - 1)), RESTAMP_BACKOFF_MAX_SECS)


#: The three reconciliation triggers that re-stamp page_views (sections 5,
#: 5b, 5c). Each keeps its OWN ledger, because they fail independently: on
#: 2026-12-12 06:43 the cohort trigger timed out while the bot_hashes one
#: would have succeeded, and a shared counter would have backed off a healthy
#: trigger on a sick one's behalf.
RESTAMP_TRIGGERS = ("cohort", "scanner", "bot_hashes")


def _ledger_keys(trigger):
    """Meta keys holding one trigger's attempt ledger.

    For trigger "bot_hashes" these are exactly the keys PR #286 shipped, so
    the live ledger carries over rather than orphaning and restarting at 0.
    """
    return {
        "streak": f"{trigger}_restamp_fail_streak",
        "next": f"{trigger}_restamp_next_attempt_ts",
        "version": f"{trigger}_restamp_attempt_version",
        "started": f"{trigger}_restamp_attempt_started_at",
    }


def _ledger_clear(trigger):
    """Cleared as a set on success so a stale deferral can never outlive the
    failure that created it."""
    k = _ledger_keys(trigger)
    return {k["streak"]: 0, k["next"]: 0, k["version"]: "", k["started"]: 0}


def _meta_int(meta, key):
    """Read an int from the TEXT-valued meta dict, tolerating '' and junk."""
    try:
        return int(meta.get(key, "0") or 0)
    except (TypeError, ValueError):
        return 0


def _attempt_restamp(trigger, version_key, meta, now, current_v, last_v, work):
    """Run one trigger's re-stamp at most once per backoff window.

    Returns "" when the trigger is healthy or owes nothing, else a one-line
    degraded banner for walker_health.

    THE ORDER OF OPERATIONS IS THE WHOLE POINT (2026-12-12). `work()` is a
    slow UPDATE that can hit the 25s statement_timeout, and the old shape
    recorded progress only by writing `version_key` AFTER it committed. A
    timeout therefore left no trace: the next tick read the same `from`
    marker, rebuilt the same statement, and died the same way -- 40 ticks on
    section 5c (01:38-05:24 ET), then the same shape again on section 5's
    cohort trigger at 06:43 ET, which also aborted the whole tick so the
    forward pass never ran.

    So the ledger is written BEFORE `work()` is called, through
    set_classification_meta's own connection, which commits immediately. It
    survives a statement_timeout, an exception, and a hard kill mid-UPDATE
    where no `except` branch ever runs.

    `version_key` is NEVER advanced on failure: those rows are still
    unstamped, and advancing it to escape the loop would silently drop bot
    coverage. The ledger breaks the loop; a pretended success would hide it.

    The backoff is keyed on the consecutive-failure STREAK, never on the
    content fingerprint -- page_view_bot_hashes is day-scoped, so the `to`
    fingerprint moves nearly every cycle and a per-fingerprint counter would
    reset to 1 every tick and back off never.
    """
    keys = _ledger_keys(trigger)
    streak = _meta_int(meta, keys["streak"])
    next_ts = _meta_int(meta, keys["next"])

    def _record(updates):
        db.set_classification_meta(updates)
        # Keep the in-tick view consistent with what was just committed.
        meta.update({k: str(v) for k, v in updates.items()})

    if not current_v or current_v == last_v:
        if streak or next_ts:
            log.info(
                "%s re-stamp no longer owed — clearing ledger "
                "(was fail_streak=%d)", trigger, streak,
            )
            _record(_ledger_clear(trigger))
        return ""

    if now < next_ts:
        # A recorded attempt has not yet earned another try. Skip the work and
        # let the rest of the tick run: coverage is deferred, never dropped,
        # because version_key is untouched and the work stays owed.
        log.warning(
            "%s re-stamp deferred: fail_streak=%d retry_in=%ds (pending %s→%s)",
            trigger, streak, next_ts - now,
            (last_v or "<empty>")[:12], current_v[:12],
        )
        return (f"{trigger}_restamp DEFERRED fail_streak={streak} "
                f"retry_in={next_ts - now}s")

    attempt_n = streak + 1
    next_attempt_ts = now + _restamp_backoff_secs(attempt_n)
    _record({
        keys["streak"]: attempt_n,
        keys["next"]: next_attempt_ts,
        keys["version"]: current_v,
        keys["started"]: now,
    })

    log.info(
        "%s advanced (%s→%s) — TRUE-only re-stamp "
        "(attempt %d, next attempt >= %d)",
        trigger, (last_v or "<empty>")[:12], current_v[:12],
        attempt_n, next_attempt_ts,
    )
    _start = time.monotonic()
    try:
        count = work()
    except Exception as exc:
        # Contained on purpose: before this, one slow trigger killed the whole
        # tick, so the forward pass never ran and last_classified_ts froze.
        # Each UPDATE runs inside conn.transaction(), so it is already rolled
        # back here and its SET LOCALs reverted with it; if the socket itself
        # is gone, the forward pass raises and the outer handler reports it.
        _ms = int((time.monotonic() - _start) * 1000)
        log.exception(
            "%s-resync FAILED (attempt %d, %dms): %s — backing off %ds; "
            "version NOT advanced, work still owed",
            trigger, attempt_n, _ms, exc, next_attempt_ts - now,
        )
        return (f"{trigger}_restamp FAILED attempt={attempt_n} after {_ms}ms: "
                f"{exc}; next attempt >= {next_attempt_ts} "
                f"(backoff {next_attempt_ts - now}s)")

    _ms = int((time.monotonic() - _start) * 1000)
    log.info(
        "%s-resync (TRUE-only): rows=%s duration_ms=%d", trigger, count, _ms,
    )
    updates = {version_key: current_v}
    updates.update(_ledger_clear(trigger))
    _record(updates)
    return ""


def _bot_pred_sql():
    """Return (pred_sql, params) — the full bot detection predicate.

    Single source of truth for classification. Wrapped two ways:
      - _bot_update_sql: CASE WHEN pred THEN TRUE ELSE NULL END for the
        forward pass (bidirectional; can NULL a stale TRUE).
      - _restamp_true_only: WHERE pred AND is_bot IS NOT TRUE for the
        cohort / scanner-combo re-stamp triggers (TRUE-only, safe over
        historical windows — honors the LANDMINE WARNING in run()).

    Table-subquery path (page_view_bot_hashes + scanner_combos_confirmed)
    keeps classification O(1) per row — no full-table subquery. row_pred
    is included explicitly for NULL-visitor_hash rows (pre-rollout era)
    that are not reachable via the hash tables. Caller must have already
    called refresh_bot_hash_tables() so the tables are current.
    """
    path_likes = " OR ".join(f"p.path LIKE %s" for _ in db.BOT_PATH_PATTERNS)
    ua_likes = " OR ".join(
        f"COALESCE(p.user_agent,'') ILIKE %s" for _ in db.BOT_UA_PATTERNS
    )
    row_pred = f"(({path_likes}) OR ({ua_likes}))"
    params = list(db.BOT_PATH_PATTERNS) + list(db.BOT_UA_PATTERNS)

    parts = [
        row_pred,
        "(p.visitor_hash IS NOT NULL AND p.visitor_hash IN ("
        "  SELECT hash FROM page_view_bot_hashes WHERE hash_type = 'visitor'"
        "))",
        "(p.ip_day_hash IS NOT NULL AND p.ip_day_hash IN ("
        "  SELECT hash FROM page_view_bot_hashes WHERE hash_type = 'ip_day'"
        "))",
        # Scanner arm reads the persistent confirmed ledger, NOT the trailing
        # 7-day snapshot in page_view_scanner_combos. This closes the amnesia
        # gap that caused the 2026-07-26 CheckHost residual (canary delta=-45
        # on rows 2026-07-19→2026-07-23): once a combo is confirmed, the
        # verdict persists after the burst decays. See
        # docs/IS_BOT_SCANNER_MEMORY_FIX_2026-07-26.md §1, §4b.
        "(p.user_agent IS NOT NULL AND (p.path, p.user_agent) IN ("
        "  SELECT path, user_agent FROM page_view_scanner_combos_confirmed"
        "))",
    ]
    # Burst-cohort predicate — only if the table exists and has rows
    parts.append(
        "(p.country IS NOT NULL AND EXISTS ("
        "  SELECT 1 FROM burst_cohort_days b"
        "  WHERE b.country = p.country AND b.path = p.path"
        "    AND b.burst_day = date_trunc('day', to_timestamp(p.ts))::DATE"
        "))"
    )
    return "(" + " OR ".join(parts) + ")", params


def _bot_update_sql():
    """Return (case_expr, params) — CASE WHEN pred THEN TRUE ELSE NULL END.
    Forward-pass classifier that can BOTH stamp TRUE and clear a stale TRUE.
    Only safe over narrow forward windows; see LANDMINE WARNING in run().
    """
    pred, params = _bot_pred_sql()
    return f"CASE WHEN {pred} THEN TRUE ELSE NULL END", params


def _classify_window(conn, ts_start, ts_end, label="window"):
    """UPDATE is_bot for all rows in [ts_start, ts_end] — bidirectional
    (both TRUE and NULL). See LANDMINE WARNING in run(): only the forward
    pass and full-resync should widen this over historical rows."""
    case_expr, params = _bot_update_sql()
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE page_views p SET is_bot = {case_expr} "
            f"WHERE p.ts >= %s AND p.ts <= %s",
            params + [int(ts_start), int(ts_end)],
        )
        count = cur.rowcount
    conn.commit()
    log.info("classified %s: ts=[%d,%d] rows=%d", label, ts_start, ts_end, count)
    return count


def _restamp_true_only(conn, ts_start, ts_end, label="window"):
    """Forward-only, TRUE-only re-stamp over [ts_start, ts_end].

    Sets is_bot=TRUE only where predicate matches AND row is currently
    NULL/FALSE. Existing TRUE stamps are never touched — safe over
    historical windows. This is the correct shape for cohort/scanner
    trigger events, which reveal NEW bot rows without invalidating old
    verdicts (the ELSE NULL branch would silently erase TRUE stamps
    whose original scanner combo has since been evicted — see LANDMINE
    WARNING in run() and docs/IS_BOT_SCANNER_MEMORY_FIX_2026-07-26.md §3).
    """
    pred, params = _bot_pred_sql()
    # work_mem/parallelism are raised INSIDE a real transaction, for the same
    # reason as the section 5c UPDATE (PR #285) and proven necessary here by
    # the 06:43 ET timeout on 2026-12-12: this statement carries FOUR IN/EXISTS
    # subplans, and at the 4MB default the visitor arm does not fit a hash
    # table, so the planner demotes it to Materialize + per-row Seq Scan.
    # Read-only EXPLAIN against production, cohort window 2026-05-12→2026-12-11
    # over 1,449,747 rows:
    #
    #   4MB  work_mem: cost 6,870,818,498  (1 Materialize, 1 subplan hashed)
    #   32MB work_mem: cost    12,896,671  (0 Materialize, all 4 hashed)
    #
    # conn.transaction() is LOAD-BEARING: rpc_loop_safe_pg_connect() sets
    # autocommit=True, and an autocommit connection never issues BEGIN, so a
    # bare SET LOCAL would expire with its own implicit transaction and be a
    # SILENT NO-OP before the UPDATE ran. It also replaces the explicit
    # conn.commit() this function used to do, and rolls the statement back on
    # the exception path so nothing leaks into the rest of the tick.
    #
    # Pinned by tests/test_restamp_trigger_ledgers.py.
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL work_mem = '32MB'")
            cur.execute(
                "SET LOCAL max_parallel_workers_per_gather = 0"
            )
            cur.execute(
                f"UPDATE page_views p SET is_bot = TRUE "
                f"WHERE p.ts >= %s AND p.ts <= %s "
                f"AND (p.is_bot IS NULL OR p.is_bot = FALSE) "
                f"AND {pred}",
                [int(ts_start), int(ts_end)] + params,
            )
            count = cur.rowcount
    log.info(
        "re-stamped %s (TRUE-only): ts=[%d,%d] rows=%d",
        label, ts_start, ts_end, count,
    )
    return count


def run():
    if not db.pg_available():
        log.error("DATABASE_URL not configured — exiting")
        sys.exit(1)

    db.write_walker_health_start(WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)
    ok, msg = False, "unknown error"

    try:
        # ── 1. Ensure schema ───────────────────────────────────────────────
        log.info("ensuring schema")
        db.ensure_is_bot_schema()

        # ── 2. Refresh #2 tables so classification uses fresh session data ──
        log.info("refreshing bot hash tables")
        db.refresh_bot_hash_tables()

        # ── 3. Read meta ───────────────────────────────────────────────────
        meta = db.get_classification_meta()
        last_ts = int(meta.get("last_classified_ts", "0"))
        last_cv = int(meta.get("last_classifier_version", "0"))
        last_cohort_v = meta.get("last_cohort_version", "")
        last_scanner_v = meta.get("last_scanner_version", "")
        last_bot_hashes_v = meta.get("last_bot_hashes_version", "")
        backfill_complete = meta.get("backfill_complete", "false") == "true"

        now = int(time.time())

        # Degraded-state banners for walker_health, one per trigger that did
        # not complete. Any entry means the run reports ok=False even though
        # the forward pass went through: a deferral must stay as loud as the
        # crash it replaced, or 40 hot failures become 40 quiet green ticks.
        restamp_states = []
        forward_state = ""

        with db.rpc_loop_safe_pg_connect() as conn:
            # ── 4. Check CLASSIFIER_VERSION ────────────────────────────────
            if last_cv != db.BOT_CLASSIFIER_VERSION:
                log.info(
                    "classifier version changed %d→%d — full resync",
                    last_cv,
                    db.BOT_CLASSIFIER_VERSION,
                )
                with conn.cursor() as cur:
                    cur.execute("SELECT MIN(ts), MAX(ts) FROM page_views")
                    oldest_ts, newest_ts = cur.fetchone()
                if oldest_ts:
                    _classify_window(conn, oldest_ts, newest_ts, label="full-resync")
                db.set_classification_meta({
                    "last_classifier_version": db.BOT_CLASSIFIER_VERSION,
                    "last_classified_ts": now,
                    "backfill_complete": "true",
                })
                db.write_heartbeat(WALKER_NAME)
                ok, msg = True, f"full resync on version bump to {db.BOT_CLASSIFIER_VERSION}"
                return

            # ── 5. Check burst_cohort_days advance ─────────────────────────
            # Was try/except-pass over SELECT MAX(created_at) — but the column
            # is `classified_at`. The typo raised UndefinedColumn, the except
            # swallowed it, current_cohort_v defaulted to "" ≠ last_cohort_v="",
            # so the branch below never fired. Historical rows for the 20
            # cohort-days added 2026-07-28 08:09 EDT (covering 05-12→07-21)
            # were never re-classified — that's the +25 canary FAIL that
            # opened this arc. Same silent-swallow class as fleet sweep
            # 7f87e72 (both members were db.write_rlusd_supply_history);
            # named twice in one day. A dead trigger must fail loud via
            # walker_health, not default-and-carry-on.
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(classified_at)::TEXT FROM burst_cohort_days"
                )
                row = cur.fetchone()
                current_cohort_v = (row[0] or "") if row else ""

            def _work_cohort():
                # WINDOW IS THE COHORT-DAYS THAT ACTUALLY ADVANCED, not
                # MIN..MAX of the whole table (2026-12-12). The old window
                # re-stamped every cohort-day on record on every advance:
                # 2026-05-12→2026-12-11, 284 cohort-days, which is what blew
                # the 25s statement_timeout at 06:43 ET. Rows for days that
                # did not move were stamped by earlier runs, so re-stamping
                # them is pure cost. Read-only EXPLAIN at 32MB work_mem:
                # whole table cost 12,896,671 vs advanced-only (156 days)
                # 10,402,312.
                #
                # Falls back to MIN..MAX when there is no last version yet
                # (first run), or if the narrow query returns nothing while
                # the max still moved — conservative, because missing a
                # cohort-day leaves real bot rows unstamped.
                with conn.cursor() as cur:
                    row = None
                    if last_cohort_v:
                        cur.execute(
                            "SELECT MIN(burst_day), MAX(burst_day) "
                            "  FROM burst_cohort_days "
                            " WHERE classified_at > %s::timestamptz",
                            [last_cohort_v],
                        )
                        row = cur.fetchone()
                    if not row or not row[0]:
                        cur.execute(
                            "SELECT MIN(burst_day), MAX(burst_day) "
                            "FROM burst_cohort_days"
                        )
                        row = cur.fetchone()
                if not row or not row[0]:
                    return 0
                import datetime
                cohort_start = int(
                    datetime.datetime.combine(
                        row[0], datetime.time.min
                    ).timestamp()
                )
                cohort_end = int(
                    datetime.datetime.combine(
                        row[1], datetime.time.max
                    ).timestamp()
                )
                return _restamp_true_only(
                    conn, cohort_start, cohort_end, label="cohort-resync"
                )

            restamp_states.append(_attempt_restamp(
                "cohort", "last_cohort_version", meta, now,
                current_cohort_v, last_cohort_v, _work_cohort,
            ))

            # ── 5b. Check page_view_scanner_combos_confirmed advance ───────
            # Sibling trigger to cohort-resync. The auto-ratchet block in
            # refresh_bot_hash_tables() inserts confirmed combos earlier
            # this same cycle (db.py:4875-4903). Without a trigger here,
            # historical rows matching a newly-confirmed (path, ua) would
            # stay unstamped until the next BOT_CLASSIFIER_VERSION bump —
            # exactly the reconciliation gap the Sunday diagnostic named.
            # TRUE-only + combo-targeted: no time window needed because a
            # combo's (path, ua) identity means every matching historical
            # row should be TRUE. Already-TRUE rows are skipped (idempotent).
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(confirmed_at)::TEXT "
                    "FROM page_view_scanner_combos_confirmed"
                )
                row = cur.fetchone()
                current_scanner_v = (row[0] or "") if row else ""

            def _work_scanner():
                # Same transaction + SET LOCAL treatment as its two siblings.
                # Read-only EXPLAIN 2026-12-12 shows this one planning as a
                # Hash Join either way (cost 64,322 at 4MB and at 32MB), so
                # unlike sections 5 and 5c there is no measured gain today — it is
                # applied because the planner's choice here is stats-dependent
                # and this is the same class of statement over the same table,
                # and because a uniform shape is what the structural test can
                # enforce for a future fourth trigger.
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL work_mem = '32MB'")
                        cur.execute(
                            "SET LOCAL max_parallel_workers_per_gather = 0"
                        )
                        cur.execute(
                            "UPDATE page_views p SET is_bot = TRUE "
                            "WHERE p.user_agent IS NOT NULL "
                            "AND (p.path, p.user_agent) IN ("
                            "  SELECT path, user_agent "
                            "  FROM page_view_scanner_combos_confirmed"
                            ") "
                            "AND (p.is_bot IS NULL OR p.is_bot = FALSE)"
                        )
                        return cur.rowcount

            restamp_states.append(_attempt_restamp(
                "scanner", "last_scanner_version", meta, now,
                current_scanner_v, last_scanner_v, _work_scanner,
            ))

            # ── 5c. Check page_view_bot_hashes content advance ─────────────
            # Third sibling in the reconciliation-surface class (see
            # docs/IS_BOT_RECONCILIATION_SURFACES.md §2 for the law).
            # refresh_bot_hash_tables() at step 2 TRUNCATE+repopulates this
            # table every cycle from trailing session data. When a new
            # (hash_type, hash) lands, historical page_views rows matching
            # that hash would otherwise not be re-classified until the next
            # BOT_CLASSIFIER_VERSION bump — hence the 07-28 +25 residue
            # that eb6c2f1 cleared instance-wise. TRUE-only + hash-targeted:
            # no time window (hashes are combo-identity like scanner combos).
            # Already-TRUE rows skipped (idempotent).
            #
            # EXPECTED TO FIRE MOST CYCLES. ip_day_hash entries are
            # day-scoped (a hash is unique per ip × day), so a new UTC day
            # creates fresh hashes and old ones age out of the trailing
            # session window; the content-hash therefore changes nearly
            # every cycle. The UPDATE is TRUE-only + idempotent so
            # correctness holds regardless of fire frequency. Duration is
            # logged on every fire so week-one cost stays visible. Prod
            # EXPLAIN ANALYZE (2026-07-28): ~30ms/fire against 116k
            # page_views / 13k bot_hashes. Escape hatch if measurement
            # shows real cost: additions-only versioning via set-difference
            # against prior hash set (deferred; not built). See §4d of the
            # doc.
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MD5(string_agg(hash_type || ':' || hash, ',' "
                    "                      ORDER BY hash_type, hash)) "
                    "FROM page_view_bot_hashes"
                )
                row = cur.fetchone()
                current_bot_hashes_v = (row[0] or "") if row else ""

            def _work_bot_hashes():
                # WHY THIS IS WRAPPED IN conn.transaction()
                # (2026-12-12, PR #285 — kept verbatim through the
                # rebase onto it).
                #
                # This UPDATE started timing out at 01:38 ET on
                # 2026-12-12 after running in ~0.4s for months. Cause:
                # autoanalyze on page_view_bot_hashes at 01:33:31 ET
                # gave the planner accurate row counts (visitor 161,819
                # / ip_day 124,097), and a hashed subplan is only chosen
                # when the estimated hash table fits work_mem. At the 4MB
                # default the VISITOR subplan no longer fit, so it was
                # demoted from `hashed SubPlan` to `Materialize` + Seq
                # Scan -- a per-row linear re-scan of 161,819 hashes
                # across 1.45M rows. Measured with EXPLAIN:
                #
                #   4MB  work_mem: cost 2,899,741,860 (SubPlan 1
                #                                      Materialize)
                #   32MB work_mem: cost        84,683 (both subplans
                #                                      hashed)
                #
                # 32MB (not 64MB) because parallel workers each get
                # their own work_mem; max_parallel_workers_per_gather = 0
                # removes the Gather node entirely, so peak stays one
                # allocation.
                #
                # conn.transaction() is LOAD-BEARING, not decoration.
                # rpc_loop_safe_pg_connect() opens the connection with
                # autocommit=True, and an autocommit connection never
                # issues BEGIN -- so a bare `SET LOCAL` would expire with
                # the SET statement's own implicit transaction and be a
                # SILENT NO-OP before the UPDATE ran. Measured
                # 2026-12-12: bare SET LOCAL left work_mem at 4MB;
                # inside BEGIN it read 32MB and reverted to 4MB after
                # COMMIT. db.py's pytest write guard documents the same
                # autocommit trap. psycopg3 emits BEGIN unconditionally
                # here (transaction.py -> _get_tx_start_command ->
                # b"BEGIN"), with no autocommit branch, which is what
                # makes SET LOCAL effective. SET LOCAL is preferred over
                # plain SET because it reverts at block exit even on an
                # exception path, so the setting cannot leak to the rest
                # of this long-lived loop.
                #
                # The txn also replaces the old explicit conn.commit():
                # leaving the block commits, and an exception rolls back
                # before _attempt_restamp records the failure.
                #
                # Pinned by tests/test_restamp_work_mem_scoped.py.
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL work_mem = '32MB'")
                        cur.execute(
                            "SET LOCAL max_parallel_workers_per_gather = 0"
                        )
                        cur.execute(
                            "UPDATE page_views p SET is_bot = TRUE "
                            "WHERE ("
                            "  (p.visitor_hash IS NOT NULL AND p.visitor_hash IN ("
                            "    SELECT hash FROM page_view_bot_hashes "
                            "    WHERE hash_type = 'visitor'))"
                            "  OR (p.ip_day_hash IS NOT NULL AND p.ip_day_hash IN ("
                            "    SELECT hash FROM page_view_bot_hashes "
                            "    WHERE hash_type = 'ip_day'))"
                            ") "
                            "AND (p.is_bot IS NULL OR p.is_bot = FALSE)"
                        )
                        return cur.rowcount

            restamp_states.append(_attempt_restamp(
                "bot_hashes", "last_bot_hashes_version", meta, now,
                current_bot_hashes_v, last_bot_hashes_v,
                _work_bot_hashes,
            ))

            # ── 6. Forward incremental pass ────────────────────────────────
            # LANDMINE WARNING (do not widen this window without the confirmed
            # ledger doing the work): _bot_update_sql produces
            # CASE WHEN pred THEN TRUE ELSE NULL END. The ELSE NULL branch is
            # correct for the ~10-minute forward window because the classifier
            # snapshot barely moves. Widening this window to cover historical
            # rows activates the ELSE NULL path against rows whose original
            # TRUE stamp came from a since-evicted scanner combo — the writer
            # would silently ERASE those correct verdicts, both arms would
            # agree they're human, and the canary would go green on destroyed
            # history rather than fixed classifier. See
            # docs/IS_BOT_SCANNER_MEMORY_FIX_2026-07-26.md §3.
            #
            # The clamp below is the second half of that warning: a tick that
            # has been dead for hours would otherwise run the ELSE NULL arm
            # over hours of history in ONE statement. See
            # FORWARD_MAX_WINDOW_SECS. last_classified_ts is set to the end of
            # what was actually classified — never to `now` — so the advance
            # is honest and the catch-up is monotonic.
            window_start = max(0, last_ts - FORWARD_OVERLAP_SECS)
            if last_ts > 0 and (now - window_start) > FORWARD_MAX_WINDOW_SECS:
                window_end = window_start + FORWARD_MAX_WINDOW_SECS
                forward_state = (
                    f"forward pass catching up: {now - window_end}s still behind "
                    f"after this tick"
                )
                log.warning(
                    "forward window clamped: last_classified_ts is %ds behind now; "
                    "classifying [%d,%d] this tick, %ds of backlog left",
                    now - last_ts, window_start, window_end, now - window_end,
                )
            else:
                window_end = now
            _classify_window(conn, window_start, window_end, label="forward-pass")
            db.set_classification_meta({"last_classified_ts": window_end})

            # ── 7. Backfill step — one day of oldest unclassified rows ─────
            if not backfill_complete:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT MIN(ts) FROM page_views WHERE is_bot IS NULL"
                    )
                    row = cur.fetchone()
                    oldest_null_ts = row[0] if row else None

                if oldest_null_ts is None or oldest_null_ts >= now - FORWARD_OVERLAP_SECS:
                    log.info("backfill complete — no more unclassified rows")
                    db.set_classification_meta({"backfill_complete": "true"})
                    backfill_complete = True
                else:
                    import datetime
                    day_dt = datetime.date.fromtimestamp(oldest_null_ts)
                    day_start = int(
                        datetime.datetime.combine(day_dt, datetime.time.min).timestamp()
                    )
                    day_end = int(
                        datetime.datetime.combine(day_dt, datetime.time.max).timestamp()
                    )
                    log.info("backfill: processing day %s", day_dt)
                    _classify_window(conn, day_start, day_end, label=f"backfill-{day_dt}")
                    db.write_heartbeat(WALKER_NAME)  # heartbeat per day-chunk

                    # Check if done after this chunk
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*) FROM page_views "
                            "WHERE is_bot IS NULL AND ts < %s",
                            [now - FORWARD_OVERLAP_SECS],
                        )
                        remaining = cur.fetchone()[0]
                    if remaining == 0:
                        db.set_classification_meta({"backfill_complete": "true"})
                        log.info("backfill complete after this chunk")

        db.write_heartbeat(WALKER_NAME)
        msg = (
            f"forward pass ok; backfill={'complete' if backfill_complete else 'in progress'}"
        )
        if forward_state:
            msg = f"{msg}; {forward_state}"
        # A contained re-stamp failure or an active deferral is still a
        # failure of this walker's job: report ok=False so walker_health and
        # the pager see it for as long as the condition lasts. The forward
        # pass's progress is already committed either way. Every trigger that
        # is failing or deferred names itself, because "one of them is sick"
        # is not actionable at 3am.
        restamp_state = "; ".join(s for s in restamp_states if s)
        if restamp_state:
            ok = False
            msg = f"{restamp_state}; {msg}"
        else:
            ok = True

    except Exception as e:
        msg = str(e)
        log.exception("is_bot_writer failed: %s", e)
    finally:
        db.write_walker_health_end(WALKER_NAME, ok=ok, message=msg)


if __name__ == "__main__":
    run()
