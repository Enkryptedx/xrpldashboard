#!/usr/bin/env python3
"""issuer_facts writer — PHASE 1 (node-sourced fields only).

WHY THIS EXISTS. issuer_facts held 10,663 rows written by a single
out-of-band load on 2026-09-06 23:42:53 UTC and never updated: max and min
observed_at were the same timestamp, 83 days old, and no module in the tree
wrote to it. Same shape as token_facts before token_facts_writer existed.

WHAT WAS ACTUALLY BROKEN was worse than the staleness. Across all 10,663
rows, `first_ledger_seen` and `trustline_count` were NULL on EVERY row --
and those are exactly the two columns its readers depend on:

  * /admin/token-review renders "issuer age" and "trustline count (holder
    proxy)" as a curator's evidence; both were blank for every card.
  * curator_review_queue's freshness_mult is
    `CASE WHEN first_ledger_seen > (SELECT MAX(first_ledger_seen) ...)`,
    and MAX of an all-NULL column is NULL, so the comparison was never
    true -- the new-issuer queue bonus has never fired for anyone.
  * facts_completeness averaged 92.56 while two of its inputs were
    entirely absent, i.e. the completeness score itself was lying.

PHASE 1 SCOPE (Charlie, 2026-11-29): refresh only what OUR OWN NODE can
answer in one account_info + one account_objects per issuer. It does NOT
populate first_ledger_seen (needs full history -> Clio, phase 2) or
trustline_count (needs paginated account_lines, phase 3), and it must never
blank them.

CADENCE. Daily, 86400s, own plist. NOT a 5-minute walker: the issuer set is
~10.7k accounts and the run is ~21.4k local RPC calls, which is a
tens-of-minutes job. Issuer facts are slow-moving (Domain and AccountRoot
flags change rarely), so daily is ample.

The issuer set is derived from token_facts, not from issuer_facts, so an
issuer that appears in a new token row gets a row here on the next run
instead of being invisible until someone notices.
"""
from __future__ import annotations

import argparse
import binascii
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, "/Users/charliebruce/xrpl_test")

WALKER_NAME = "issuer_facts_writer"
WALKER_CADENCE_SECONDS = 86400          # daily; matches the plist StartInterval
ROLLING_BACKUP_TABLE = "issuer_facts_backup_prev"
NODE = os.environ.get("XRPL_LOCAL_NODE", "http://localhost:5005")

# AccountRoot flag bits (xrpl.org ledger-entry AccountRoot).
LSF_REQUIRE_AUTH = 0x00040000
LSF_DISABLE_MASTER = 0x00100000
LSF_DEFAULT_RIPPLE = 0x00800000

# Canonical black-hole destinations. An account with the master key disabled
# AND its regular key set to one of these cannot be signed for by anyone.
BLACKHOLE_KEYS = {
    "rrrrrrrrrrrrrrrrrrrrrhoLvTp",      # ACCOUNT_ZERO
    "rrrrrrrrrrrrrrrrrrrrBZbvji",       # ACCOUNT_ONE
    "rrrrrrrrrrrrrrrrrNAMEtxvNvQ",      # NaN address
    "rrrrrrrrrrrrrrrrrrrn5RM1rHd",      # genesis-ish sink seen in the wild
}

# ── facts_completeness ──────────────────────────────────────────────
#
# SCORED_FIELDS is the full set a complete row would carry. The score is
# observed/total, and a field only counts as observed when this writer
# actually looked it up -- NOT merely when the column is non-NULL.
#
# That distinction is the fix. The old score averaged 92.56 while
# first_ledger_seen and trustline_count were NULL on 100% of rows, because
# nothing tied the score to whether those lookups had ever happened. Phase 1
# cannot observe either one, so it reports at most 9/11 = 82 and CANNOT reach
# 100 until phases 2 and 3 land. A completeness score that can read 100 while
# its inputs are missing is worse than no score.
SCORED_FIELDS = (
    "domain", "domain_two_way_proof", "account_flags", "blackholed",
    "default_ripple", "transfer_rate", "require_auth", "has_signer_list",
    "regular_key",                      # 9 phase-1 fields
    "first_ledger_seen",                # phase 2
    "trustline_count",                  # phase 3
)
PHASE1_FIELDS = SCORED_FIELDS[:9]
PHASE1_MAX_COMPLETENESS = round(100 * len(PHASE1_FIELDS) / len(SCORED_FIELDS))

