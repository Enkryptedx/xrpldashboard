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

# ── Pacing. This is not a nicety; the unpaced version took the node down ──
#
# 2026-11-29 07:07-07:18 ET: the first dry run issued ~2 RPC per issuer with
# NO sleep, sustaining 500 issuers / 27s = 18.5 issuers/s = ~37 RPC/s. At
# 7,500 of 14,368 our own rippled started answering
# HTTP 503 "Server is overloaded" and a second process could not reach it at
# all. The site stayed up (it serves from Postgres), no walker failed and
# nothing paged -- but the node that backs every sovereign data path was
# refusing requests, and the job would have done it again every morning.
#
# SLEEP_BETWEEN_ISSUERS is therefore a hard floor, not a tunable. 0.20s with
# 2 calls per issuer is ~10 RPC/s, a ~26x reduction, putting the full 14,368
# walk at roughly 48 minutes. Slower is the point.
SLEEP_BETWEEN_ISSUERS = 0.20

# Backoff on overload. The old code RETRIED STRAIGHT INTO the 503 three
# times per call, which is what turned a busy node into a refusing one --
# retrying into an overload is indistinguishable from attacking it.
OVERLOAD_BACKOFF_SECONDS = (5, 15, 45, 120)
OVERLOAD_MARKERS = ("server is overloaded", "overloaded", "slowDown", "tooBusy")

# Give up the whole run rather than keep pushing a node that is already
# struggling. A daily job has nothing to gain from finishing today.
MAX_OVERLOAD_EVENTS = 25

# Cursor file: a killed run resumes instead of restarting from issuer 0.
CURSOR_PATH = os.environ.get(
    "ISSUER_FACTS_CURSOR",
    "/Users/charliebruce/xrpl_test/launchd_state/issuer_facts_writer_cursor.json")

# AccountRoot flag bits (xrpl.org ledger-entry AccountRoot).
LSF_REQUIRE_AUTH = 0x00040000
LSF_DISABLE_MASTER = 0x00100000
LSF_DEFAULT_RIPPLE = 0x00800000

# Canonical black-hole destinations — EXACTLY these two (Charlie, 2026-11-29).
#
# Narrowed from a four-entry list I had guessed at. rrrrrrrrrrrrrrrrrNAMEtxvNvQ
# and rrrrrrrrrrrrrrrrrrrn5RM1rHd were removed: they are not canonical
# black-hole keys, and treating an unfamiliar regular key as a sink is how a
# controllable issuer gets published as unable to mint.
BLACKHOLE_KEYS = {
    "rrrrrrrrrrrrrrrrrrrrrhoLvTp",      # ACCOUNT_ZERO
    "rrrrrrrrrrrrrrrrrrrrBZbvji",       # ACCOUNT_ONE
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
    "issuer", "issuer_kind", "domain", "domain_two_way_proof",
    "account_flags", "blackholed", "default_ripple", "transfer_rate",
    "require_auth", "has_signer_list", "regular_key", "facts_completeness",
    "observed_ledger_idx",
)

# ── issuer_kind (Charlie, 2026-11-29) ───────────────────────────────
#
# AMM pools are PROTOCOL-CREATED pseudo-accounts: DisableMaster set, no
# RegularKey, no SignerList, by design. They carry an AMMID field and issue
# 03-prefixed LP tokens.
#
# They looked exactly like a maximally-blackholed account, and I argued they
# were. That was wrong: `blackholed` means "supply cannot change", and LP
# token supply changes on EVERY deposit and withdrawal. So neither true nor
# false is honest for a pool -- the property does not apply, which is what
# NULL is for.
#
# Evidence (2026-11-29): all 255 rows stored blackholed=TRUE in issuer_facts
# were AMM pools -- every single one, nothing else in the table. 548 LP
# issuers exist in token_facts, of which 278 have no issuer_facts row yet,
# so they arrive with the added rows and must be classified on first write.
# Delegated to issuer_kind (2026-11-29) so this writer and the public
# /wallet page cannot disagree about the same AccountRoot. The string values
# are unchanged ('account', 'amm_pool'), so no data migration is needed --
# VaultID now maps to 'vault' rather than 'other_protocol', and no vault rows
# exist in issuer_facts today.
import issuer_kind as _IK

