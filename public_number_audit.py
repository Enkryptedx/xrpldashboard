"""The public-number auditor. REPORT ONLY.

Phase 1 scope (Charlie, 2027-01-02): homepage + the dollar figures, seeded
with all eight defects. Nightly full run plus light homepage checks.

WHAT THIS MAY DO: read, compute, compare, and write rows to `audit_findings`.
WHAT THIS MAY NEVER DO: change a page, change a walker, repair a number, or
apply a classification rule. A finding is a sentence, not an action.

-----------------------------------------------------------------------
THE ONE-LEDGER-MOMENT RULE, AND WHY THERE ARE FIVE VERDICTS
-----------------------------------------------------------------------
Figures come from files, Postgres and live RPC, each with its own clock. The
snapshot is therefore defined by a LEDGER INDEX, not a wall clock: we pin
L_audit from our own validated ledger, and every source must state the ledger
it was computed at.

Two numbers are NOT compared unless their declared ledgers sit inside that
pair's tolerance window. That is why PASS/FAIL is not enough:

  PASS          checked, agrees
  FAIL          checked, disagrees -> a finding
  UNCOMPARABLE  their declared ledgers are too far apart to compare. NOT a
                pass and NOT a finding. Without this verdict the auditor would
                have to either lie (compare across a boundary where one number
                moved) or go quiet.
  UNDECLARED    the source cannot state a ledger at all. This IS a finding,
                against the publisher, and it makes "every publisher declares
                its ledger" a gradual, checkable migration.
  EXPECTED      the jump is real and a calendar event explains it. The finding
                is RE-LABELLED with the event named -- never suppressed. A
                silently swallowed finding is how you miss a real one.

Charlie's additions, 2027-01-02:
  (4) every figure that can be recomputed from our OWN node is, independently
      of the pipeline that published it -- check_independent_node_recompute.
  (5) an external cross-check (DefiLlama TVL, XRPSCAN votes) runs as ADVISORY
      only: a third party disagreeing with us is a question, not a defect.
  (8) classifier-dependency is a first-class check.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Optional

import public_numbers as R
from public_numbers import PublicNumber, Unresolved, resolve

# ---------------------------------------------------------------- verdicts

PASS = "PASS"
FAIL = "FAIL"
UNCOMPARABLE = "UNCOMPARABLE"
UNDECLARED = "UNDECLARED"
EXPECTED = "EXPECTED"
ADVISORY = "ADVISORY"       # external cross-check only; never a defect

TERMINAL_FINDINGS = {FAIL, UNDECLARED}


@dataclass
class Finding:
    number_id: str
    check: str
    verdict: str
    expected: Optional[str] = None
    observed: Optional[str] = None
    detail: str = ""
    ledger_audit: Optional[int] = None
    ledger_source: Optional[int] = None

    def line(self) -> str:
        bits = [f"[{self.verdict}]", self.number_id, self.check]
        if self.expected is not None or self.observed is not None:
            bits.append(f"expected={self.expected} observed={self.observed}")
        if self.detail:
            bits.append("-- " + self.detail)
        return " ".join(str(b) for b in bits)


# ------------------------------------------------------------ own node RPC

# Own-node-first, same resolution order as signed_snapshot.py. An audit that
# silently read s1 would be checking Ripple's view of the ledger against our
# published numbers, which is a different question from the one asked.
# NO SILENT DEFAULT. The first cut fell back to "http://localhost:5005" and
# _is_own_node() cheerfully called that our own node, so an interactive run on
# the Mac reported `own_node=True` against a port where nothing listens and the
# finding read like the node was DOWN. It is not: the Mac reaches the node
# fine. Proven 2027-01-02 - amendment_majority_walker, cold_storage_walker,
# escrow_unlock_walker and wss_relay_canary all succeeded within minutes.
#
# The walkers get XRPL_LOCAL_NODE / XRPL_NODE from their launchd wrapper, which
# does `set -a; . ~/.config/xrpldashboard/env; set +a`. An interactive shell has
# none of those exported, so there is NO node configured at all - a different
# condition from "configured but unreachable", and the report must say which.
#
# This module never sources that env file (Tier 0 secrets rule): it reads the
# variable if the environment already carries it and otherwise reports
# NOT_CONFIGURED. Running unconfigured is the normal interactive case.
_OWN_NODE = os.environ.get("XRPL_LOCAL_NODE") or os.environ.get("XRPL_NODE") or ""

NOT_CONFIGURED = "(no XRPL_LOCAL_NODE/XRPL_NODE in this environment)"


def _is_own_node(url: str) -> bool:
    """LAN/loopback host = our own rippled. An EMPTY url is not our own node --
    it is no node, and must never be reported as own_node=True."""
    u = (url or "").strip().lower()
    if not u:
        return False
    host = u.split("://")[-1]
    return ("192.168." in u or host.startswith("10.") or "127." in u
            or "localhost" in u)


def rpc(method: str, params: dict, url: Optional[str] = None, timeout: int = 20):
    """One JSON-RPC call. curl, not urllib: this interpreter has no CA bundle
    (see issuer_facts_writer.rpc for the same reasoning)."""
    url = url or _OWN_NODE
    body = json.dumps({"method": method, "params": [params]})
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "-H",
             "Content-Type: application/json", "-d", body, url],
            capture_output=True, text=True, timeout=timeout + 10,
        )
    except Exception as e:
        raise RuntimeError(f"rpc transport: {e}") from e
    if out.returncode != 0:
        raise RuntimeError(f"rpc curl rc={out.returncode}: {out.stderr[:160]}")
    try:
        return json.loads(out.stdout).get("result") or {}
    except Exception as e:
        raise RuntimeError(f"rpc decode: {e}: {out.stdout[:160]}") from e


@dataclass
class Snapshot:
    """The one ledger moment. Opened once per run and pinned into every
    ledger-sourced read, so repeated calls cannot drift mid-audit."""
    ledger_index: Optional[int]
    node_url: str
    is_own_node: bool
    opened_at: float
    error: Optional[str] = None

    @property
    def usable(self) -> bool:
        return self.ledger_index is not None


def open_snapshot() -> Snapshot:
    now = time.time()
    if not _OWN_NODE:
        # Distinct from unreachable: nothing was configured to reach.
        return Snapshot(None, NOT_CONFIGURED, False, now,
                        "no node configured in this environment (walkers get it "
                        "from their launchd wrapper; this module will not source "
                        "the env file)")
    try:
        res = rpc("ledger", {"ledger_index": "validated"})
        li = res.get("ledger_index") or (res.get("ledger") or {}).get("ledger_index")
        li = int(li) if li is not None else None
        return Snapshot(li, _OWN_NODE, _is_own_node(_OWN_NODE), now,
                        None if li else "no ledger_index in response")
    except Exception as e:
        return Snapshot(None, _OWN_NODE, _is_own_node(_OWN_NODE), now, str(e))


# ------------------------------------------------------------------ checks
# Each check takes (number, snapshot, ctx) and returns a list[Finding].
# A check that cannot run returns UNDECLARED/UNCOMPARABLE -- never [].
# "Zero rows in the window" is never a pass; see the docstring rule above.


def check_gate_sized_against_completion_period(n: PublicNumber, snap, ctx):
    """Defect #5, generalised to the WHOLE GATE FAMILY.

    A staleness gate must be sized against the period at which the output
    ACTUALLY CHANGES (the completion period), never the interval at which its
    producer is merely invoked.

    THE HARD INVARIANT IS `max_age >= updates_every`, NOT `>= 2x`.

    The first cut of this check asserted 2x and it was WRONG -- caught by its
    own first run on 2027-01-02, which failed homepage.escrowed_xrp for having
    a 26h gate on a 24h census. That gate is correct and ships with a
    page+API+canary parity test. Demanding 2x there would have licensed 48h of
    staleness on a reliable daily job, i.e. the check would have argued for a
    WORSE gate.

    The real defect class is a gate sized BELOW the period at which the number
    changes: then the age structurally exceeds the gate between completions and
    the figure reads stale while being perfectly current. That is #5 (2h gate,
    2.75h pass) and the old 60-min escrow gate.

    So: below the completion period is a FAIL; above it but with a thin margin
    is ADVISORY (one slow run will trip it); comfortable margin is a PASS. 2x
    remains the suggested shape for a job that can OVERRUN its own cadence, and
    that is a recommendation in the detail text, never an assertion.
    """
    out = []
    try:
        max_age = n.resolved_max_age()
    except Unresolved as e:
        return [Finding(n.id, "gate_sized_against_completion_period", UNDECLARED,
                        detail=f"max_age unresolvable: {e}")]
    try:
        upd = n.resolved_updates_every()
    except Unresolved as e:
        return [Finding(n.id, "gate_sized_against_completion_period", UNDECLARED,
                        detail=f"updates_every unresolvable: {e}")]
    if max_age is None or upd is None:
        return [Finding(n.id, "gate_sized_against_completion_period", UNDECLARED,
                        detail="number declares no gate or no completion period")]
    if max_age < upd:
        out.append(Finding(
            n.id, "gate_sized_against_completion_period", FAIL,
            expected=f">= {upd:.0f}s (the completion period)",
            observed=f"{max_age:.0f}s",
            detail=("gate is sized BELOW its own completion period, so the age "
                    "structurally exceeds it between completions -- the figure "
                    "will read stale while being perfectly current. Suggested "
                    f"shape for a job that can overrun: {2.0 * upd:.0f}s"),
        ))
        return out
    margin = (max_age - upd) / upd
    if margin < 0.05:
        out.append(Finding(
            n.id, "gate_sized_against_completion_period", ADVISORY,
            expected=f">= {upd:.0f}s with margin", observed=f"{max_age:.0f}s",
            detail=(f"clears the invariant but margin is only {margin:.1%} -- "
                    "one slow run trips it"),
        ))
        return out
    out.append(Finding(
        n.id, "gate_sized_against_completion_period", PASS,
        expected=f">= {upd:.0f}s", observed=f"{max_age:.0f}s",
        detail=f"margin {margin:.1%} over the completion period"))
    return out


def check_claim_vs_data_agreement(n: PublicNumber, snap, ctx):
    """Defect #2. Any copy asserting a data property is checked against a
    count of rows having it. A claim of exactness with zero exact rows is a
    defect regardless of whether the arithmetic elsewhere is right."""
    q = ctx.get("query")
    if q is None:
        return [Finding(n.id, "claim_vs_data_agreement", UNDECLARED,
                        detail="no DB reader supplied to the run")]
    rows = q("SELECT count(*) FROM amm_ranked_pools WHERE tvl_status = 'exact'")
    if rows is None:
        return [Finding(n.id, "claim_vs_data_agreement", UNDECLARED,
                        detail="count query failed")]
    cnt = int(rows)
    claims = [l.text for l in n.labels]
    if cnt == 0 and claims:
        return [Finding(
            n.id, "claim_vs_data_agreement", FAIL,
            expected=">=1 row with tvl_status='exact'", observed="0",
            detail=("published copy asserts a property that NO row has: "
                    + "; ".join(claims)),
        )]
    return [Finding(n.id, "claim_vs_data_agreement", PASS,
                    expected=">=1", observed=str(cnt))]


def check_pegged_subset_of_allowlist(n: PublicNumber, snap, ctx):
    """Defect #3. The set receiving a USD peg must be a strict SUBSET of the
    allowlist. Checked as a set relation, not as a category test -- widening a
    category is exactly how the NRLUSD imitator would have been pegged."""
    try:
        allow = set(R.USD_PEG_ISSUERS.resolve())
    except Unresolved as e:
        return [Finding(n.id, "pegged_subset_of_allowlist", UNDECLARED,
                        detail=str(e))]
    q = ctx.get("query")
    if q is None:
        return [Finding(n.id, "pegged_subset_of_allowlist", UNDECLARED,
                        detail="no DB reader supplied to the run")]
    rows = ctx.get("query_rows", lambda s: None)(
        "SELECT DISTINCT issuer FROM amm_ranked_pools "
        "WHERE tvl_status = 'exact' AND issuer IS NOT NULL")
    if rows is None:
        return [Finding(n.id, "pegged_subset_of_allowlist", UNDECLARED,
                        detail="issuer query failed or column absent")]
    pegged = {r for r in rows if r}
    extra = pegged - allow
    if extra:
        return [Finding(
            n.id, "pegged_subset_of_allowlist", FAIL,
            expected=f"subset of {len(allow)} allowlisted issuers",
            observed=f"{len(extra)} outside the allowlist",
            detail="NOT on usd_pegs.USD_PEG_ISSUERS: " + ", ".join(sorted(extra)[:5]),
        )]
    return [Finding(n.id, "pegged_subset_of_allowlist", PASS,
                    expected=f"subset of {len(allow)}",
                    observed=f"{len(pegged)} pegged, all allowlisted")]


def check_implied_price_variance(n: PublicNumber, snap, ctx):
    """Defect #1, and the part that actually caught it.

    THE TELL WAS VARIANCE, NOT LEVEL. A hardcoded price yields an implied
    price identical to 4dp across every pool. So check the SPREAD: a
    near-zero variance across thousands of pools means one constant is being
    divided back out, whatever its level happens to be.
    """
    q = ctx.get("query")
    if q is None:
        return [Finding(n.id, "implied_price_variance", UNDECLARED,
                        detail="no DB reader supplied to the run")]
    row = q("SELECT round(stddev_pop(implied)::numeric, 8) FROM ("
            "  SELECT tvl_usd / NULLIF(2 * xrp_leg, 0) AS implied"
            "  FROM amm_ranked_pools"
            "  WHERE tvl_usd IS NOT NULL AND xrp_leg > 0) s")
    if row is None:
        return [Finding(n.id, "implied_price_variance", UNDECLARED,
                        detail="variance query failed (columns may differ)")]
    sd = float(row)
    if sd < 1e-6:
        return [Finding(
            n.id, "implied_price_variance", FAIL,
            expected="stddev > 1e-6 across pools", observed=f"{sd:.10f}",
            detail=("implied price is UNIFORM across pools -- a constant is "
                    "being divided back out. This is the $1.44 signature and "
                    "it is independent of the price level."),
        )]
    return [Finding(n.id, "implied_price_variance", PASS,
                    expected="> 1e-6", observed=f"{sd:.8f}")]


def check_cross_surface_agreement(n: PublicNumber, snap, ctx):
    """Defect #4. One figure rendered on more than one surface must agree in
    VALUE and in DESCRIPTION. Differing descriptions of the same number is a
    defect even when the number is right."""
    if len(n.labels) < 2:
        return [Finding(n.id, "cross_surface_agreement", PASS,
                        detail="single published surface")]
    texts = {l.text.strip().lower() for l in n.labels}
    if len(texts) > 1:
        return [Finding(
            n.id, "cross_surface_agreement", FAIL,
            expected="one description for one number",
            observed=f"{len(texts)} different descriptions",
            detail="; ".join(f"{l.surface}: {l.text!r}" for l in n.labels),
        )]
    return [Finding(n.id, "cross_surface_agreement", PASS,
                    observed=f"{len(n.labels)} surfaces agree")]


def check_independent_node_recompute(n: PublicNumber, snap, ctx):
    """Charlie's addition (4): recompute from OUR OWN NODE, independently of
    the pipeline that published the figure.

    For the burn number this is the whole point: the published value comes from
    xrp_supply_block, which is written by the same code path that could be
    wrong. Asking the ledger directly is the only check that does not share a
    failure mode with the thing being checked.
    """
    if not snap.usable:
        return [Finding(n.id, "independent_node_recompute", UNDECLARED,
                        detail=f"no ledger moment: {snap.error}")]
    if n.id != "homepage.burned_since_genesis_xrp":
        return [Finding(n.id, "independent_node_recompute", UNCOMPARABLE,
                        detail="no independent node formula registered yet")]
    try:
        res = rpc("ledger", {"ledger_index": snap.ledger_index})
        drops = ((res.get("ledger") or {}).get("total_coins")
                 or (res.get("ledger") or {}).get("totalCoins"))
        if drops is None:
            return [Finding(n.id, "independent_node_recompute", UNDECLARED,
                            ledger_audit=snap.ledger_index,
                            detail="ledger response carried no total_coins")]
        total_xrp = float(drops) / 1_000_000.0
        design = float(R.DESIGN_SUPPLY.resolve())
        burned = design - total_xrp
    except Exception as e:
        return [Finding(n.id, "independent_node_recompute", UNDECLARED,
                        detail=f"node recompute failed: {e}")]

    published = ctx.get("published", {}).get(n.id)
    if published is None:
        return [Finding(
            n.id, "independent_node_recompute", UNCOMPARABLE,
            observed=f"node says {burned:,.2f} XRP burned",
            ledger_audit=snap.ledger_index,
            detail="no published value supplied to compare against")]
    tol = n.tolerance.rel if (n.tolerance and n.tolerance.rel) else 0.001
    drift = abs(published - burned) / max(abs(burned), 1.0)
    verdict = PASS if drift <= tol else FAIL
    return [Finding(
        n.id, "independent_node_recompute", verdict,
        expected=f"{burned:,.2f} (own node, ledger {snap.ledger_index})",
        observed=f"{published:,.2f} (published)",
        ledger_audit=snap.ledger_index,
        detail=f"relative drift {drift:.2e} vs tolerance {tol:.2e}",
    )]


def check_external_crosscheck(n: PublicNumber, snap, ctx):
    """Charlie's addition (5): DefiLlama TVL / XRPSCAN votes.

    ADVISORY ONLY, deliberately. A third party measures different things with
    different definitions, so disagreement is a QUESTION, never a defect -- it
    must never be able to fail a build or page anyone. We log the gap and the
    definition mismatch and move on.
    """
    endpoints = {
        "pools.total_tvl_usd": ("DefiLlama", "https://api.llama.fi/tvl/xrpl"),
    }
    ep = endpoints.get(n.id)
    if not ep:
        return [Finding(n.id, "external_crosscheck", UNCOMPARABLE,
                        detail="no external reference registered for this number")]
    name, url = ep
    if not ctx.get("allow_network", False):
        return [Finding(n.id, "external_crosscheck", UNCOMPARABLE,
                        detail=f"{name} not queried (allow_network=False)")]
    try:
        out = subprocess.run(["curl", "-sS", "--max-time", "15", url],
                             capture_output=True, text=True, timeout=25)
        val = float(json.loads(out.stdout)) if out.stdout.strip() else None
    except Exception as e:
        return [Finding(n.id, "external_crosscheck", UNCOMPARABLE,
                        detail=f"{name} unreachable: {str(e)[:80]}")]
    pub = ctx.get("published", {}).get(n.id)
    return [Finding(
        n.id, "external_crosscheck", ADVISORY,
        expected=f"{name}: {val}", observed=f"ours: {pub}",
        detail=("definitions differ (DefiLlama counts chain-wide TVL; ours is "
                "XRP-paired AMM pools) -- a gap here is a question, not a defect"),
    )]


def check_classifier_dependency(n: PublicNumber, snap, ctx):
    """Charlie's #8, measured on 2027-01-02.

    A number whose value depends on classifier state must DECLARE that
    dependency. The proof this exists: one enumerator ran a steady ~970 pv/day
    while is_bot_writer's catch rate swung from 0% to 94%, moving the published
    human-pageview series by 635 pv on identical traffic.

    The check asserts the declaration is present. It does NOT try to "fix" the
    series: corrections are forward-only and an open tab is never a bot.
    """
    depends = {"is_bot", "is_poll"} & set(n.parts)
    if not depends:
        return [Finding(n.id, "classifier_dependency", PASS,
                        detail="number does not depend on classifier state")]
    if not (n.seeds_defect or n.notes):
        return [Finding(
            n.id, "classifier_dependency", FAIL,
            expected="an explicit declaration of classifier dependency",
            observed="none",
            detail=f"number reads {sorted(depends)} but declares no dependency")]
    return [Finding(
        n.id, "classifier_dependency", PASS,
        observed=f"declares dependency on {sorted(depends)}",
        detail=("catch-rate variance is the known mechanism; day-over-day "
                "deltas on this number are NOT readable as traffic"),
    )]


CHECKS = {
    "gate_sized_against_completion_period": check_gate_sized_against_completion_period,
    "claim_vs_data_agreement": check_claim_vs_data_agreement,
    "pegged_subset_of_allowlist": check_pegged_subset_of_allowlist,
    "implied_price_variance": check_implied_price_variance,
    "cross_surface_agreement": check_cross_surface_agreement,
    "independent_node_recompute": check_independent_node_recompute,
    "external_crosscheck": check_external_crosscheck,
    "classifier_dependency": check_classifier_dependency,
}

# Checks named in the register but not yet implemented. Listed EXPLICITLY so a
# missing check reports UNDECLARED instead of silently not running -- an
# unimplemented check must never read as a pass.
NOT_YET_IMPLEMENTED = {
    "recompute_implied_price", "freshness", "recompute_from_parts",
    "monotonic_nondecreasing", "suppression_rather_than_fallback",
}


def audit(numbers=None, ctx=None, snap=None) -> list[Finding]:
    numbers = numbers if numbers is not None else R.REGISTER
    ctx = ctx or {}
    snap = snap or open_snapshot()
    findings: list[Finding] = []
    if not snap.usable:
        kind = ("no node configured" if snap.node_url == NOT_CONFIGURED
                else "own node unreachable")
        findings.append(Finding(
            "_run", "open_snapshot", UNDECLARED,
            detail=f"{kind} ({snap.node_url}): {snap.error}; "
                   "every ledger-sourced check degrades to UNDECLARED"))
    elif not snap.is_own_node:
        findings.append(Finding(
            "_run", "open_snapshot", FAIL,
            expected="our own node", observed=snap.node_url,
            detail="audit read a PUBLIC node; that checks Ripple's view, not ours"))
    for n in numbers:
        for cname in n.checks:
            fn = CHECKS.get(cname)
            if fn is None:
                findings.append(Finding(
                    n.id, cname, UNDECLARED,
                    detail="check named in register but not implemented"
                    if cname in NOT_YET_IMPLEMENTED else "unknown check name"))
                continue
            try:
                findings.extend(fn(n, snap, ctx))
            except Exception as e:
                findings.append(Finding(n.id, cname, UNDECLARED,
                                        detail=f"check raised: {type(e).__name__}: {e}"))
    return findings


def summarise(findings) -> dict:
    out: dict = {}
    for f in findings:
        out[f.verdict] = out.get(f.verdict, 0) + 1
    return out


def main():
    import argparse
    p = argparse.ArgumentParser(description="Public-number auditor (report only)")
    p.add_argument("--allow-network", action="store_true",
                   help="permit the advisory external cross-check")
    p.add_argument("--only", help="audit a single number id")
    args = p.parse_args()

    nums = [R.by_id(args.only)] if args.only else R.REGISTER
    snap = open_snapshot()
    print(f"ledger moment: {snap.ledger_index} via {snap.node_url} "
          f"(own_node={snap.is_own_node}) err={snap.error}")
    fs = audit(nums, ctx={"allow_network": args.allow_network}, snap=snap)
    for f in fs:
        print(" ", f.line())
    s = summarise(fs)
    print("summary:", s)
    # Report only: a finding never changes an exit code into a deploy gate.
    print("findings:", sum(s.get(v, 0) for v in TERMINAL_FINDINGS))


if __name__ == "__main__":
    main()
