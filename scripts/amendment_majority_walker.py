"""Amendment majority walker — record Majorities transitions at flag ledgers.

Charlie ruling 2026-09-25: after five outlets (CoinDesk, Yahoo/TheStreet,
Blockto, WordUp, Crinance) printed "PermissionDelegationV1_1 activates
Oct 5 11:18 UTC" sourced to /amendments — a date that was CORRECT at
publication but silently slipped to Oct 8 21:25 UTC when the majority
reset — we record majority gained/lost/regained transitions at the moment
they happen instead of bisecting flag ledgers after the fact.

What it does (READ-ONLY against XRPL, writes only to our own PG history
table):
  1. Read the Amendments ledger object (7DB0788C…) from our own node at
     the current validated ledger.
  2. For each amendment currently in `Majorities`, upsert an
     amendment_majority_history row keyed by (amendment_hash,
     majority_close_time). majority_close_time is stable for the life of
     a continuous majority window and CHANGES on reset — so a new
     CloseTime for the same amendment is a NEW row = a recorded reset.
  3. For any amendment_hash that has an OPEN row (removed_seen_ledger IS
     NULL and enabled_seen_ledger IS NULL) whose majority_close_time is
     NOT in the current Majorities set, look at WHY it left:
       - hash now in the ledger's `Amendments` (enabled) array → the
         14-day window completed and the amendment turned ON. Stamp
         enabled_* (ledger + close time). This is the normal, expected
         end of a majority window — NOT a loss.
       - hash in neither Majorities nor Amendments → support dropped and
         the majority was lost. Stamp removed_*.
     (Charlie fix 2026-10-07: before this, every departure was stamped
     removed_*, so an amendment that ACTIVATED would have been shown on
     /amendments as "majority lost — superseded" on the day it went live.)
  4. activation_eta = majority_close_time + 14 days (1,209,600 s), the
     same window rippled uses and amendments_state.py already applies.

Cadence: intended to run at flag-ledger granularity (every 256 ledgers,
~15 min) from launchd. Each run is a point observation; first_seen /
last_seen bracket the window we actually watched it present. Idempotent:
re-running at the same ledger only advances last_seen.

Source label: 'own_node_flag_ledger'. This is a first-party ledger read,
NOT a VHS reconstruction — distinct provenance from
amendment_tally_reconstructions.

Read path: jj-style read of the ledger object; the ONLY write is to
amendment_majority_history via the walker env (owner creds through the
launchd wrapper, same as every other walker). Never writes to the app.

Usage:
    python3 scripts/amendment_majority_walker.py
    python3 scripts/amendment_majority_walker.py --ledger 107212033   # pin a ledger (backfill)
    python3 scripts/amendment_majority_walker.py --dry-run            # print, don't write
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import httpx  # noqa: E402

import db  # noqa: E402
import xrpl_client as xc  # noqa: E402
from amendment_threshold import eighty_percent_line  # noqa: E402

# walker_health identity (2026-11-02). Until now this walker wrote NO
# walker_health row at all, so its only health signal was out.log and
# l1_pager could not see it: 126 QueryCanceled aborts accumulated over weeks
# without a single page. It is the first-party record of amendment
# activation transitions, which makes silence the worst possible failure
# mode -- and fixCleanup3_4_0 activates 2026-11-04 14:46 UTC.
# Name must match the walker_scope_declarations row exactly.
WALKER_NAME = "amendment_majority_walker"
WALKER_CADENCE_SECONDS = 900  # StartInterval=900 in the plist

XRPL_EPOCH_OFFSET = 946684800
AMENDMENTS_LEDGER_INDEX = (
    "7DB0788C020F02780A673DC74757F23823FA3014C1866E72CC4CD8B226CD6EF4"
)
ACTIVATION_WINDOW_SECONDS = 14 * 24 * 3600  # 1,209,600


def _iso(xrpl_close):
    """XRPL epoch seconds -> UTC ISO string."""
    if xrpl_close is None:
        return None
    return time.strftime(
        "%Y-%m-%dT%H:%M:%SZ",
        time.gmtime(int(xrpl_close) + XRPL_EPOCH_OFFSET),
    )


def _post(method, params):
    """Own-node-first RPC. Falls back to public nodes like xrpl_client does,
    but this walker only READS, so a public fallback is acceptable for
    resilience (the value we write is the ledger's own Majority.CloseTime,
    identical whichever honest node serves it)."""
    body = {"method": method, "params": [params]}
    last_err = None
    for url in [xc.LOCAL_NODE] + xc.PUBLIC_NODES:
        try:
            r = httpx.post(url, json=body, timeout=20)
            res = r.json().get("result", {})
            if res and res.get("status") != "error":
                return res, url
            last_err = res.get("error_message") or res.get("error")
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
            continue
    raise RuntimeError(f"all nodes failed for {method}: {last_err}")


def read_state(ledger_index="validated"):
    """Return (ledger_idx, ledger_close_time, src,
               {hash: (name, close_time)}, enabled_hashes).

    enabled_hashes is the ledger's `Amendments` array (every amendment
    enabled on-chain as of this ledger), uppercased, as a set."""
    feat, _ = _post("feature", {})
    features = feat.get("features") or {}
    names = {
        h: (i.get("name") if isinstance(i, dict) else None)
        for h, i in features.items()
    }
    le, src = _post(
        "ledger_entry",
        {"index": AMENDMENTS_LEDGER_INDEX, "ledger_index": ledger_index},
    )
    node = le.get("node") or {}
    lidx = le.get("ledger_index")
    # this ledger's own close time (for first/last/removed stamping)
    lr, _ = _post("ledger", {"ledger_index": lidx or ledger_index})
    lclose = (lr.get("ledger") or {}).get("close_time")
    majorities = {}
    for entry in node.get("Majorities") or []:
        m = (entry or {}).get("Majority") or {}
        h = m.get("Amendment")
        if not h:
            continue
        majorities[h] = (names.get(h), m.get("CloseTime"))
    enabled_hashes = {str(h).upper() for h in (node.get("Amendments") or []) if h}
    return lidx, lclose, src, majorities, enabled_hashes


# 2026-10-08 (Charlie): record the TRUE enable point, not "first ledger our
# 15-minute walker happened to see it". rippled enables an amendment with an
# EnableAmendment pseudo-transaction (no tfGotMajority/tfLostMajority flag)
# in the ledger right after a flag ledger. For PermissionDelegationV1_1 that
# was ledger 107,524,865 at 21:29:50Z; the walker had stamped 107,524,984 /
# 21:37:31Z — 8 minutes and 119 ledgers late. We now walk back over flag
# ledgers from the ledger we observed it in and find that pseudo-tx.
MAX_FLAG_LEDGERS_BACK = int(os.environ.get("MAJORITY_WALKER_ENABLE_SCAN", "96"))  # 96 x ~15 min = 24 h
TF_GOT_MAJORITY = 0x00010000
TF_LOST_MAJORITY = 0x00020000


def find_enable_amendment_tx(amendment_hash, observed_ledger, max_back=None):
    """Return {"ledger": int, "close_time": int, "tx_hash": str} for the
    EnableAmendment pseudo-tx that enabled `amendment_hash`, scanning the
    ledger after each flag ledger backwards from `observed_ledger`. None if
    not found within max_back flag ledgers or on any RPC failure (caller
    then keeps the observed values — never blocks the stamp)."""
    max_back = MAX_FLAG_LEDGERS_BACK if max_back is None else max_back
    h = str(amendment_hash).upper()
    try:
        observed_ledger = int(observed_ledger)
    except (TypeError, ValueError):
        return None
    flag = observed_ledger - (observed_ledger % 256)
    for _ in range(max_back):
        cand = flag + 1
        if cand > observed_ledger:
            flag -= 256
            continue
        try:
            lr, _src = _post("ledger", {"ledger_index": cand,
                                        "transactions": True, "expand": True})
        except Exception:  # noqa: BLE001
            return None
        ledger = lr.get("ledger") or {}
        for tx in ledger.get("transactions") or []:
            t = tx.get("tx_json", tx) if isinstance(tx, dict) else {}
            if (t.get("TransactionType") == "EnableAmendment"
                    and str(t.get("Amendment", "")).upper() == h
                    and not (int(t.get("Flags") or 0) & (TF_GOT_MAJORITY | TF_LOST_MAJORITY))):
                tx_hash = tx.get("hash") or t.get("hash")
                return {"ledger": cand, "close_time": ledger.get("close_time"),
                        "tx_hash": tx_hash}
        flag -= 256
    return None


def classify_departures(open_rows, present_keys, enabled_hashes):
    """Pure: split OPEN history rows that are no longer in Majorities into
    (enabled, lost).

    open_rows     : iterable of (amendment_hash, majority_close_time)
    present_keys  : set of (amendment_hash, majority_close_time) currently
                    in the ledger's Majorities
    enabled_hashes: set of amendment hashes currently in the ledger's
                    Amendments (enabled) array

    A row still present is neither. A departed row whose hash is enabled
    on-chain is `enabled`; a departed row whose hash is in neither array is
    `lost`. Hash comparison is case-insensitive."""
    enabled_upper = {str(h).upper() for h in (enabled_hashes or set())}
    enabled, lost = [], []
    for h, ct in open_rows:
        if (h, ct) in present_keys:
            continue
        if str(h).upper() in enabled_upper:
            enabled.append((h, ct))
        else:
            lost.append((h, ct))
    return enabled, lost


def _as_of_date(xrpl_close):
    """UTC calendar date of an XRPL close time, as 'YYYY-MM-DD'.

    The tally table is keyed by `as_of_date`, so this is how a majority window
    is matched to the roll call that formed it.
    """
    if xrpl_close is None:
        return None
    return dt.datetime.fromtimestamp(
        int(xrpl_close) + XRPL_EPOCH_OFFSET, tz=dt.timezone.utc
    ).date().isoformat()


def _vote_at(cur, amendment_hash, majority_close_time):
    """UNL votes + 80% line + validations heard for the roll call that formed
    THIS majority window.

    Owner ruling 2026-12-25: every number in a majority-history line must come
    from the same roll call -- the one at the majority window, not the newest.

    This used to be `ORDER BY as_of_date DESC LIMIT 1`, i.e. whatever the tally
    said most recently, stamped onto a row keyed by a majority window that
    could be weeks older. fixCleanup3_5_0 is the proof: its window closed
    2026-12-17 when 34 validators were heard with 28 yes (line 27, bar 28 --
    it PASSED), but the newest tally row was 2026-12-24 with 35 heard, which
    would have published a bar of 29 against 28 yes and called a passing
    amendment one vote short. The row's own key says 12-17; the numbers on it
    must describe 12-17.

    So: the most recent roll call AT OR BEFORE the window close. That is the
    tally that was standing when the majority formed. All three values come
    from that one row, and the caller writes them as a set, so the "yes",
    the line and the validations can never describe different days.

    The LINE is re-derived here by flooring the validations rather than read
    out of `unl_threshold`, because rows written before the 2026-12-25
    root-cause fix carry upstream's rounded-UP value (ceil, e.g. 28 for 34
    validations where rippled says 27). Deriving it means the historical rows
    publish rippled's real line without needing to be rewritten.

    Returns (votes, line, validations); any element may be None, and a None
    validations makes the bar underivable rather than guessable.
    """
    as_of = _as_of_date(majority_close_time)
    if as_of is None:
        return (None, None, None)
    try:
        cur.execute(
            """
            SELECT unl_votes_count, unl_validations
              FROM amendment_tally_reconstructions
             WHERE amendment_hash = %s
               AND as_of_date <= %s::date
             ORDER BY as_of_date DESC
             LIMIT 1
            """,
            (amendment_hash, as_of),
        )
        row = cur.fetchone()
        if not row:
            return (None, None, None)
        votes, validations = row[0], row[1]
        return (votes, eighty_percent_line(validations), validations)
    except Exception:  # noqa: BLE001
        return (None, None, None)


def run(ledger_index="validated", dry_run=False):
    lidx, lclose, src, majorities, enabled_hashes = read_state(ledger_index)
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[majority_walker] ledger={lidx} close={_iso(lclose)} "
          f"src={src} majorities={len(majorities)} "
          f"enabled_on_ledger={len(enabled_hashes)} dry_run={dry_run}")

    upserts = []
    for h, (name, close_time) in majorities.items():
        act_close = (close_time + ACTIVATION_WINDOW_SECONDS
                     if close_time is not None else None)
        upserts.append((h, name, close_time, act_close))
        print(f"  present: {name or h[:12]} close={_iso(close_time)} "
              f"-> activation {_iso(act_close)}")

    if dry_run:
        print("[majority_walker] dry-run: no writes")
        return {"ledger": lidx, "present": len(majorities), "wrote": 0}

    wrote = 0
    removed = 0
    enabled = 0
    backfilled = 0
    ddl_deferred = False
    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            # 0) additive schema step so this walker never fails on a DB
            #    that has not had migrations/2026_10_08_* applied.
            #
            #    CHECK THE CATALOG FIRST (owner ruling 2026-11-02). Until now
            #    this fired a bare ADD COLUMN IF NOT EXISTS on EVERY tick.
            #    That is idempotent in EFFECT but not free: ADD COLUMN takes
            #    ACCESS EXCLUSIVE even when the column already exists, because
            #    Postgres must lock the relation to decide there is nothing to
            #    do. At StartInterval=900 this walker fires 96x/day, so a tick
            #    lands inside the 22:00 ET pg_backup window most nights.
            #    pg_dump holds ACCESS SHARE on every table for the whole run
            #    (~19 min on 2026-11-01) and Postgres's lock queue is FIFO —
            #    so the ALTER did not merely wait, every reader arriving after
            #    it queued BEHIND it, /amendments included. It then burned the
            #    full 25s statement_timeout set in db.pg_connect() and died
            #    with QueryCanceled, taking the tick's real work (the majority
            #    upserts below) down with it. 126 such aborts are recorded in
            #    launchd_logs/amendment_majority_walker.err.log; the 22:05 one
            #    on 2026-11-01 is the one that surfaced this.
            #
            #    information_schema.columns is a cheap catalog read that takes
            #    no lock on the table, so the steady state (column present,
            #    which is production today) now costs one SELECT and cannot
            #    enter a lock queue at all.
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                " WHERE table_name = 'amendment_majority_history' "
                "   AND column_name = 'enabled_tx_hash'"
            )
            if cur.fetchone() is None:
                # Genuinely missing, so the DDL has to run — but it must never
                # be able to park an ACCESS EXCLUSIVE lock in front of
                # /amendments readers. lock_timeout=2s turns a collision into
                # "deferred, retries in 15 minutes" instead of a 25s stall
                # plus a lost tick. SET LOCAL keeps it scoped to this
                # transaction rather than leaking onto a pooled session.
                try:
                    cur.execute("SET LOCAL lock_timeout = '2s'")
                    cur.execute(
                        "ALTER TABLE amendment_majority_history "
                        "ADD COLUMN IF NOT EXISTS enabled_tx_hash TEXT"
                    )
                except Exception as e:  # noqa: BLE001 — deferred, not broken
                    # The upserts below do not read or write enabled_tx_hash,
                    # so a deferred migration must not cost the tick. That
                    # exact conflation is what the 126 aborts bought us.
                    conn.rollback()
                    ddl_deferred = True
                    print(f"[majority_walker] enabled_tx_hash DDL deferred "
                          f"({type(e).__name__}); continuing with upserts")

            # 2026-12-25: same catalog-first shape for unl_validations.
            #
            # Deliberately SECOND. test_run_checks_the_catalog_before_any_ddl
            # pins the FIRST statement of the tick to the enabled_tx_hash
            # catalog read, and that guard is about the contract "never park an
            # ACCESS EXCLUSIVE lock in front of /amendments readers" -- which
            # this block honours identically. Putting this one first passed its
            # own catalog check but renamed the column in that assertion, so the
            # guard failed on correct code. Ordering around it keeps the
            # existing test intact rather than re-baselining it.
            #
            # Unlike enabled_tx_hash, the upserts below DO write this column,
            # so a deferral costs this tick's validations -- the row still
            # lands, the bar just stays underivable until the next tick -- and
            # never the tick itself.
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                " WHERE table_name = 'amendment_majority_history' "
                "   AND column_name = 'unl_validations'"
            )
            have_validations_col = cur.fetchone() is not None
            if not have_validations_col:
                try:
                    cur.execute("SET LOCAL lock_timeout = '2s'")
                    cur.execute(
                        "ALTER TABLE amendment_majority_history "
                        "ADD COLUMN IF NOT EXISTS unl_validations SMALLINT"
                    )
                    have_validations_col = True
                except Exception as e:  # noqa: BLE001 — deferred, not broken
                    conn.rollback()
                    ddl_deferred = True
                    print(f"[majority_walker] unl_validations DDL deferred "
                          f"({type(e).__name__}); upserts continue without it")

            # 1) upsert present majorities
            for h, name, close_time, act_close in upserts:
                # Pinned to THIS window's roll call, not the newest tally.
                vc, thr, val = _vote_at(cur, h, close_time)
                cur.execute(
                    """
                    INSERT INTO amendment_majority_history (
                        amendment_hash, amendment_name,
                        majority_close_time, majority_close_iso,
                        activation_eta_close, activation_eta_iso,
                        first_seen_ledger, first_seen_close_time, first_seen_iso,
                        last_seen_ledger, last_seen_close_time, last_seen_iso,
                        vote_count_at_first, unl_threshold, unl_validations,
                        source, updated_at_iso
                    ) VALUES (
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                    )
                    ON CONFLICT (amendment_hash, majority_close_time) DO UPDATE SET
                        amendment_name = COALESCE(EXCLUDED.amendment_name,
                                                  amendment_majority_history.amendment_name),
                        last_seen_ledger     = EXCLUDED.last_seen_ledger,
                        last_seen_close_time = EXCLUDED.last_seen_close_time,
                        last_seen_iso        = EXCLUDED.last_seen_iso,
                        updated_at_iso       = EXCLUDED.updated_at_iso,
                        -- 2026-12-25: the three roll-call numbers move as ONE
                        -- SET, or not at all. They all come from the single
                        -- tally row at this majority window (_vote_at), so
                        -- refreshing them is idempotent rather than churn --
                        -- the window is fixed, so the source row is fixed.
                        --
                        -- Updating only `unl_validations` here (the first cut
                        -- of this change) is what produced a line reading
                        -- "25 yes + needs 29 of 35": a vote count frozen at
                        -- first observation beside validations refreshed every
                        -- 15 minutes, i.e. three different roll calls in one
                        -- sentence. COALESCE keeps a known value rather than
                        -- letting a tally gap blank out what we already had.
                        vote_count_at_first  = COALESCE(
                            EXCLUDED.vote_count_at_first,
                            amendment_majority_history.vote_count_at_first),
                        unl_threshold        = COALESCE(
                            EXCLUDED.unl_threshold,
                            amendment_majority_history.unl_threshold),
                        unl_validations      = COALESCE(
                            EXCLUDED.unl_validations,
                            amendment_majority_history.unl_validations)
                    """,
                    (
                        h, name, close_time, _iso(close_time),
                        act_close, _iso(act_close),
                        lidx, lclose, _iso(lclose),
                        lidx, lclose, _iso(lclose),
                        vc, thr, val,
                        "own_node_flag_ledger", now_iso,
                    ),
                )
                wrote += 1

            # 2) close out open rows whose (hash, close_time) is no longer in
            #    Majorities. ENABLED (hash now in Amendments) vs LOST (in
            #    neither) — see classify_departures.
            present_keys = {(h, ct) for h, (_, ct) in majorities.items()}
            cur.execute(
                """
                SELECT amendment_hash, majority_close_time
                  FROM amendment_majority_history
                 WHERE removed_seen_ledger IS NULL
                   AND enabled_seen_ledger IS NULL
                """
            )
            went_enabled, went_lost = classify_departures(
                cur.fetchall(), present_keys, enabled_hashes)
            for h, ct in went_enabled:
                exact = find_enable_amendment_tx(h, lidx)
                e_ledger, e_close, e_tx = (
                    (exact["ledger"], exact["close_time"], exact["tx_hash"])
                    if exact else (lidx, lclose, None))
                cur.execute(
                    """
                    UPDATE amendment_majority_history
                       SET enabled_seen_ledger = %s,
                           enabled_close_time  = %s,
                           enabled_iso         = %s,
                           enabled_tx_hash     = %s,
                           updated_at_iso      = %s
                     WHERE amendment_hash = %s
                       AND majority_close_time = %s
                       AND removed_seen_ledger IS NULL
                       AND enabled_seen_ledger IS NULL
                    """,
                    (e_ledger, e_close, _iso(e_close), e_tx, now_iso, h, ct),
                )
                enabled += 1
                print(f"  ENABLED stamped: {h[:12]} close_time={_iso(ct)} "
                      f"enabled at ledger {e_ledger} ({_iso(e_close)}) "
                      f"tx={e_tx or 'not found; observed ledger used'}")
            # 3) backfill: rows stamped enabled before this walker knew how to
            #    find the EnableAmendment pseudo-tx carry the OBSERVED ledger.
            #    Resolve them to the true enable point (bounded, best-effort).
            cur.execute(
                """
                SELECT amendment_hash, majority_close_time, enabled_seen_ledger
                  FROM amendment_majority_history
                 WHERE enabled_seen_ledger IS NOT NULL
                   AND enabled_tx_hash IS NULL
                 ORDER BY enabled_seen_ledger DESC
                 LIMIT 5
                """
            )
            for h, ct, seen in cur.fetchall() or []:
                exact = find_enable_amendment_tx(h, seen)
                if not exact:
                    continue
                cur.execute(
                    """
                    UPDATE amendment_majority_history
                       SET enabled_seen_ledger = %s,
                           enabled_close_time  = %s,
                           enabled_iso         = %s,
                           enabled_tx_hash     = %s,
                           updated_at_iso      = %s
                     WHERE amendment_hash = %s
                       AND majority_close_time = %s
                       AND enabled_tx_hash IS NULL
                    """,
                    (exact["ledger"], exact["close_time"], _iso(exact["close_time"]),
                     exact["tx_hash"], now_iso, h, ct),
                )
                backfilled += 1
                print(f"  ENABLED corrected: {h[:12]} observed ledger {seen} -> "
                      f"true enable ledger {exact['ledger']} ({_iso(exact['close_time'])}) "
                      f"tx={exact['tx_hash']}")
            for h, ct in went_lost:
                cur.execute(
                    """
                    UPDATE amendment_majority_history
                       SET removed_seen_ledger = %s,
                           removed_close_time  = %s,
                           removed_iso         = %s,
                           updated_at_iso      = %s
                     WHERE amendment_hash = %s
                       AND majority_close_time = %s
                       AND removed_seen_ledger IS NULL
                       AND enabled_seen_ledger IS NULL
                    """,
                    (lidx, lclose, _iso(lclose), now_iso, h, ct),
                )
                removed += 1
                print(f"  REMOVED stamped: {h[:12]} close_time={_iso(ct)} "
                      f"gone as of ledger {lidx} ({_iso(lclose)})")
        conn.commit()

    print(f"[majority_walker] wrote/updated={wrote} "
          f"enabled_stamped={enabled} enabled_corrected={backfilled} "
          f"removed_stamped={removed}")
    return {"ledger": lidx, "present": len(majorities),
            "wrote": wrote, "enabled": enabled, "removed": removed,
            "backfilled": backfilled, "ddl_deferred": ddl_deferred}


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--ledger", default="validated",
                   help="Ledger index to read (default: validated). "
                        "Pass a specific index for backfill.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print observed majorities; write nothing.")
    args = p.parse_args()
    ledger = args.ledger
    if ledger != "validated":
        ledger = int(ledger)

    # --dry-run deliberately does NOT stamp walker_health. It is a read-only
    # inspection mode a human runs by hand; stamping it would let a manual
    # invocation mask a dead scheduled tick, which is the exact illusion
    # this change exists to remove.
    if args.dry_run:
        run(ledger_index=ledger, dry_run=True)
        return 0

    db.write_walker_health_start(WALKER_NAME,
                                 cadence_seconds=WALKER_CADENCE_SECONDS)
    t0 = time.time()
    try:
        out = run(ledger_index=ledger, dry_run=False)
    except Exception as e:  # noqa: BLE001 -- must record the failure, then re-raise
        # Record BEFORE re-raising. A walker that dies silently is what let
        # the statement-timeout aborts run for weeks unpaged; the traceback
        # still goes to err.log for the operator.
        db.write_walker_health_end(
            WALKER_NAME, ok=False, message=f"{type(e).__name__}: {e}")
        raise

    # findings_count is a distinct signal from ok: a deferred schema step is
    # a clean run that still needs a human eye, so it reports ok=True with
    # findings=1 rather than a false failure.
    findings = 1 if out.get("ddl_deferred") else 0
    msg = (f"ledger={out.get('ledger')} present={out.get('present')} "
           f"wrote={out.get('wrote')} enabled={out.get('enabled')} "
           f"corrected={out.get('backfilled')} removed={out.get('removed')} "
           f"ddl_deferred={bool(out.get('ddl_deferred'))} "
           f"elapsed={time.time() - t0:.1f}s")
    db.write_walker_health_end(WALKER_NAME, ok=True, message=msg,
                               findings_count=findings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