KIND_ACCOUNT = _IK.KIND_ACCOUNT
KIND_AMM = _IK.KIND_AMM_POOL
KIND_VAULT = _IK.KIND_VAULT
KIND_OTHER = _IK.KIND_OTHER_PROTOCOL

# Pseudo-account markers other than AMMID. Any AccountRoot carrying one is
# protocol-controlled, so blackholed is not evaluated for it. Listed
# explicitly rather than inferred so a NEW marker fails loudly as `account`
# in a test rather than silently acquiring a blackholed verdict.
OTHER_PROTOCOL_MARKERS = ("VaultID",)


def classify_issuer(account_data: dict) -> str:
    """account | amm_pool | vault | other_protocol. Delegates to issuer_kind."""
    return _IK.classify(account_data)

log = logging.getLogger(WALKER_NAME)

RPC_CALLS = 0
OVERLOAD_EVENTS = 0
SLEEP_SECONDS = 0.0          # cumulative, so the dry run can report real pacing


class NodeOverloaded(RuntimeError):
    """Raised when the node has told us to stop more times than we accept."""


def _looks_overloaded(http_body: str) -> bool:
    low = (http_body or "").lower()
    return any(m.lower() in low for m in OVERLOAD_MARKERS)


def rpc(method: str, params: dict, tries: int = 3):
    """One JSON-RPC call against OUR node, via curl.

    curl rather than urllib: this interpreter has no CA bundle and urllib
    fails every HTTPS call with CERTIFICATE_VERIFY_FAILED. The local node is
    plain HTTP, but one transport means phase 2's Clio work needs no second.

    OVERLOAD HANDLING is the point of this function. The previous version
    retried a failed call three times with a 0.4s step, which on 2026-11-29
    meant it retried STRAIGHT INTO an HTTP 503 "Server is overloaded" --
    turning a busy node into a refusing one. Retrying into an overload is
    indistinguishable from attacking it.

    Now: a 503 or an overload marker is NOT a retryable error at the same
    rate. It waits OVERLOAD_BACKOFF_SECONDS (5s, 15s, 45s, 120s), counts the
    event, and after MAX_OVERLOAD_EVENTS gives up the entire run by raising
    NodeOverloaded. A daily job has nothing to gain from finishing today at
    the cost of the node every other reader depends on.
    """
    global RPC_CALLS, OVERLOAD_EVENTS, SLEEP_SECONDS
    body = json.dumps({"method": method, "params": [params]})
    for i in range(tries):
        RPC_CALLS += 1
        p = subprocess.run(
            ["curl", "-s", "-w", "\n%{http_code}", "--max-time", "30",
             "-X", "POST", NODE,
             "-H", "Content-Type: application/json", "-d", body],
            capture_output=True, text=True)
        out = p.stdout or ""
        code = out.rsplit("\n", 1)[-1].strip() if "\n" in out else ""
        payload = out.rsplit("\n", 1)[0] if "\n" in out else out

        if code == "503" or _looks_overloaded(payload):
            OVERLOAD_EVENTS += 1
            if OVERLOAD_EVENTS > MAX_OVERLOAD_EVENTS:
                raise NodeOverloaded(
                    f"node reported overload {OVERLOAD_EVENTS} times; "
                    f"stopping rather than pushing further")
            wait = OVERLOAD_BACKOFF_SECONDS[
                min(i, len(OVERLOAD_BACKOFF_SECONDS) - 1)]
            log.warning("node overloaded (event %d) - backing off %ss",
                        OVERLOAD_EVENTS, wait)
            time.sleep(wait)
            SLEEP_SECONDS += wait
            continue

        if p.returncode == 0 and payload.strip():
            try:
                return json.loads(payload).get("result", {})
            except Exception:
                pass
        time.sleep(0.4 * (i + 1))
        SLEEP_SECONDS += 0.4 * (i + 1)
    return {"_err": "rpc_failed"}


