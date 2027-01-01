#!/usr/bin/env python3
"""is_bot column drift canary — Layer 3 cross-check.

Compares human-row counts between:
  Path A: is_bot column  (WHERE is_bot IS NOT TRUE)
  Path B: live predicate (_bot_filter_sql legacy subquery form — never deleted,
          retained permanently as the authoritative comparison arm)

Alarm on any divergence outside the in-flight window. Delivers results as
walker_health rows (name='is_bot_canary') so the existing answer_plausibility
framework sees it without a new alert path.

Runs daily via launchd.

Windows checked:
  1. Trailing 7 days, excluding the in-flight window (rows newer than
     now − 10min that the writer may not have stamped yet)
  2. Rotating historical week: (ISO_week_number % 4) + 2 weeks ago,
     deterministic — 4-position monthly rotation. Gates on
     backfill_complete=true in meta.

Acceptance test: someone reading this in six months can tell, without
looking at any other file, exactly what is being compared, over what
windows, and what a failure means. See doc string below each section.
"""
import os
import sys
import time
import datetime
import logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db

logging.basicConfig(
    format="%(asctime)s [is_bot_canary] %(levelname)s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

WALKER_NAME = "is_bot_canary"
WALKER_CADENCE_SECONDS = 86400  # daily

# Rows newer than this are excluded — the writer may not have stamped them yet.
# Writer cadence = 5min; we use 2× headroom.
IN_FLIGHT_SECS = 600


def _count_human_column(conn, ts_start, ts_end):
    """Count human rows via is_bot column: WHERE is_bot IS NOT TRUE."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM page_views "
            "WHERE is_bot IS NOT TRUE AND ts >= %s AND ts < %s",
            [int(ts_start), int(ts_end)],
        )
        return cur.fetchone()[0]


def _legacy_bot_pred():
    """Build the full legacy bot predicate using raw subqueries, independent
    of ANY module-level flag (_is_bot_column_ready, _bot_hash_table_ready,
    _burst_cohort_table_ready). Always includes all four classifier components:
    row_pred, session_pred (visitor + ip_day), scanner_pred, and cohort_pred.

    This is the permanent authoritative comparison arm for the canary — it
    must never be replaced by a table-subquery or column path, because the
    point is to verify the column against something truly independent.

    Returns (fragment, params) where fragment starts with AND NOT.
    """
    path_likes = " OR ".join("path LIKE %s" for _ in db.BOT_PATH_PATTERNS)
    ua_likes = " OR ".join(
        "COALESCE(user_agent, '') ILIKE %s" for _ in db.BOT_UA_PATTERNS
    )
    row_pred = f"(({path_likes}) OR ({ua_likes}))"
    # DISTINCT is semantics-free for `x IN (subquery)` — IN tests membership,
    # so duplicate rows in the subquery cannot change which outer rows match.
    # It is a pure planner hint, and it is load-bearing: without it Postgres
    # materialises every matching hash ROW (~150k visitor / ~134k ip_day at
    # 2026-10-10) and rescans that list per outer row, so the trailing-7d
    # count's plan cost was 716M and the statement hit the 25s
    # statement_timeout in db.rpc_loop_safe_pg_connect() on 2026-10-09 (two
    # consecutive FAILs, BetterStack incident; last green 2026-10-08).
    # Deduping first collapses the same plan to ~485k cost (~1,477x) while
    # returning identical rows. Do NOT add a ts bound here instead: the
    # unbounded window is deliberate — a visitor seen botting at ANY time
    # taints the session, and that is the invariant this arm exists to check.
    session_pred = (
        f"(visitor_hash IS NOT NULL AND visitor_hash IN ("
        f"  SELECT DISTINCT visitor_hash FROM page_views "
        f"  WHERE visitor_hash IS NOT NULL AND {row_pred}"
        f")) OR (ip_day_hash IS NOT NULL AND ip_day_hash IN ("
        f"  SELECT DISTINCT ip_day_hash FROM page_views "
        f"  WHERE ip_day_hash IS NOT NULL AND {row_pred}"
        f"))"
    )
    # Scanner arm reads the persistent confirmed ledger, matching the
    # writer's arm. This is NOT an independence violation:
    # page_view_scanner_combos_confirmed is a shared EVIDENCE table (like
    # BOT_UA_PATTERNS), not a shared STAMP table. Both arms still derive
    # each row's classification independently via row/session/scanner/cohort
    # logic; the ledger resolves "did this combo ever meet the threshold."
    # See docs/IS_BOT_SCANNER_MEMORY_FIX_2026-07-26.md §5 addendum.
    scanner_pred = (
        "(user_agent IS NOT NULL AND (path, user_agent) IN ("
        "  SELECT path, user_agent FROM page_view_scanner_combos_confirmed"
        "))"
    )
    # cohort_pred: always include if the table exists (checked by the canary
    # via try/except, not via the module flag which is Flask-app-only).
    cohort_pred = (
        "(country IS NOT NULL"
        " AND (country, path, date_trunc('day', to_timestamp(ts))::DATE)"
        "     IN (SELECT country, path, burst_day FROM burst_cohort_days))"
    )
    # ── v6 behavioural rules 3, 4 & 5, RE-DERIVED (3+4 2026-11-05, 5 2026-12-30)
    # db.refresh_bot_hash_tables() rules 3, 4 and 5 tag per-VISITOR SHAPES that
    # no path or UA fragment can express. Before this arm existed the column
    # counted them bot while this predicate still counted them human, so the
    # gap grew with every tagging run: on 2026-11-05 it reached
    # delta=-341 (3.79%) over the trailing 7d and paged BetterStack at 16:41
    # UTC. That page was a false alarm about an IMPROVEMENT -- rule 3 alone
    # accounted for 1,154 correctly-stamped rows.
    #
    # RE-DERIVED FROM page_views. Deliberately NOT a join against
    # page_view_bot_hashes, which was the first proposal: that table is the
    # writer's OUTPUT, so reading it would make both arms agree by
    # construction and the canary could no longer detect a writer that
    # stamps the WRONG rows -- the single thing it exists to catch. The
    # docstring on _count_human_predicate forbids exactly that. Contrast
    # scanner_pred above, which reads page_view_scanner_combos_confirmed: a
    # shared EVIDENCE table, permitted for the same reason this is not.
    #
    # Rule DEFINITION comes from db constants so the two implementations
    # cannot drift on what the rule means; the COMPUTATION is independent,
    # from raw rows. Both patterns are parameterised, so no literal % enters
    # the SQL (see PR #132: a bare '%.' crashed the daily report).
    contact_ts = int(time.time()) - db.CONTACT_SCANNER_LOOKBACK_DAYS * 86400
    claims_ts = int(time.time()) - db.CLAIMS_SCANNER_LOOKBACK_DAYS * 86400
    lang_ts = int(time.time()) - db.LANG_SWITCHER_LOOKBACK_DAYS * 86400
    contact_pred = (
        "(visitor_hash IS NOT NULL AND visitor_hash IN ("
        "  SELECT visitor_hash FROM page_views"
        "  WHERE visitor_hash IS NOT NULL AND ts > %s"
        "  GROUP BY visitor_hash"
        "  HAVING COUNT(*) = 1 AND COUNT(DISTINCT path) = 1"
        "     AND MIN(path) = %s"
        "     AND COUNT(*) FILTER ("
        "           WHERE referrer IS NOT NULL AND referrer <> ''"
        "         ) = 0"
        "))"
    )
    # No DISTINCT here, deliberately. `IN (subquery)` is membership, so it is
    # semantics-free either way -- and unlike the session arms it is not
    # needed as a planner hint, because this set is tiny (13 visitors at
    # 2026-11-05) rather than the ~150k the session arms dedupe. Adding it
    # would also inflate the `SELECT DISTINCT` count that
    # test_distinct_appears_exactly_twice uses to prove only the two session
    # arms carry the 2026-10-09 hint.
    claims_pred = (
        "(visitor_hash IS NOT NULL AND visitor_hash IN ("
        "  SELECT visitor_hash FROM page_views"
        "  WHERE visitor_hash IS NOT NULL AND ts > %s"
        "    AND path LIKE %s"
        "    AND SUBSTRING(referrer FROM 'https?://([^/]+)') = ANY(%s)"
        "))"
    )
    # v6 rule 5 -- /lang/<code> switcher-only fetchers (2026-12-30). Same
    # shape as contact_pred, with a PREFIX instead of an exact path because
    # the family spans ~11 locales (plus '/lang/en.php' and trailing-slash
    # variants). COUNT(DISTINCT path) = 1 still pins the visitor to exactly
    # ONE path; the prefix only widens WHICH path qualifies.
    #
    # Shipped in the SAME change as the writer arm, deliberately. The canary
    # compares the is_bot COLUMN against this live re-evaluation, so a new
    # behavioural rule that moves only the column makes the two arms measure
    # different populations -- the gap then grows with every tagging run until
    # it crosses DRIFT_TOLERANCE (1%) and pages. That is exactly what rules 3
    # and 4 did on 2026-11-05 (delta=-341, 3.79%, a false alarm about an
    # improvement) before this arm existed.
    #
    # No DISTINCT, for the same reasons as contact_pred: membership makes it
    # semantics-free, the set is small relative to the session arms, and
    # test_distinct_appears_exactly_twice proves only those two arms carry the
    # 2026-10-09 planner hint.
    lang_pred = (
        "(visitor_hash IS NOT NULL AND visitor_hash IN ("
        "  SELECT visitor_hash FROM page_views"
        "  WHERE visitor_hash IS NOT NULL AND ts > %s"
        "  GROUP BY visitor_hash"
        "  HAVING COUNT(*) = 1 AND COUNT(DISTINCT path) = 1"
        "     AND MIN(path) LIKE %s"
        "     AND COUNT(*) FILTER ("
        "           WHERE referrer IS NOT NULL AND referrer <> ''"
        "         ) = 0"
        "))"
    )
    full_pred = (
        f"({row_pred} OR {session_pred} OR {scanner_pred} OR {cohort_pred}"
        f" OR {contact_pred} OR {claims_pred} OR {lang_pred})"
    )
    params = []
    params += list(db.BOT_PATH_PATTERNS) + list(db.BOT_UA_PATTERNS)  # outer row_pred
    params += list(db.BOT_PATH_PATTERNS) + list(db.BOT_UA_PATTERNS)  # session visitor
    params += list(db.BOT_PATH_PATTERNS) + list(db.BOT_UA_PATTERNS)  # session ip_day
    # scanner_pred no longer parameterised — reads from confirmed ledger.
    # cohort_pred is not parameterised either.
    params += [contact_ts, db.CONTACT_SCANNER_PATH]
    params += [claims_ts, db.CLAIMS_SCANNER_PATH_PREFIX + "%",
               list(db.CLAIMS_REFERRER_HOSTS)]
    params += [lang_ts, db.LANG_SWITCHER_PATH_PREFIX + "%"]
    return f"AND NOT {full_pred}", params


def _count_human_predicate(conn, ts_start, ts_end):
    """Count human rows via the full legacy predicate — independent of all
    module-level flags. This is the permanent authoritative comparison arm.
    Never replace with a table-subquery path; that would defeat the canary."""
    bot_frag, bot_params = _legacy_bot_pred()
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) FROM page_views "
            f"WHERE ts >= %s AND ts < %s {bot_frag}",
            [int(ts_start), int(ts_end)] + bot_params,
        )
        return cur.fetchone()[0]


#: Charlie ruling 2026-09-08 evening — writer and live-predicate can
#: drift by up to 1% without a page. Root cause (writer + canary
#: evaluating against different bot_hashes snapshots) is filed as a
#: follow-up; this tolerance band keeps the canary honest about
#: structural drift while it holds. Any drift > 1% still pages.
DRIFT_TOLERANCE = 0.01


def _check_window(conn, label, ts_start, ts_end):
    """Compare column vs predicate count over [ts_start, ts_end).
    Returns (ok: bool, detail: str). Small drift within DRIFT_TOLERANCE
    reports as WITHIN-TOLERANCE (ok=True), not MISMATCH — this catches
    structural drift without paging on the ambient bot_hashes cache-vs-
    live noise that Charlie ruled 2026-09-08 does not warrant a red."""
    col = _count_human_column(conn, ts_start, ts_end)
    pred = _count_human_predicate(conn, ts_start, ts_end)
    delta = col - pred
    start_dt = datetime.datetime.fromtimestamp(ts_start, datetime.timezone.utc).strftime("%Y-%m-%d")
    end_dt = datetime.datetime.fromtimestamp(ts_end, datetime.timezone.utc).strftime("%Y-%m-%d")
    if delta == 0:
        detail = f"{label} [{start_dt}→{end_dt}]: humans-column={col} humans-predicate={pred} delta=0 OK"
        log.info(detail)
        return True, detail
    # Compute the drift ratio against the larger of the two counts so a
    # tiny delta on a big base doesn't page, but a tiny delta on a tiny
    # base still does.
    base = max(col, pred, 1)
    drift_ratio = abs(delta) / base
    # delta = column-humans − predicate-humans. Both count HUMANS.
    # delta > 0  → column finds MORE humans (writer under-stamps bots
    #              vs live classifier — check writer lag, cohort feed,
    #              or CLASSIFIER_VERSION bump not yet re-swept)
    # delta < 0  → column finds FEWER humans (writer over-stamps bots
    #              — likely bot_hashes cache retaining classifications
    #              the live subquery can no longer rederive, e.g. one-
    #              off probe UAs linked via visitor/ip_day session)
    if delta > 0:
        hint = "writer under-stamps: check backfill/cohort/CLASSIFIER_VERSION"
    else:
        hint = "writer over-stamps: check bot_hashes cache-vs-live drift"
    if drift_ratio <= DRIFT_TOLERANCE:
        # Within tolerance — still note the drift so a slow-growing
        # divergence surfaces in the log, but don't page.
        detail = (
            f"{label} [{start_dt}→{end_dt}]: humans-column={col} humans-predicate={pred} "
            f"delta={delta:+d} ({drift_ratio*100:.2f}%) WITHIN-TOLERANCE (≤{DRIFT_TOLERANCE*100:g}%) — {hint}"
        )
        log.info(detail)
        return True, detail
    # Above tolerance → page.
    detail = (
        f"{label} [{start_dt}→{end_dt}]: humans-column={col} humans-predicate={pred} "
        f"delta={delta:+d} ({drift_ratio*100:.2f}%) MISMATCH — exceeds {DRIFT_TOLERANCE*100:g}% tolerance — {hint}"
    )
    log.error(detail)
    return False, detail


def run():
    # Write defensive ok=False BEFORE the pg_available bail so the prior
    # ok=True row can't stay green if we exit early. No-op when PG isn't
    # configured; staleness threshold catches that case within 48h.
    db.write_walker_health_start(WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)
    if not db.pg_available():
        log.error("DATABASE_URL not configured — exiting")
        db.write_walker_health_end(
            WALKER_NAME, ok=False, message="pg_unavailable at canary start"
        )
        sys.exit(1)
    ok, messages = True, []

    try:
        meta = db.get_classification_meta()
        backfill_complete = meta.get("backfill_complete", "false") == "true"

        if not backfill_complete:
            msg = "backfill not yet complete — skipping historical-week window; trailing-7d only"
            log.info(msg)

        now = int(time.time())
        window_end = now - IN_FLIGHT_SECS  # exclude in-flight rows

        with db.rpc_loop_safe_pg_connect() as conn:
            # 2026-10-13 (Charlie): raise the statement ceiling for THIS
            # canary's connection ONLY. db.rpc_loop_safe_pg_connect() applies
            # `SET statement_timeout = '25s'` post-connect and is shared by
            # every RPC-loop walker, so widening it there would quietly lift
            # the cap for all of them. Re-SET on this connection instead:
            # the setting is session-scoped, so it dies with the conn.
            #
            # History: the 2026-10-09 FAILs were this same 25s cap at a
            # 716,462,641 plan cost. 7d83d1d (2026-10-10 09:31) fixed that
            # with the DISTINCT dedupe (~1,477x cheaper) and the 10-10 10:17
            # run went green. It has failed every run since (10-11, 10-12,
            # 10-13), so the DEDUPED plan has itself outgrown 25s as
            # page_views kept growing — a second, later regression, not the
            # Oct 9 one. The unbounded session window is deliberate (a
            # visitor seen botting at ANY time taints the session), so the
            # fix cannot be a ts bound; give the statement room instead.
            #
            # 180s is safe: this canary runs daily (cadence 86400s), holds no
            # locks (pure COUNT reads), and is the only consumer of this
            # connection. A query that cannot finish in 180s is a real
            # regression worth failing on.
            with conn.cursor() as _cur:
                _cur.execute("SET statement_timeout = '180s'")

            # ── Window 1: trailing 7 days ──────────────────────────────────
            # This is the primary liveness check. Any drift in recent data
            # shows up here within one day of the drift occurring.
            w1_ok, w1_msg = _check_window(
                conn,
                label="trailing-7d",
                ts_start=now - 7 * 86400,
                ts_end=window_end,
            )
            if not w1_ok:
                ok = False
            messages.append(w1_msg)

            # ── Window 2: rotating historical week ─────────────────────────
            # Catches drift in pre-backfill or pre-burst_cohort history that
            # the trailing-7d window would miss. Deterministic rotation:
            # (ISO week number % 4) + 2 weeks ago → 4 positions over a month.
            # Gates on backfill_complete so the canary doesn't false-alarm
            # on unclassified historical rows.
            if backfill_complete:
                iso_week = datetime.date.today().isocalendar()[1]
                weeks_ago = (iso_week % 4) + 2  # 2, 3, 4, or 5 weeks ago
                ref_monday = (
                    datetime.date.today()
                    - datetime.timedelta(
                        days=datetime.date.today().weekday()
                        + 7 * weeks_ago
                    )
                )
                hist_start = int(
                    datetime.datetime.combine(ref_monday, datetime.time.min).timestamp()
                )
                hist_end = int(
                    datetime.datetime.combine(
                        ref_monday + datetime.timedelta(days=6),
                        datetime.time.max,
                    ).timestamp()
                )
                hist_end = min(hist_end, window_end)
                if hist_end > hist_start:
                    w2_ok, w2_msg = _check_window(
                        conn,
                        label=f"historical-week(-{weeks_ago}w)",
                        ts_start=hist_start,
                        ts_end=hist_end,
                    )
                    if not w2_ok:
                        ok = False
                    messages.append(w2_msg)
            else:
                messages.append("historical-week: skipped (backfill in progress)")

        full_msg = " | ".join(messages)
        if ok:
            log.info("canary PASS: %s", full_msg)
        else:
            log.error("canary FAIL: %s", full_msg)

    except Exception as e:
        ok = False
        full_msg = f"canary error: {e}"
        log.exception("is_bot_canary failed: %s", e)

    db.write_walker_health_end(WALKER_NAME, ok=ok, message=full_msg)

    # BetterStack heartbeat — success-path ONLY. A canary FAIL skips this
    # ping, so BetterStack fires an incident within the 24h+2h grace
    # window. Missing URL = visible skip (log line, never fail the canary
    # because the external monitor isn't configured). Silent-skip on 07-29
    # /30/31 concealed a sourced-but-not-exported env var for three days;
    # visible-skip prevents that failure mode's recurrence.
    if ok:
        url = os.environ.get("BETTERSTACK_IS_BOT_CANARY_URL")
        if url:
            try:
                import ssl
                import urllib.request
                # python.org 3.14 ships without linking to a system cert
                # bundle; default paths at
                # /Library/Frameworks/Python.framework/.../etc/openssl/
                # don't exist. Use certifi's bundle directly so the ping
                # verifies HTTPS without depending on the post-install
                # "Install Certificates.command" ever having been run.
                import certifi
                ctx = ssl.create_default_context(cafile=certifi.where())
                with urllib.request.urlopen(url, timeout=10, context=ctx) as resp:
                    resp.read()
                log.info("betterstack ping ok")
            except Exception as e:  # noqa: BLE001 — ping is best-effort
                log.warning("betterstack ping failed (canary still PASS): %s", e)
        else:
            log.warning("betterstack skip: URL not in environment "
                        "(BETTERSTACK_IS_BOT_CANARY_URL) — external monitor "
                        "will page within the 24h+2h grace window if this persists")


if __name__ == "__main__":
    run()