# Columns the batched upsert writes. first_ledger_seen, trustline_count and
# first_seen_at are deliberately ABSENT -- see apply_plan.
_UPSERT_COLS = (
    "issuer", "domain", "domain_two_way_proof", "account_flags",
    "blackholed", "default_ripple", "transfer_rate", "require_auth",
    "has_signer_list", "regular_key", "facts_completeness",
    "observed_ledger_idx",
)

log = logging.getLogger(WALKER_NAME)

RPC_CALLS = 0


def rpc(method: str, params: dict, tries: int = 3):
    """One JSON-RPC call against OUR node, via curl.

    curl rather than urllib: this interpreter has no CA bundle and urllib
    fails every HTTPS call with CERTIFICATE_VERIFY_FAILED (cost a whole
    wasted run on 2026-11-28). The local node is plain HTTP, but keeping one
    transport means the phase-2 Clio work does not need a second one.
    """
    global RPC_CALLS
    body = json.dumps({"method": method, "params": [params]})
    for i in range(tries):
        RPC_CALLS += 1
        p = subprocess.run(
            ["curl", "-s", "--max-time", "30", "-X", "POST", NODE,
             "-H", "Content-Type: application/json", "-d", body],
            capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            try:
                return json.loads(p.stdout).get("result", {})
            except Exception:
                pass
        time.sleep(0.4 * (i + 1))
    return {"_err": "rpc_failed"}


def hex_to_domain(h) -> str | None:
    """AccountRoot.Domain is hex-encoded ASCII. Absent means no domain set,
    which is a FACT about the issuer, not a missing observation."""
    if not h:
        return None
    try:
        s = binascii.unhexlify(str(h)).decode("utf-8", "ignore").strip()
        return s or None
    except Exception:
        return None


def derive_flags(flags: int, regular_key: str | None) -> dict:
    flags = int(flags or 0)
    disable_master = bool(flags & LSF_DISABLE_MASTER)
    return {
        "account_flags": flags,
        "require_auth": bool(flags & LSF_REQUIRE_AUTH),
        "default_ripple": bool(flags & LSF_DEFAULT_RIPPLE),
        # Blackholed = master key disabled AND the regular key is a sink.
        # Master-disabled alone is NOT blackholed: a signer list or a live
        # regular key still controls the account.
        "blackholed": bool(disable_master and regular_key in BLACKHOLE_KEYS),
    }


def completeness(row: dict) -> int:
    """observed/total as an integer percent. Phase 1 caps at
    PHASE1_MAX_COMPLETENESS because it cannot observe the phase 2/3 fields.

    `domain` counts as observed even when None: we asked the node and it
    said there is no Domain. "Known absent" and "never looked" are different
    states and only the second should cost score.
    """
    observed = 0
    for f in PHASE1_FIELDS:
        if f in row:
            observed += 1
    for f in ("first_ledger_seen", "trustline_count"):
        if row.get(f) is not None:
            observed += 1
    return round(100 * observed / len(SCORED_FIELDS))


def read_issuer_set(cur) -> list[str]:
    """The issuer set comes from token_facts, so a newly-seen issuer is
    picked up here on the next run rather than waiting for someone to
    notice it is missing."""
    cur.execute("SELECT DISTINCT issuer FROM token_facts WHERE issuer IS NOT NULL")
    return sorted(r[0] for r in cur.fetchall())


def read_existing(cur) -> dict:
    cur.execute(
        "SELECT issuer, domain, domain_two_way_proof, account_flags, "
        "       blackholed, default_ripple, transfer_rate, require_auth, "
        "       has_signer_list, regular_key, facts_completeness, "
        "       first_ledger_seen, trustline_count "
        "FROM issuer_facts")
    out = {}
    for r in cur.fetchall():
        out[r[0]] = {
            "domain": r[1], "domain_two_way_proof": r[2],
            "account_flags": r[3], "blackholed": r[4],
            "default_ripple": r[5], "transfer_rate": r[6],
            "require_auth": r[7], "has_signer_list": r[8],
            "regular_key": r[9], "facts_completeness": r[10],
            "first_ledger_seen": r[11], "trustline_count": r[12],
        }
    return out


def fetch_issuer(issuer: str, ledger_idx: int | None) -> dict | None:
    """One account_info + one account_objects. Returns None on RPC failure
    so the caller can leave the existing row ALONE rather than overwrite it
    with blanks -- a failed lookup must never look like 'no domain'."""
    info = rpc("account_info", {"account": issuer, "ledger_index": "validated"})
    if "_err" in info or info.get("error"):
        return None
    ad = info.get("account_data") or {}
    if not ad:
        return None
    regular_key = ad.get("RegularKey")
    row = {
        "issuer": issuer,
        "domain": hex_to_domain(ad.get("Domain")),
        "transfer_rate": ad.get("TransferRate"),
        "regular_key": regular_key,
        "observed_ledger_idx": ledger_idx,
    }
    row.update(derive_flags(ad.get("Flags"), regular_key))
    sl = rpc("account_objects",
             {"account": issuer, "type": "signer_list",
              "ledger_index": "validated"})
    if "_err" in sl or sl.get("error"):
        return None
    row["has_signer_list"] = bool(sl.get("account_objects") or [])
    return row


def plan_changes(issuers: list[str], existing: dict,
                 fetched: dict) -> dict:
    """Classify every issuer into added / changed / unchanged / unresolved.

    domain_two_way_proof is CARRIED FORWARD from the existing row. Phase 1
    is node-only and a two-way proof needs the domain's xrp-ledger.toml, so
    this writer cannot re-verify it; carrying it forward is honest, and
    overwriting it with 'unchecked' would destroy 10,663 existing
    verifications. New issuers get 'unchecked', which is true.
    """
    plan = {"added": {}, "changed": {}, "unchanged": [], "unresolved": []}
    for iss in issuers:
        new = fetched.get(iss)
        if new is None:
            plan["unresolved"].append(iss)
            continue
        old = existing.get(iss)
        row = dict(new)
        if old:
            row["domain_two_way_proof"] = old.get("domain_two_way_proof")
            row["first_ledger_seen"] = old.get("first_ledger_seen")
            row["trustline_count"] = old.get("trustline_count")
        else:
            row["domain_two_way_proof"] = "unchecked"
        row["facts_completeness"] = completeness(row)
        if old is None:
            plan["added"][iss] = row
            continue
        drift = [f for f in PHASE1_FIELDS
                 if f != "domain_two_way_proof"
                 and _norm(row.get(f)) != _norm(old.get(f))]
        if drift or row["facts_completeness"] != old.get("facts_completeness"):
            row["_drift"] = drift
            plan["changed"][iss] = row
        else:
            plan["unchanged"].append(iss)
    return plan


def _norm(v):
    """Compare ints and bools without 1 != True noise."""
    if isinstance(v, bool):
        return bool(v)
    if v is None:
        return None
    if isinstance(v, int):
        return int(v)
    return v


def plan_to_rows(plan: dict) -> list[tuple]:
    rows = []
    for src in (plan["added"], plan["changed"]):
        for iss, r in src.items():
            rows.append(tuple(
                r.get(c) if c != "issuer" else iss for c in _UPSERT_COLS))
    return rows


def apply_plan(cur, plan: dict) -> int:
    """COPY into a temp table, then ONE INSERT ... ON CONFLICT DO UPDATE.

    Same shape as token_facts_writer.apply_plan, for the same reason: the
    row-by-row version there issued 25,722 statements and took 16m07s while
    Postgres sat idle in ClientRead. Batched, the identical plan applied in
    0.89s.

    The DO UPDATE list deliberately OMITS first_ledger_seen,
    trustline_count and first_seen_at:
      * first_ledger_seen / trustline_count -- phase 1 never observes them,
        so touching them would blank 10,663 rows' worth of future phase-2/3
        work on every daily run.
      * first_seen_at -- insert-only by contract. It records when we FIRST
        saw the issuer, so an update must never move it.
    """
    rows = plan_to_rows(plan)
    if not rows:
        return 0
    cur.execute(
        """CREATE TEMP TABLE _if_stage (
               issuer TEXT, domain TEXT, domain_two_way_proof TEXT,
               account_flags BIGINT, blackholed BOOLEAN,
               default_ripple BOOLEAN, transfer_rate BIGINT,
               require_auth BOOLEAN, has_signer_list BOOLEAN,
               regular_key TEXT, facts_completeness INTEGER,
               observed_ledger_idx BIGINT
           ) ON COMMIT DROP""")
    with cur.copy(
        "COPY _if_stage (" + ", ".join(_UPSERT_COLS) + ") FROM STDIN"
    ) as cp:
        for r in rows:
            cp.write_row(r)
    cur.execute(
        """INSERT INTO issuer_facts
             (issuer, domain, domain_two_way_proof, account_flags,
              blackholed, default_ripple, transfer_rate, require_auth,
              has_signer_list, regular_key, facts_completeness,
              observed_ledger_idx, observed_at, first_seen_at)
           SELECT issuer, domain, domain_two_way_proof,
                  COALESCE(account_flags, 0),
                  COALESCE(blackholed, FALSE),
                  COALESCE(default_ripple, FALSE),
                  transfer_rate,
                  COALESCE(require_auth, FALSE),
                  COALESCE(has_signer_list, FALSE),
                  regular_key, COALESCE(facts_completeness, 0),
                  observed_ledger_idx, NOW(), NOW()
             FROM _if_stage
           ON CONFLICT (issuer) DO UPDATE SET
               domain               = EXCLUDED.domain,
               domain_two_way_proof = EXCLUDED.domain_two_way_proof,
               account_flags        = EXCLUDED.account_flags,
               blackholed           = EXCLUDED.blackholed,
               default_ripple       = EXCLUDED.default_ripple,
               transfer_rate        = EXCLUDED.transfer_rate,
               require_auth         = EXCLUDED.require_auth,
               has_signer_list      = EXCLUDED.has_signer_list,
               regular_key          = EXCLUDED.regular_key,
               facts_completeness   = EXCLUDED.facts_completeness,
               observed_ledger_idx  = EXCLUDED.observed_ledger_idx,
               observed_at          = NOW()""")
    return len(rows)


def run(dry_run: bool = True) -> dict:
    import db
    import token_facts_writer as TFW
    t0 = time.perf_counter()
    global RPC_CALLS
    RPC_CALLS = 0
    si = rpc("server_info", {})
    ledger_idx = None
    try:
        ledger_idx = int(si["info"]["validated_ledger"]["seq"])
    except Exception:
        pass

    with db.pg_connect() as conn:
        with conn.cursor() as cur:
            issuers = read_issuer_set(cur)
            existing = read_existing(cur)
    fetched = {}
    for n, iss in enumerate(issuers, 1):
        r = fetch_issuer(iss, ledger_idx)
        if r is not None:
            fetched[iss] = r
        if n % 500 == 0:
            log.info("fetched %d/%d rpc=%d", n, len(issuers), RPC_CALLS)

    plan = plan_changes(issuers, existing, fetched)
    result = {
        "issuers_in_set": len(issuers),
        "existing_rows": len(existing),
        "added": len(plan["added"]),
        "changed": len(plan["changed"]),
        "unchanged": len(plan["unchanged"]),
        "unresolved": len(plan["unresolved"]),
        "rpc_calls": RPC_CALLS,
        "max_completeness": PHASE1_MAX_COMPLETENESS,
        "dry_run": dry_run,
    }
    if not dry_run:
        # start/end pair, not a single write: the start stamp is what lets a
        # reader tell "crashed silently" from "still running" on a job whose
        # run takes tens of minutes. token_facts_writer's first production
        # run looked like never_succeeded for 16 minutes for want of this.
        db.write_walker_health_start(
            WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)
        with db.pg_connect() as conn:
            with conn.cursor() as cur:
                result["backup_rows"] = TFW.roll_backup(cur, "issuer_facts")
                result["applied"] = apply_plan(cur, plan)
            conn.commit()
    result["runtime_s"] = round(time.perf_counter() - t0, 1)
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--apply", action="store_true", default=False)
    a = ap.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
    if not a.apply:
        a.dry_run = True
    res = run(dry_run=a.dry_run)
    log.info("%s %s", "DRY-RUN" if res["dry_run"] else "APPLIED",
             json.dumps(res, sort_keys=True))
    if not res["dry_run"]:
        try:
            import db
            db.write_walker_health_end(
                WALKER_NAME, ok=True,
                message=("ok added=%(added)d changed=%(changed)d "
                         "unchanged=%(unchanged)d unresolved=%(unresolved)d "
                         "rpc=%(rpc_calls)d runtime_s=%(runtime_s)s" % res))
        except Exception as e:  # noqa: BLE001
            log.warning("walker_health write failed: %s", type(e).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