def assert_node_full() -> str:
    """Hard stop unless the node is `full`.

    A node that has dropped to `connected`, `syncing` or `tracking` is either
    catching up or struggling, and hammering it with 28,700 calls is the
    worst possible time to do so. Checked before the walk and again
    periodically during it.
    """
    si = rpc("server_info", {})
    state = ((si.get("info") or {}).get("server_state") or "unknown")
    if state != "full":
        raise NodeOverloaded(
            f"node server_state={state!r}, refusing to walk 14k issuers")
    return state


def hex_to_domain(h, issuer: str | None = None) -> str | None:
    """AccountRoot.Domain is hex-encoded ASCII. Absent means no domain set,
    which is a FACT about the issuer, not a missing observation.

    NUL BYTES ARE STRIPPED. Domain is issuer-controlled arbitrary bytes, and
    PostgreSQL text columns cannot hold 0x00 at all. The decode below cannot
    catch that on its own: errors="ignore" only drops INVALID UTF-8, and 0x00
    is perfectly valid UTF-8 (U+0000), while .strip() removes whitespace and
    NUL is not whitespace. So a NUL rode through into the COPY and psycopg
    raised DataError client-side while formatting the row -- taking down the
    whole batch, and with it the entire ~88 minute walk, on 2026-12-30.

    One bad issuer must not cost every other issuer its update, so the byte is
    removed rather than the row rejected. The strip is logged with the issuer
    and the field, because the value is issuer-controlled and a silent repair
    of someone else's data is not something to do quietly.
    """
    if not h:
        return None
    try:
        s = binascii.unhexlify(str(h)).decode("utf-8", "ignore")
        if "\x00" in s:
            log.warning(
                "sanitised NUL byte(s) in field=domain issuer=%s "
                "(removed %d of %d chars)",
                issuer or "unknown", s.count("\x00"), len(s))
            s = s.replace("\x00", "")
        s = s.strip()
        return s or None
    except Exception:
        return None


def derive_flags(flags: int, regular_key: str | None,
                 has_signer_list: bool = False,
                 issuer_kind: str = KIND_ACCOUNT) -> dict:
    """Decode AccountRoot flags, and decide `blackholed`.

    BLACKHOLED requires ALL THREE (Charlie, 2026-11-29):
      1. DisableMaster is set, AND
      2. RegularKey is ACCOUNT_ZERO or ACCOUNT_ONE, AND
      3. the account has NO SignerList.

    Any one of those missing means someone can still sign for the account,
    so it is NOT blackholed:
      * a disabled master with any OTHER regular key -> that key signs;
      * a disabled master with a sink key but a SignerList -> the signers
        sign. This third condition is the one I originally missed, and it is
        the dangerous omission: an account with a signer list is fully
        controllable, and publishing it as blackholed tells a reader it can
        never mint again.

    `blackholed` feeds curator evidence, so a false positive is worse than a
    NULL -- it asserts a safety property that does not hold.
    """
    flags = int(flags or 0)
    # The blackholed verdict itself is the shared function's, so this writer
    # and /wallet cannot drift. Only the flag decoding stays local.
    blackholed = _IK.blackholed_verdict(
        {"Flags": flags, "RegularKey": regular_key},
        bool(has_signer_list),
        issuer_kind)
    return {
        "account_flags": flags,
        "require_auth": bool(flags & LSF_REQUIRE_AUTH),
        "default_ripple": bool(flags & LSF_DEFAULT_RIPPLE),
        "blackholed": blackholed,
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
        "       first_ledger_seen, trustline_count, "
        "       COALESCE(issuer_kind, 'account') "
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
            "issuer_kind": r[13],
        }
    return out


