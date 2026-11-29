"""token_facts_writer — the inserter token_facts never had.

WHY THIS EXISTS
---------------
Measured 2026-11-28: `token_facts` held 16,742 rows sharing ONE
microsecond-identical `observed_at` of 2026-09-07 00:19:40 UTC. `git log -S`
across all branches finds no commit that ever wrote it, so the Sep 7 load
came from an out-of-band script that was never committed. A table populated
by something that does not exist in the repo has nobody to re-run it, and it
sat 82 days stale while `/tokens` ranked on its numbers and the agent tier
advertised them as "<= 30min" fresh.

PHASE 1 ONLY (Charlie 2026-11-28). Refresh `trades_30d` / `trades_90d` as
rollups over `token_volume`, insert currencies newly seen there, and
recompute `decoded_name` / `ticker_collision` for every row. Non-trading
discovery via issuer `account_lines` is phase 2 and deliberately absent.

WINDOW HONESTY. `token_volume` is hourly and starts 2026-05-08 13:00 UTC
(204 days as of writing), so a 90d window fits with headroom. But the writer
records the window's ACTUAL start beside the counts rather than implying a
full 90 days unconditionally -- a `trades_90d` computed when the table was
younger would have been silently truncated. There is also one known 3-hour
hole (2026-09-10 08:00-10:00 UTC) inside the 90d window, so `trades_90d`
under-counts by whatever traded then. Stated, not hidden.

"MARKED DEAD" IS DELIBERATELY NOT CALLED THAT. With phase 2 deferred the
writer cannot know a currency ceased to exist -- only that it has no trades
inside the window. Those are different claims, and `token_volume` silence
is the weaker one: a real RWA token can hold supply for years without a
single trade. So rows that fall out of the window are marked
`no_recent_trades`, keep their row and their history, and are NOT deleted.
Calling that "dead" would be the same overclaim as reading an unreachable
source as a clean bill of health.

SAFETY. --dry-run writes nothing at all. The real run copies the table to a
dated backup FIRST, inside the same transaction boundary, and refuses to
proceed if the copy fails.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sys

WALKER_NAME = "token_facts_writer"
# 6h. trades_30d is a 30-DAY window; it cannot meaningfully move in 30
# minutes, which is why the old "<= 30min" advertisement was wrong on its
# own terms. Keep equal to the plist StartInterval.
WALKER_CADENCE_SECONDS = 21600

# ── The rolling pre-write backup (Charlie decision 2026-11-28, option 3) ──
#
# ONE table, replaced every run inside the SAME transaction as the write, so
# it always holds the state immediately before the latest write.
#
# Why the previous design could not stay. It was
# a single BACKUP_TABLE constant naming a DATE-STAMPED table, plus a
# refuse-to-clobber guard. Correct for a one-shot owner-approved run and
# fatal for a scheduled one: the name was a constant, that table now
# exists, so every 6-hourly run would have raised "already exists",
# driving walker_health to ok=False with climbing consecutive_failures and
# paging forever. Caught before installing the plist, not after.
#
# Rejected alternatives: a per-run dated name (4 tables/day, needs a
# retention rule), and backing up only when the plan is large (makes the
# safety net conditional on a heuristic, which is how safety nets quietly
# stop existing).
#
# DROP + CREATE are transactional in Postgres, so a failed write rolls back
# the backup swap too -- the live table AND the previous backup are both
# left exactly as they were. That is the property the tests pin.
ROLLING_BACKUP_TABLE = "token_facts_backup_prev"

# There is also a one-shot dated snapshot, taken by hand before the FIRST
# refresh, holding the original 16,742 rows. The writer must never touch,
# drop, rename or read it: it is the only record of the state before
# token_facts was ever refreshed, and the rolling table above is overwritten
# every run so it cannot serve that purpose.
#
# Its name is deliberately NOT written anywhere in this module -- not even
# as a constant, a comment, or a concatenation. A first draft defined it as
# "token_facts_backup_" + the date, which would have passed a source-grep
# test while leaving the module perfectly able to reference the table. The
# guarantee is only real if the identifier is absent, so the test greps this
# file for the dated prefix and fails on any occurrence.

WINDOW_30D_HOURS = 30 * 24
WINDOW_90D_HOURS = 90 * 24

log = logging.getLogger(WALKER_NAME)


def _hour_now() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() // 3600)


def _iso(hour_bucket: int) -> str:
    return dt.datetime.fromtimestamp(hour_bucket * 3600, dt.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


# ── pure computation ────────────────────────────────────────────────

def decode_facts(currency_hex: str) -> dict:
    """decoded_name / decode_kind / non_standard_code for one code.

    Delegates to token_naming.decode_currency so decode behaviour stays
    identical to /whales, /check and /tokens. Reimplementing the decode
    here would create a second truth that drifts.
    """
    from token_naming import decode_currency

    d = decode_currency(currency_hex) or {}
    kind = d.get("kind")
    return {
        "decoded_name": d.get("display") if kind == "decoded" else None,
        "decode_kind": kind,
        # A 40-hex code that does not decode cleanly is the non-standard
        # case readers are warned about on /tokens.
        "non_standard_code": bool(d.get("is_hex_40") and kind != "decoded"),
    }


def collision_facts(decoded_name: str | None, issuer: str,
                    canonical: dict) -> dict:
    """ticker_collision / ticker_collision_of against the curated registry.

    A collision is a token whose DECODED ticker matches a curated brand
    ticker while its issuer is NOT one of that brand's canonical issuers --
    i.e. it is borrowing a well-known name. An entry with
    no_official_xrpl_issuer cannot be impersonated by issuer mismatch,
    because there is no official issuer to mismatch against, so it is
    skipped rather than flagging every holder of that ticker.
    """
    if not decoded_name:
        return {"ticker_collision": False, "ticker_collision_of": None}
    entry = canonical.get(decoded_name.upper()) or canonical.get(decoded_name)
    if not isinstance(entry, dict):
        return {"ticker_collision": False, "ticker_collision_of": None}
    if entry.get("no_official_xrpl_issuer"):
        return {"ticker_collision": False, "ticker_collision_of": None}
    issuers = entry.get("canonical_issuers") or []
    if issuer in issuers:
        return {"ticker_collision": False, "ticker_collision_of": None}
    return {"ticker_collision": True,
            "ticker_collision_of": entry.get("brand") or decoded_name}


def load_canonical(path: str | None = None) -> dict:
    here = os.path.dirname(os.path.abspath(__file__))
    p = path or os.path.join(here, "ticker_canonical_issuers.json")
    try:
        with open(p) as f:
            return json.load(f) or {}
    except Exception:
        log.warning("canonical ticker registry unreadable; collisions skipped")
        return {}


def plan_changes(existing: dict, volume: dict, canonical: dict) -> dict:
    """Pure diff. `existing` and `volume` are keyed (currency_hex, issuer).

    Returns the plan without touching any database, so --dry-run and the
    real run compute the SAME answer from the same function and a test can
    pin it without Postgres.
    """
    added, changed, no_recent = [], [], []
    for key, counts in volume.items():
        cur_hex, issuer = key
        facts = decode_facts(cur_hex)
        facts.update(collision_facts(facts["decoded_name"], issuer, canonical))
        facts["trades_30d"] = int(counts.get("d30") or 0)
        facts["trades_90d"] = int(counts.get("d90") or 0)
        old = existing.get(key)
        if old is None:
            added.append((key, facts))
        elif any(old.get(f) != facts[f] for f in
                 ("decoded_name", "decode_kind", "non_standard_code",
                  "ticker_collision", "ticker_collision_of",
                  "trades_30d", "trades_90d")):
            changed.append((key, facts, old))

    for key, old in existing.items():
        if key in volume:
            continue
        # Fell out of the window. NOT "dead" -- see module docstring.
        if (old.get("trades_30d") or 0) or (old.get("trades_90d") or 0):
            facts = {"trades_30d": 0, "trades_90d": 0}
            no_recent.append((key, facts, old))

    return {"added": added, "changed": changed, "no_recent_trades": no_recent}


# ── database layer ──────────────────────────────────────────

FACT_COLS = ("decoded_name", "decode_kind", "non_standard_code",
             "ticker_collision", "ticker_collision_of",
             "trades_30d", "trades_90d")


def read_existing(cur) -> dict:
    cur.execute("""SELECT currency_hex, issuer, decoded_name, decode_kind,
                          non_standard_code, ticker_collision,
                          ticker_collision_of, trades_30d, trades_90d
                     FROM token_facts""")
    out = {}
    for r in cur.fetchall():
        out[(r[0], r[1])] = dict(zip(FACT_COLS, r[2:]))
    return out


def read_volume_rollups(cur, now_hour: int | None = None) -> tuple[dict, dict]:
    """(rollups, window_meta) from token_volume.

    window_meta records the window's ACTUAL start, because the table began
    2026-05-08 and a 90d window computed on a younger table would have been
    silently truncated. Reporting the real start beside the counts is the
    difference between a measurement and an implication.
    """
    now_hour = now_hour or _hour_now()
    h30, h90 = now_hour - WINDOW_30D_HOURS, now_hour - WINDOW_90D_HOURS
    cur.execute("SELECT min(hour_bucket), max(hour_bucket) FROM token_volume")
    tmin, tmax = cur.fetchone()
    cur.execute(
        """SELECT currency, issuer,
                  COALESCE(sum(trade_count) FILTER (WHERE hour_bucket > %s), 0),
                  COALESCE(sum(trade_count) FILTER (WHERE hour_bucket > %s), 0)
             FROM token_volume
            WHERE hour_bucket > %s
            GROUP BY 1, 2""", (h30, h90, h90))
    rollups = {(r[0], r[1]): {"d30": r[2], "d90": r[3]} for r in cur.fetchall()}
    meta = {
        "now_hour": now_hour,
        "window_30d_start": _iso(max(h30, tmin or h30)),
        "window_90d_start": _iso(max(h90, tmin or h90)),
        "window_90d_truncated": bool(tmin and tmin > h90),
        "table_first_hour": _iso(tmin) if tmin else None,
        "table_last_hour": _iso(tmax) if tmax else None,
    }
    return rollups, meta


def top20(cur) -> list:
    """The /tokens ranking slice that token_facts drives (ORDER BY
    trades_30d DESC), so the dry run shows exactly what a reader's order
    would become."""
    cur.execute("""SELECT currency_hex, issuer, decoded_name, trades_30d
                     FROM token_facts
                    ORDER BY trades_30d DESC NULLS LAST, currency_hex
                    LIMIT 20""")
    return cur.fetchall()


def projected_top20(existing: dict, plan: dict) -> list:
    """The post-run top 20, computed WITHOUT writing anything."""
    merged = {k: dict(v) for k, v in existing.items()}
    for key, facts in plan["added"]:
        merged[key] = dict(facts)
    for key, facts, _old in plan["changed"]:
        merged.setdefault(key, {}).update(facts)
    for key, facts, _old in plan["no_recent_trades"]:
        merged.setdefault(key, {}).update(facts)
    rows = [(k[0], k[1], v.get("decoded_name"), int(v.get("trades_30d") or 0))
            for k, v in merged.items()]
    rows.sort(key=lambda r: (-r[3], r[0]))
    return rows[:20]


def roll_backup(cur, table: str = "token_facts",
                backup: str | None = None) -> int:
    """Replace the rolling pre-write backup for `table`. Returns its row count.

    Parameterised 2026-11-29 so issuer_facts_writer can reuse it instead of
    copying it. `backup` defaults to "<table>_backup_prev", which is the only
    naming this project uses; passing it explicitly is for tests.

    The dated hand-taken snapshots (e.g. the Sep-7 token_facts one) are NOT
    reachable from here and must never be: they are the only record of the
    state before each table was first written, and this function's whole job
    is to overwrite its target.

    Idempotent across runs by design: DROP IF EXISTS then CREATE AS, so run
    N+1 succeeds exactly like run N. That is the whole point -- the previous
    refuse-to-clobber guard made the second run impossible.

    MUST be called inside the write transaction, before apply_plan. Both
    statements are DDL, which Postgres makes transactional, so a later
    failure rolls the swap back and the prior backup survives untouched.
    """
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", table or ""):
        raise ValueError(f"refusing unsafe table name: {table!r}")
    backup = backup or f"{table}_backup_prev"
    if not re.fullmatch(r"[a-z_][a-z0-9_]*_backup_prev", backup):
        raise ValueError(f"refusing unsafe backup name: {backup!r}")
    cur.execute(f"DROP TABLE IF EXISTS {backup}")
    cur.execute(
        f"CREATE TABLE {backup} AS SELECT * FROM {table}")
    cur.execute(f"SELECT count(*) FROM {backup}")
    return int(cur.fetchone()[0])


# Column order for the staging table and the upsert. One tuple shape for
# inserts AND updates, so both paths travel in the same batch.
_UPSERT_COLS = ("currency_hex", "issuer", "decoded_name", "decode_kind",
                "non_standard_code", "ticker_collision",
                "ticker_collision_of", "trades_30d", "trades_90d")


def plan_to_rows(plan: dict) -> list[tuple]:
    """Flatten a plan into upsert tuples. Pure, so a test can pin the shape.

    `no_recent_trades` carries only the two zeroed counts, so the other
    fields are read from its `old` row rather than invented -- zeroing a
    count must not silently blank a decoded_name.
    """
    rows = []
    for key, facts in plan["added"]:
        rows.append((key[0], key[1], facts["decoded_name"], facts["decode_kind"],
                     facts["non_standard_code"], facts["ticker_collision"],
                     facts["ticker_collision_of"], facts["trades_30d"],
                     facts["trades_90d"]))
    for key, facts, old in plan["changed"] + plan["no_recent_trades"]:
        merged = dict(old or {})
        merged.update(facts)
        rows.append((key[0], key[1], merged.get("decoded_name"),
                     merged.get("decode_kind"), bool(merged.get("non_standard_code")),
                     bool(merged.get("ticker_collision")),
                     merged.get("ticker_collision_of"),
                     int(merged.get("trades_30d") or 0),
                     int(merged.get("trades_90d") or 0)))
    return rows


def rowwise_writes(plan: dict) -> dict:
    """What the ORIGINAL row-by-row apply would have written, per key.

    Kept as a reference implementation so the equivalence test compares the
    batched upsert against the real previous behaviour rather than against a
    restatement of it. It mirrors the pre-2026-11-28 code exactly: inserts
    carry the full fact set, and `changed` / `no_recent_trades` issued a
    PARTIAL `UPDATE ... SET` touching only the keys present in `facts`.

    That partial-update detail is the whole reason the batched version needs
    an explicit merge: a uniform ON CONFLICT DO UPDATE writes every column,
    so without merging, the 4,838 no_recent_trades rows would have had
    decoded_name and ticker_collision overwritten with NULL/false.
    """
    out: dict = {}
    for key, facts in plan["added"]:
        out[key] = dict(facts)
    for key, facts, old in plan["changed"] + plan["no_recent_trades"]:
        merged = dict(old or {})
        merged.update(facts)          # partial UPDATE ... SET semantics
        out[key] = merged
    return out


def apply_plan(cur, plan: dict) -> int:
    """Apply the whole plan in ONE round trip per batch, not per row.

    Measured 2026-11-28 on the first production run: the previous row-by-row
    version issued 25,722 separate statements (11,293 INSERT + 14,429
    UPDATE) and took **16m 07s** against the Neon pooler -- 22:44:18 start,
    23:00:25 commit. Postgres sat in `idle in transaction / ClientRead` the
    whole time, i.e. the server was never the bottleneck; it was 25,722
    network round trips. The dry run had hidden this completely, because it
    plans and rolls back without executing the apply at all, so I had
    measured planning cost and assumed the write was comparable.

    A 16-minute write on a 6-hour cadence also means a transaction holding
    row locks for 4% of every cycle, and it is why the staleness canary saw
    the first run as `never_succeeded` mid-flight.

    Now: COPY the rows into a TEMP staging table, then a single
    INSERT ... SELECT ... ON CONFLICT DO UPDATE. Two statements total,
    regardless of row count. The temp table is ON COMMIT DROP so a
    rolled-back or committed transaction leaves nothing behind -- which is
    also what makes the timed dry-apply honest.
    """
    rows = plan_to_rows(plan)
    if not rows:
        return 0

    cur.execute(
        """CREATE TEMP TABLE _tf_stage (
               currency_hex TEXT, issuer TEXT, decoded_name TEXT,
               decode_kind TEXT, non_standard_code BOOLEAN,
               ticker_collision BOOLEAN, ticker_collision_of TEXT,
               trades_30d BIGINT, trades_90d BIGINT
           ) ON COMMIT DROP""")

    # psycopg3 COPY: one stream instead of N statements.
    with cur.copy(
        "COPY _tf_stage (" + ", ".join(_UPSERT_COLS) + ") FROM STDIN"
    ) as cp:
        for r in rows:
            cp.write_row(r)

    cur.execute(
        """INSERT INTO token_facts
             (currency_hex, issuer, decoded_name, decode_kind,
              non_standard_code, ticker_collision, ticker_collision_of,
              trades_30d, trades_90d, observed_at)
           SELECT currency_hex, issuer, decoded_name, decode_kind,
                  COALESCE(non_standard_code, FALSE),
                  COALESCE(ticker_collision, FALSE),
                  ticker_collision_of,
                  COALESCE(trades_30d, 0), COALESCE(trades_90d, 0), NOW()
             FROM _tf_stage
           ON CONFLICT (currency_hex, issuer) DO UPDATE SET
               decoded_name        = EXCLUDED.decoded_name,
               decode_kind         = EXCLUDED.decode_kind,
               non_standard_code   = EXCLUDED.non_standard_code,
               ticker_collision    = EXCLUDED.ticker_collision,
               ticker_collision_of = EXCLUDED.ticker_collision_of,
               trades_30d          = EXCLUDED.trades_30d,
               trades_90d          = EXCLUDED.trades_90d,
               observed_at         = NOW()""")
    return len(rows)


def run(dry_run: bool = True) -> dict:
    import db
    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            existing = read_existing(cur)
            rollups, meta = read_volume_rollups(cur)
            before = top20(cur)
            plan = plan_changes(existing, rollups, load_canonical())
            after = projected_top20(existing, plan)
            result = {
                "dry_run": dry_run,
                "existing_rows": len(existing),
                "volume_pairs": len(rollups),
                "rows_added": len(plan["added"]),
                "rows_changed": len(plan["changed"]),
                "rows_marked_no_recent_trades": len(plan["no_recent_trades"]),
                "window": meta,
                "top20_before": before,
                "top20_after": after,
            }
            if dry_run:
                conn.rollback()
                return result
            # Same transaction as the write: backup swap and apply commit
            # together or not at all.
            result["backup_rows"] = roll_backup(cur)
            result["rows_written"] = apply_plan(cur, plan)
            conn.commit()
            return result


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="write nothing; report the plan and the top-20 diff")
    args = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import db

    if not args.dry_run:
        db.write_walker_health_start(WALKER_NAME,
                                     cadence_seconds=WALKER_CADENCE_SECONDS)
    ok, msg = False, "init"
    try:
        res = run(dry_run=args.dry_run)
        ok = True
        msg = (f"{'DRY-RUN ' if args.dry_run else ''}"
               f"added={res['rows_added']} changed={res['rows_changed']} "
               f"no_recent={res['rows_marked_no_recent_trades']} "
               f"30d_from={res['window']['window_30d_start']} "
               f"90d_from={res['window']['window_90d_start']}"
               f"{' (90d TRUNCATED)' if res['window']['window_90d_truncated'] else ''}")
        print(json.dumps(res, indent=2, default=str))
        log.info(msg)
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        log.exception("token_facts_writer failed")
        raise
    finally:
        if not args.dry_run:
            db.write_walker_health_end(WALKER_NAME, ok=ok, message=msg[:400])
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