def fetch_issuer(issuer: str, ledger_idx: int | None,
                 errors: dict | None = None) -> dict | None:
    """ONE account_info call with signer_lists=true. Returns None on failure.

    Was two calls: account_info, then account_objects with a type filter and
    NO pagination. Charlie flagged the pagination exposure; I verified three
    ways (signer_lists=true, type-filtered first page, and full marker-
    followed account_objects) that they agreed 10/10 on the sample, so the
    old lookup was not returning wrong answers -- but it was one unlucky
    account away from doing so, because a SignerList on a busy account can
    sit beyond the first page.

    signer_lists=true removes that exposure structurally AND halves the RPC
    count: 28,735 -> ~14,400 on a full walk, which takes the paced runtime
    from ~68 min to ~35.

    A failed lookup must never look like absent data, so this returns None
    and records WHY in `errors`. The first full dry run reported
    "unresolved: 60" with no identities and no reasons, which made the
    question "why did those fail" unanswerable after the fact.
    """
    info = rpc("account_info", {"account": issuer,
                                "ledger_index": "validated",
                                "signer_lists": True})
    if "_err" in info or info.get("error"):
        if errors is not None:
            errors[issuer] = str(
                info.get("error_message") or info.get("error")
                or info.get("_err") or "unknown")[:120]
        return None
    ad = info.get("account_data") or {}
    if not ad:
        if errors is not None:
            errors[issuer] = "empty_account_data"
        return None

    # signer_lists rides on account_data in API v2 and at the top level in
    # v1; read both so a server-version change cannot silently turn "has a
    # signer list" into "has none", which would flip blackholed to true.
    sl = ad.get("signer_lists") or info.get("signer_lists") or []
    has_signer_list = bool(sl)

    issuer_kind = classify_issuer(ad)
    regular_key = ad.get("RegularKey")
    row = {
        "issuer": issuer,
        "issuer_kind": issuer_kind,
        "domain": hex_to_domain(ad.get("Domain"), issuer),
        "transfer_rate": ad.get("TransferRate"),
        "regular_key": regular_key,
        "has_signer_list": has_signer_list,
        "observed_ledger_idx": ledger_idx,
    }
    row.update(derive_flags(ad.get("Flags"), regular_key,
                            has_signer_list, issuer_kind))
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
    plan = {"added": {}, "changed": {}, "unchanged": [], "unresolved": [],
            "blackholed_transitions": {}, "domain_changed": []}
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
            # Per-field drift direction. A bare "changed: 365" cannot answer
            # "what actually moved", and blackholed is trust-relevant enough
            # that its direction matters: false->true asserts an issuer can
            # never mint again, true->false retracts that.
            # Three states, not two. The previous version did
            #   ob, nb = bool(old.get(...)), bool(row.get(...))
            # and bool(None) is False, so every true->NULL transition was
            # filed as true->false. The 2026-11-29 dry run reported
            # "True->False 254" when all 254 were AMM pools going to NULL --
            # the behaviour was right and the label was wrong, which is the
            # worse failure of the two because it reads as correct.
            ob = _tri(old.get("blackholed"))
            nb = _tri(row.get("blackholed"))
            if ob != nb:
                plan["blackholed_transitions"].setdefault(
                    f"{ob}->{nb}", []).append(iss)
            if _norm(row.get("domain")) != _norm(old.get("domain")):
                plan["domain_changed"].append(iss)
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


# ── safety brake ─────────────────────────────────────────────────────
#
# WHY. On 2026-11-29 a blackholed-rule fix legitimately rewrote 8,322 of
# 10,663 rows in one night. That was intended -- but nothing in this writer
# could tell that run apart from a bug that flips every verdict, and the
# write is a single ON CONFLICT DO UPDATE across the whole table. A wrong
# rule, a bad ledger, or a half-empty fetch would overwrite 14k rows of
# curated facts with no way back except the dated backup.
#
# Thresholds checked against that real history (Charlie, 2026-12-01):
#   Nov-29 rebuild : 3,709 added / 8,322 changed / 0 removed -> TRIPS
#   normal nights  :    17 added /     3 changed             -> passes
#                        0 added /     0 changed             -> passes
# Two orders of magnitude of daylight between the two, which is what makes
# these numbers safe rather than arbitrary.
BRAKE_CHANGED_FLOOR = 50
BRAKE_CHANGED_PCT = 1
BRAKE_REMOVED_MAX = 50
# ADDED has its own limb because the Nov-29 shape (+3,709 / 0 removed) would
# otherwise sail through: a 35% row increase is exactly what a pagination
# bug or a wrong issuer query looks like.
BRAKE_ADDED_FLOOR = 500
BRAKE_ADDED_PCT = 5

OVERRIDE_ENV = "ISSUER_FACTS_ALLOW_LARGE_CHANGE"

# Fields whose churn is counted individually. A bare "changed=8322" does not
# say WHAT moved; "blackholed=8322, domain=11" names the rule that fired.
BRAKE_FIELDS = ("blackholed", "issuer_kind", "domain",
                "default_ripple", "trustline_count")


def field_change_counts(existing: dict, fetched: dict,
                        changed_issuers) -> dict:
    """Per-field change tally over the issuers the plan marked changed.

    Uses _norm on both sides so None/""/whitespace do not read as a change --
    the same normalisation plan_changes uses to decide "changed" at all.
    """
    out = {f: 0 for f in BRAKE_FIELDS}
    for iss in changed_issuers:
        old = existing.get(iss) or {}
        new = fetched.get(iss) or {}
        for f in BRAKE_FIELDS:
            if _norm(new.get(f)) != _norm(old.get(f)):
                out[f] += 1
    return out


def brake_check(added: int, changed: int, removed: int, existing_rows: int,
                today=None, override_value: str | None = None) -> dict:
    """Decide whether this run may write. PURE -- no DB, no env, no clock.

    today and override_value are injected rather than read here so the
    decision is testable without freezing time or mutating os.environ.

    The override is date-scoped on purpose: a bare on/off flag left set in
    an env file disables the brake forever, and nobody notices until the
    night it was needed. A date has to be re-typed to be reused.
    """
    changed_limit = max(BRAKE_CHANGED_FLOOR,
                        existing_rows * BRAKE_CHANGED_PCT // 100)
    added_limit = max(BRAKE_ADDED_FLOOR,
                      existing_rows * BRAKE_ADDED_PCT // 100)
    reasons = []
    if changed > changed_limit:
        reasons.append(f"changed={changed}>{changed_limit}")
    if removed > BRAKE_REMOVED_MAX:
        reasons.append(f"removed={removed}>{BRAKE_REMOVED_MAX}")
    if added > added_limit:
        reasons.append(f"added={added}>{added_limit}")

    tripped = bool(reasons)
    override_used = False
    if tripped and override_value and today is not None:
        if str(override_value).strip() == today.isoformat():
            override_used = True
            tripped = False
    return {
        "tripped": tripped,
        "reasons": reasons,
        "override_used": override_used,
        "limits": {"changed": changed_limit, "added": added_limit,
                   "removed": BRAKE_REMOVED_MAX},
    }


def should_apply(dry_run: bool, brake_tripped: bool) -> bool:
    """Single source of truth for "may this run write?".

    Extracted so "nothing is written whenever the brake trips" is a test
    rather than an eyeball over an if/elif pair sitting in front of a
    whole-table upsert.
    """
    return (not dry_run) and (not brake_tripped)


def _scrub_nuls(row: tuple) -> tuple:
    """Last-resort NUL strip at the COPY boundary.

    _domain_from_hex() already strips NULs on the FETCH path, and on
    2027-01-01 it did exactly that for rp2WpriCXbQ4M14AQpFtiuYUiLJFEcpzo3
    (15 of 20 chars). But CURSOR_PATH lets a killed run resume instead of
    restarting from issuer 0, and rows staged by a PRE-FIX run never pass
    through the fetch sanitiser at all. That is how the 2027-01-01T01:27:46Z
    run died one second in: it resumed, went straight to apply_plan, and
    handed psycopg a raw NUL -- `DataError: PostgreSQL text fields cannot
    contain NUL (0x00) bytes`. A full walk needs ~5,300s of RPC to reach
    apply_plan, so a one-second crash there can only be replayed rows.

    Sanitising here makes that unreachable regardless of row provenance.
    Logged at WARNING, never silent: a scrub at this boundary means the
    fetch-path guard was bypassed, which is itself worth seeing.

    The column pairing is only meaningful while plan_to_rows() emits values
    in _UPSERT_COLS order, so that is asserted rather than assumed -- a
    silent desync would mislabel which field carried the NUL.
    """
    if len(row) != len(_UPSERT_COLS):
        raise ValueError(
            f"row arity {len(row)} != _UPSERT_COLS arity {len(_UPSERT_COLS)}; "
            "plan_to_rows() and _UPSERT_COLS have desynced")
    out = []
    for col, v in zip(_UPSERT_COLS, row):
        if isinstance(v, str) and "\x00" in v:
            log.warning(
                "stripped NUL byte(s) at COPY boundary field=%s "
                "(removed %d of %d chars) -- row likely from a pre-fix cursor",
                col, v.count("\x00"), len(v))
            v = v.replace("\x00", "")
        out.append(v)
    return tuple(out)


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
               issuer TEXT, issuer_kind TEXT, domain TEXT,
               domain_two_way_proof TEXT,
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
            cp.write_row(_scrub_nuls(r))
    cur.execute(
        """INSERT INTO issuer_facts
             (issuer, issuer_kind, domain, domain_two_way_proof,
              account_flags,
              blackholed, default_ripple, transfer_rate, require_auth,
              has_signer_list, regular_key, facts_completeness,
              observed_ledger_idx, observed_at, first_seen_at)
           SELECT issuer, COALESCE(issuer_kind, 'account'), domain,
                  domain_two_way_proof,
                  COALESCE(account_flags, 0),
                  -- NOT COALESCE'd to FALSE: NULL is meaningful here, it is
                  -- how an amm_pool records "this property does not apply".
                  blackholed,
                  COALESCE(default_ripple, FALSE),
                  transfer_rate,
                  COALESCE(require_auth, FALSE),
                  COALESCE(has_signer_list, FALSE),
                  regular_key, COALESCE(facts_completeness, 0),
                  observed_ledger_idx, NOW(), NOW()
             FROM _if_stage
           ON CONFLICT (issuer) DO UPDATE SET
               issuer_kind          = EXCLUDED.issuer_kind,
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


def _tri(v) -> str:
    """true | false | null -- NULL is a distinct state, never falsy."""
    return "null" if v is None else ("true" if v else "false")


def _tally(values) -> dict:
    out: dict = {}
    for v in values:
        key = "null" if v is None else str(v)
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def load_cursor() -> dict:
    try:
        with open(CURSOR_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_cursor(last_issuer: str | None, done: int, total: int) -> None:
    """Persist progress so a killed run resumes instead of restarting.

    The 2026-11-29 run was SIGTERMed at 7,500 of 14,368 and all of that work
    was thrown away because nothing was written down. On a job that paces
    itself to ~48 minutes, restarting from zero is most of an hour of node
    load for no new information.
    """
    try:
        os.makedirs(os.path.dirname(CURSOR_PATH), exist_ok=True)
        with open(CURSOR_PATH, "w") as fh:
            json.dump({"last_issuer": last_issuer, "done": done,
                       "total": total,
                       "at": dt.datetime.now(dt.timezone.utc).isoformat()}, fh)
    except Exception as e:  # noqa: BLE001
        log.warning("cursor write failed: %s", type(e).__name__)


def run(dry_run: bool = True, limit: int | None = None,
        resume: bool = False) -> dict:
    import db
    import token_facts_writer as TFW
    t0 = time.perf_counter()
    global RPC_CALLS, OVERLOAD_EVENTS, SLEEP_SECONDS
    RPC_CALLS = 0
    OVERLOAD_EVENTS = 0
    SLEEP_SECONDS = 0.0

    # Refuse to start unless the node is healthy. Walking 14k issuers against
    # a syncing or struggling node is the worst possible time to do it.
    state_at_start = assert_node_full()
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

    total_in_set = len(issuers)
    # FULL issuer set, captured BEFORE the --resume/--limit slicing below.
    # The brake's removed limb compares existing rows against the whole
    # token_facts issuer set; computing it from the sliced list would read a
    # `--limit 500` trial as ~13,900 removals and trip the brake on every
    # bounded run.
    removed_issuers = [i for i in existing if i not in set(issuers)]
    skipped_resume = 0
    if resume:
        last = (load_cursor() or {}).get("last_issuer")
        if last and last in issuers:
            skipped_resume = issuers.index(last) + 1
            issuers = issuers[skipped_resume:]
            log.info("resuming after %s (%d already done)", last, skipped_resume)
    if limit:
        issuers = issuers[:limit]

    fetched = {}
    rpc_errors = 0
    err_strings: dict = {}
    states_seen = {state_at_start}
    for n, iss in enumerate(issuers, 1):
        r = fetch_issuer(iss, ledger_idx, err_strings)
        if r is not None:
            fetched[iss] = r
        else:
            rpc_errors += 1
        # PACING: the floor that keeps the node under ~10 RPC/s. Without it
        # this loop sustained ~37 RPC/s and drove our rippled to HTTP 503.
        time.sleep(SLEEP_BETWEEN_ISSUERS)
        SLEEP_SECONDS += SLEEP_BETWEEN_ISSUERS
        if n % 250 == 0:
            # Re-check health mid-walk, not just at the start: a node can
            # leave `full` because of something else entirely, and we should
            # stop adding to its load when it does.
            states_seen.add(assert_node_full())
        if n % 100 == 0:
            save_cursor(iss, skipped_resume + n, total_in_set)
            log.info("fetched %d/%d rpc=%d overload=%d err=%d",
                     n, len(issuers), RPC_CALLS, OVERLOAD_EVENTS, rpc_errors)

    plan = plan_changes(issuers, existing, fetched)

    # ── safety brake ─────────────────────────────────────────────────
    # Consulted BEFORE any write. existing_rows is the live row count, so the
    # percentage limbs scale with the table rather than a hardcoded guess.
    field_changes = field_change_counts(existing, fetched, plan["changed"])
    brake = brake_check(
        added=len(plan["added"]),
        changed=len(plan["changed"]),
        removed=len(removed_issuers),
        existing_rows=len(existing),
        today=dt.date.today(),
        override_value=os.environ.get(OVERRIDE_ENV),
    )
    if brake["override_used"]:
        log.warning(
            "BRAKE OVERRIDDEN via %s=%s — writing anyway: %s",
            OVERRIDE_ENV, dt.date.today().isoformat(),
            "; ".join(brake["reasons"]))
    elif brake["tripped"]:
        log.error("BRAKE TRIPPED — writing NOTHING: %s | per-field %s",
                  "; ".join(brake["reasons"]), field_changes)

    elapsed = time.perf_counter() - t0
    busy = max(elapsed - SLEEP_SECONDS, 0.001)
    result = {
        "issuers_in_set": total_in_set,
        "issuers_walked": len(issuers),
        "limit": limit,
        "resumed_after": skipped_resume or None,
        "existing_rows": len(existing),
        "added": len(plan["added"]),
        "changed": len(plan["changed"]),
        "unchanged": len(plan["unchanged"]),
        "unresolved": len(plan["unresolved"]),
        # Identities, not just a count. The --limit 500 trial reported
        # `unresolved: 2` and `rpc_errors: 2` and I could not say WHICH two or
        # why, because nothing recorded them -- a count alone is not
        # diagnosable. Capped so a bad run cannot dump 14k addresses.
        "unresolved_sample": plan["unresolved"][:20],
        # Reasons, not just identities. "unresolved: 60" with no error
        # strings made the question "why did those fail" unanswerable after
        # the first full dry run.
        "unresolved_reasons": dict(list(err_strings.items())[:20]),
        "unresolved_reason_counts": _tally(err_strings.values()),
        "kind_counts": _tally(
            r.get("issuer_kind") for r in fetched.values()),
        "blackholed_after": _tally(
            ("null" if r.get("blackholed") is None else str(r.get("blackholed")))
            for r in fetched.values()),
        "blackholed_before": _tally(
            ("null" if v.get("blackholed") is None else str(v.get("blackholed")))
            for k, v in existing.items() if k in fetched),
        # Every observed transition, keyed "from->to" over true/false/null.
        "blackholed_transitions": {k: len(v) for k, v in sorted(
            plan["blackholed_transitions"].items())},
        "blackholed_transition_samples": {k: v[:5] for k, v in sorted(
            plan["blackholed_transitions"].items())},
        "domain_changed": len(plan["domain_changed"]),
        "domain_changed_sample": plan["domain_changed"][:10],
        "rpc_calls": RPC_CALLS,
        "rpc_errors": rpc_errors,
        "overload_events": OVERLOAD_EVENTS,
        "rpc_per_sec_wall": round(RPC_CALLS / elapsed, 2),
        "rpc_per_sec_busy": round(RPC_CALLS / busy, 2),
        "sleep_seconds": round(SLEEP_SECONDS, 1),
        "node_states_seen": sorted(states_seen),
        "max_completeness": PHASE1_MAX_COMPLETENESS,
        "dry_run": dry_run,
        "removed": len(removed_issuers),
        "removed_sample": removed_issuers[:20],
        "field_changes": field_changes,
        "brake_tripped": brake["tripped"],
        "brake_reasons": brake["reasons"],
        "brake_limits": brake["limits"],
        "brake_override_used": brake["override_used"],
    }
    if should_apply(dry_run, brake["tripped"]):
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
    elif not dry_run:
        # BRAKE TRIPPED on a real apply run. KEEP THE EXISTING DATA.
        #
        # No apply_plan, and deliberately NO backup roll either: rolling it
        # here would overwrite the one good copy with the same good copy --
        # harmless in itself, but it burns the slot that would hold the
        # pre-incident state if a second bad run followed. Nothing is touched.
        #
        # The start stamp is still written so the row does not read as
        # "never ran", and main() turns this into an ok=False row carrying
        # findings_count > 0 -- which l1_pager escalates on the FIRST
        # occurrence, independently of the 3-consecutive-failure rule.
        db.write_walker_health_start(
            WALKER_NAME, cadence_seconds=WALKER_CADENCE_SECONDS)
        result["applied"] = 0
    result["runtime_s"] = round(time.perf_counter() - t0, 1)
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--apply", action="store_true", default=False)
    ap.add_argument("--limit", type=int, default=None,
                    help="walk only the first N issuers; prove the shape on a "
                         "bounded slice before touching all 14k")
    ap.add_argument("--resume", action="store_true", default=False,
                    help="continue after the cursor's last_issuer")
    a = ap.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
    if not a.apply:
        a.dry_run = True
    try:
        res = run(dry_run=a.dry_run, limit=a.limit, resume=a.resume)
    except NodeOverloaded as e:
        # Deliberately a non-zero exit WITHOUT a walker_health ok stamp: the
        # run did not complete, and pretending otherwise is how a job reports
        # green while doing nothing.
        log.error("ABORTED: %s", e)
        return 2
    log.info("%s %s", "DRY-RUN" if res["dry_run"] else "APPLIED",
             json.dumps(res, sort_keys=True))
    # The brake counts are in `res`, so a --dry-run prints them via the
    # json.dumps above AND this one-line summary -- the json is complete but
    # not readable at a glance in a launchd log.
    log.info("brake: tripped=%s override=%s added=%d changed=%d removed=%d "
             "limits=%s per-field=%s",
             res["brake_tripped"], res["brake_override_used"],
             res["added"], res["changed"], res["removed"],
             res["brake_limits"], res["field_changes"])

    if not res["dry_run"]:
        try:
            import db
            if res["brake_tripped"]:
                # findings_count > 0 is the FIRST-OCCURRENCE page path:
                # l1_pager escalates on findings independently of the
                # 3-consecutive-failure rule, so a single bad night is seen
                # the same night. No bypass was added to that rule.
                db.write_walker_health_end(
                    WALKER_NAME, ok=False,
                    findings_count=len(res["brake_reasons"]),
                    message=("BRAKE TRIPPED, nothing written: %s | "
                             "added=%d changed=%d removed=%d rows=%d "
                             "limits=%s per-field=%s" % (
                                 "; ".join(res["brake_reasons"]),
                                 res["added"], res["changed"], res["removed"],
                                 res["existing_rows"], res["brake_limits"],
                                 res["field_changes"])))
            else:
                # " OVERRIDE" in the message so a waved-through night is
                # visible in walker_health, not only in the log.
                db.write_walker_health_end(
                    WALKER_NAME, ok=True,
                    findings_count=0,
                    message=(
                        "ok%s added=%d changed=%d removed=%d unchanged=%d "
                        "unresolved=%d rpc=%d runtime_s=%s" % (
                            " OVERRIDE" if res["brake_override_used"] else "",
                            res["added"], res["changed"], res["removed"],
                            res["unchanged"], res["unresolved"],
                            res["rpc_calls"], res["runtime_s"])))
        except Exception as e:  # noqa: BLE001
            log.warning("walker_health write failed: %s", type(e).__name__)
    return 2 if res["brake_tripped"] and not res["dry_run"] else 0


if __name__ == "__main__":
    sys.exit(main())
