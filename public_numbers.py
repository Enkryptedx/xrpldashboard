"""The register of public numbers.

WHY THIS FILE EXISTS (Charlie, 2027-01-01, after the $1.44 TVL day)
-------------------------------------------------------------------
Every number we publish carries a meaning, a source, a formula, an expected
update rate, a max age and a tolerance. Before this file those six facts lived
in whoever last read the code. That is how a hardcoded $1.44 XRP price survived
240 days, and how JJ twice diagnosed a staleness gate from a remembered value
that had been wrong for weeks.

The register is the fix: every number's current value, source and formula
resolvable in ONE read, so nothing is ever reasoned from memory again.

DESIGN RULES (approved 2027-01-02) -- do not quietly break these:

1. THE REGISTER LIVES IN CODE, NOT IN NEON. A number's formula changing IS a
   code change and must show up in a reviewable diff. A config table drifts
   from the code silently, which is the exact failure this file prevents.
   Neon gets ONE table, `audit_findings`, and it is report-only.

2. REFERENCE CONSTANTS, NEVER RESTATE THEM. `max_age=ref_ast("app.py",
   "_XRP_AMM_STALE_AFTER")` -- never `max_age=7200`. A restated literal is a
   second source of truth and will rot. This is the mechanism that answers
   JJ's own two errors (#6, #7 below).

3. THE LABEL IS PART OF THE NUMBER. A figure published under two different
   descriptions is a defect even when the arithmetic is right (#4), and copy
   asserting a data property is checked against a count of rows having it
   (#2). So every entry carries its label text on every surface.

Why ref_ast and not a plain import for app.py: importing app.py constructs a
Flask app and pulls in the whole request stack, which an audit job must not do.
ref_ast reads the literal out of the SOURCE, so the value still comes from the
file rather than from anyone's memory -- rule 2 is satisfied without executing
the module. Modules that are safe and cheap to import (usd_pegs, supply_block,
total_supply) are imported for real.
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------
# Reference devices: resolve a live value from the code, never a restated one
# --------------------------------------------------------------------------

class Unresolved(Exception):
    """A reference could not be resolved. NEVER swallowed into a default --
    an unresolvable reference is reported as UNDECLARED, because a register
    entry that silently falls back to a literal is the rot this file exists
    to prevent."""


@dataclass(frozen=True)
class Ref:
    """A named pointer into the codebase. `describe()` is what a human reads
    when they ask 'what is this set to', so it always names the origin."""
    kind: str            # "ast" | "import"
    target: str          # "app.py" | "usd_pegs"
    name: str

    def resolve(self) -> Any:
        if self.kind == "ast":
            return _ast_literal(self.target, self.name)
        if self.kind == "import":
            import importlib
            try:
                mod = importlib.import_module(self.target)
            except Exception as e:                       # pragma: no cover
                raise Unresolved(f"import {self.target}: {e}") from e
            if not hasattr(mod, self.name):
                raise Unresolved(f"{self.target} has no {self.name}")
            return getattr(mod, self.name)
        raise Unresolved(f"unknown ref kind {self.kind!r}")

    def describe(self) -> str:
        return f"{self.target}:{self.name} (via {self.kind})"


def ref_ast(path: str, name: str) -> Ref:
    return Ref("ast", path, name)


def ref_import(module: str, name: str) -> Ref:
    return Ref("import", module, name)


def _ast_literal(rel_path: str, name: str) -> Any:
    """Read a module-level literal assignment out of source without importing.

    Only literal assignments resolve. A constant defined by a call or an
    expression (e.g. ESCROW_CENSUS_STALE_AFTER_SECONDS = int(os.environ...))
    raises Unresolved rather than guessing -- the auditor then reports
    UNDECLARED against that number, which is a finding about the publisher,
    not a silent pass.
    """
    full = os.path.join(REPO_ROOT, rel_path)
    try:
        with open(full, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=full)
    except Exception as e:
        raise Unresolved(f"parse {rel_path}: {e}") from e
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    try:
                        return ast.literal_eval(node.value)
                    except Exception as e:
                        raise Unresolved(
                            f"{rel_path}:{name} is not a literal "
                            f"({type(node.value).__name__}): {e}"
                        ) from e
    raise Unresolved(f"{rel_path} has no module-level {name}")


def resolve(v: Any) -> Any:
    """Resolve a value that may be a Ref. Used everywhere a tolerance or a
    max_age is read, so callers never care which it was."""
    return v.resolve() if isinstance(v, Ref) else v


# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------

class SourceKind:
    FILE = "file"     # pre-rendered artifact (+ its _meta.json twin)
    DB = "db"         # Postgres
    RPC = "rpc"       # live ledger read, pinned to L_audit
    CACHE = "cache"   # pre-rendered page cache actually served to readers
    DERIVED = "derived"


@dataclass(frozen=True)
class Source:
    kind: str
    locator: str
    # How this source STATES the ledger it was computed at. None means the
    # source cannot declare one -> UNDECLARED, a finding against the publisher.
    ledger_decl: Optional[str] = None
    meta: Optional[str] = None


@dataclass(frozen=True)
class Tolerance:
    rel: Optional[float] = None      # fractional, e.g. 0.02 == 2%
    abs_: Optional[float] = None
    note: str = ""


@dataclass(frozen=True)
class Label:
    """A number's published description on one surface. Part of the number."""
    surface: str
    text: str


@dataclass(frozen=True)
class PublicNumber:
    id: str
    meaning: str
    source: Source
    formula: str
    parts: Sequence[str] = ()
    labels: Sequence[Label] = ()
    # The period at which the OUTPUT ACTUALLY CHANGES -- never the trigger
    # interval. This distinction is defect #5 and the whole gate family.
    updates_every: Optional[Any] = None
    max_age: Optional[Any] = None
    tolerance: Optional[Tolerance] = None
    checks: Sequence[str] = ()
    seeds_defect: Optional[str] = None
    notes: str = ""

    def resolved_max_age(self) -> Optional[float]:
        v = resolve(self.max_age)
        return None if v is None else float(v)

    def resolved_updates_every(self) -> Optional[float]:
        v = resolve(self.updates_every)
        return None if v is None else float(v)


# --------------------------------------------------------------------------
# Known-good references used by more than one entry
# --------------------------------------------------------------------------

AMM_STALE_AFTER = ref_ast("app.py", "_XRP_AMM_STALE_AFTER")
# NOTE: ESCROW_CENSUS_STALE_AFTER_SECONDS is int(os.environ...) -- NOT a
# literal -- so ref_ast deliberately cannot resolve it and the freshness check
# reports UNDECLARED for that gate until it is read at runtime via ref_import
# against supply_block. That is the designed behaviour, not a gap.
ESCROW_STALE_AFTER = ref_import("supply_block", "ESCROW_CENSUS_STALE_AFTER_SECONDS")
DESIGN_SUPPLY = ref_ast("total_supply.py", "XRP_DESIGN_SUPPLY_FALLBACK")
USD_PEG_ISSUERS = ref_import("usd_pegs", "USD_PEG_ISSUERS")

# A full rank_amms pass over ~31.5k pools at ~3.3 pools/s. The AMM figure only
# advances when a pass COMPLETES, so this -- not the 1h plist StartInterval --
# is the period the gate must be sized against.
RANK_AMMS_PASS_SECONDS = 2.75 * 3600


# --------------------------------------------------------------------------
# PHASE 1 REGISTER: homepage + the dollar figures, seeded with all 8 defects
# --------------------------------------------------------------------------

REGISTER: list[PublicNumber] = [

    # ---- #1: the $1.44 hardcoded price -----------------------------------
    PublicNumber(
        id="pools.total_tvl_usd",
        meaning="Total USD value locked in XRP-paired AMM pools",
        source=Source(
            SourceKind.FILE,
            "amm_ranked_finished.json",
            ledger_decl="amm_ranked_finished_meta.json:ledger_index",
            meta="amm_ranked_finished_meta.json",
        ),
        formula="sum(tvl_usd) over ranked pools",
        parts=["xrp_leg", "other_leg", "xrp_price_usd"],
        labels=[
            Label("pools.html", "total TVL (XRP-paired)"),
            Label("index.html", "Total TVL across both sides"),
        ],
        updates_every=RANK_AMMS_PASS_SECONDS,
        max_age=AMM_STALE_AFTER,
        tolerance=Tolerance(rel=0.02),
        checks=["recompute_implied_price", "implied_price_variance",
                "cross_surface_agreement", "freshness", "external_crosscheck"],
        seeds_defect=(
            "#1 $1.44 hardcoded XRP price in rank_amms.py, 2026-05-06 -> "
            "2027-01-01 (240 days). /pools published $36,835,032.61 vs a real "
            "$18,876,567.77, 1.9214x. THE TELL WAS VARIANCE, NOT LEVEL: the "
            "implied price was identical to 4dp across all 22,297 pools. A "
            "uniform implied price is itself the signal."
        ),
        notes=(
            "#4 lives here too: index.html and pools.html describe this SAME "
            "figure differently. Both labels are registered so the agreement "
            "check compares description as well as value."
        ),
    ),

    # ---- #2: 'exact' claimed with zero exact rows -------------------------
    PublicNumber(
        id="pools.tvl_status_exact_count",
        meaning="Count of pools whose TVL is priced exactly (USD-pegged pair)",
        source=Source(
            SourceKind.DB, "amm_ranked_pools.tvl_status",
            ledger_decl="amm_ranked_pools.ledger_index",
        ),
        formula="count(*) WHERE tvl_status = 'exact'",
        labels=[Label(
            "pools.html",
            "copy asserting USD-pegged pairs are priced exactly",
        )],
        tolerance=Tolerance(abs_=0, note="a claim of exactness requires >=1 exact row"),
        checks=["claim_vs_data_agreement"],
        seeds_defect=(
            "#2 /pools told readers USD-pegged pairs were priced exactly while "
            "tvl_status='exact' had NEVER once been populated. Any copy "
            "asserting a data property must be checked against a count of rows "
            "having it."
        ),
    ),

    # ---- #3: NRLUSD impersonation near-miss -------------------------------
    PublicNumber(
        id="pools.usd_pegged_issuer_set",
        meaning="The set of issuers permitted to receive a $1.00 USD peg",
        source=Source(
            SourceKind.DERIVED, "usd_pegs.USD_PEG_ISSUERS",
            ledger_decl=None,  # a code allowlist has no ledger; see notes
        ),
        formula="pegged_issuers MUST BE A SUBSET OF usd_pegs.USD_PEG_ISSUERS",
        parts=["USD_PEG_ISSUERS", "USD_PEGGED_CATEGORIES"],
        labels=[Label("pools.html", "issuer attested")],
        tolerance=Tolerance(abs_=0, note="subset violation is never tolerable"),
        checks=["pegged_subset_of_allowlist"],
        seeds_defect=(
            "#3 The obvious one-line fix (widen USD_PEGGED_CATEGORIES) would "
            "have pegged a SUPPRESSED RLUSD imitator (NRLUSD) at $1.00 and "
            "inflated its pool into the rankings. Nothing may receive a USD peg "
            "except an issuer on the allowlist."
        ),
        notes=(
            "ledger_decl is deliberately None: this is a code allowlist, not a "
            "ledger reading, so it is exempt from the one-ledger-moment rule "
            "rather than UNDECLARED. The EXEMPTION IS EXPLICIT so that a real "
            "undeclared ledger is never hidden behind a None."
        ),
    ),

    # ---- #5: the staleness-gate family ------------------------------------
    PublicNumber(
        id="homepage.wallets_xrp",
        meaning="XRP held by wallets (total supply minus escrow minus AMM)",
        source=Source(
            SourceKind.DERIVED, "app.py:wallets_xrp",
            ledger_decl="xrp_supply_block.total_ledger_index",
        ),
        formula="max(0, total_xrp - (escrowed_xrp + amm_xrp))",
        parts=["total_xrp", "escrowed_xrp", "amm_xrp"],
        labels=[Label("index.html", "Held by wallets")],
        updates_every=RANK_AMMS_PASS_SECONDS,
        max_age=AMM_STALE_AFTER,
        tolerance=Tolerance(rel=0.01),
        checks=["freshness", "gate_sized_against_completion_period",
                "recompute_from_parts"],
        seeds_defect=(
            "#5 'Held by wallets: paused' came from _XRP_AMM_STALE_AFTER = 2h "
            "sized against the plist StartInterval (1h), while the figure only "
            "advances when a ~2.75h pass COMPLETES. A gate sized against the "
            "INVOCATION period instead of the COMPLETION period. Same class as "
            "the old 60-min escrow gate -- so this check sweeps the WHOLE "
            "FAMILY of gates, not just this one."
        ),
    ),

    PublicNumber(
        id="homepage.escrowed_xrp",
        meaning="XRP locked in escrow, from the 6:30 AM ET census",
        source=Source(
            SourceKind.DB, "xrp_supply_block.escrow_all_total_xrp",
            ledger_decl="xrp_supply_block.escrow_ledger_index",
        ),
        formula="sum(escrow object Amount) over enumerated accounts",
        updates_every=24 * 3600,      # the 6:30 ET census
        max_age=ESCROW_STALE_AFTER,   # 26h, shared page+API+canary
        tolerance=Tolerance(rel=0.001),
        checks=["freshness", "gate_sized_against_completion_period"],
        notes=(
            "Already correct (93,600s = 26h, shared by page + API + canary with "
            "a parity test). Registered so the gate-family check has a known "
            "GOOD member -- a check that only ever sees bad inputs is untested."
        ),
    ),

    # ---- the burn figure, verified against Blockonomi 2027-01-02 ----------
    PublicNumber(
        id="homepage.burned_since_genesis_xrp",
        meaning="XRP destroyed as transaction fees since genesis",
        source=Source(
            SourceKind.DB, "xrp_supply_block.total_xrp",
            ledger_decl="xrp_supply_block.total_ledger_index",
        ),
        formula="XRP_DESIGN_SUPPLY_FALLBACK - total_xrp",
        parts=["XRP_DESIGN_SUPPLY_FALLBACK", "total_xrp"],
        labels=[Label(
            "index.html",
            "burned since genesis (transaction fees, derived from the total above)",
        )],
        updates_every=3600,
        max_age=ESCROW_STALE_AFTER,
        tolerance=Tolerance(rel=0.001),
        checks=["recompute_from_parts", "freshness", "monotonic_nondecreasing",
                "external_crosscheck"],
        notes=(
            "CITED EXTERNALLY: Blockonomi 2026-10-22 'XRP Ledger Statistics "
            "2026' attributes 'About 14.4 million' to us (PRESS_CITATIONS #22). "
            "Verified 2027-01-02: 14,503,132.07 XRP at ledger 109,406,641. "
            "A cited number earns a monotonic check -- burn can only rise, so a "
            "fall is a defect even inside tolerance. "
            "TRAP, measured: evernorth_daily_snapshot.total_xrp is ~473M "
            "(Evernorth treasury), NOT network supply. Computing burn from it "
            "yields a nonsense 99.5 BILLION. Network supply is ONLY "
            "xrp_supply_block.total_xrp. "
            "GAP: xrp_supply_block is a singleton, so there is no dated supply "
            "history and a past reading cannot be reconstructed."
        ),
    ),

    # ---- the guard that makes the figure decline to publish ---------------
    PublicNumber(
        id="homepage.total_xrp_is_fallback",
        meaning="Whether total supply came from the design constant, not a node",
        source=Source(
            SourceKind.RPC, "total_supply.fetch_total_supply_cached",
            ledger_decl="total_supply:ledger_index",
        ),
        formula="tot.get('is_fallback'); burn is SUPPRESSED when true",
        labels=[Label("index.html", "(burn line is hidden entirely when true)")],
        tolerance=Tolerance(abs_=0),
        checks=["suppression_rather_than_fallback"],
        notes=(
            "A published number that declines to publish. app.py:3375 gates the "
            "burn line on `not total_is_fallback`, so a fallback supply hides "
            "the figure instead of printing a wrong one. Registered because "
            "that property is a FEATURE and a future refactor could remove it "
            "without anyone noticing."
        ),
    ),

    # ---- #8: classifier dependency (Charlie, 2027-01-02) ------------------
    PublicNumber(
        id="analytics.human_pageviews_daily",
        meaning="Human pageviews for an ET day, as published/reported",
        source=Source(
            SourceKind.DB, "page_views via week_human_estimate",
            ledger_decl=None,
        ),
        formula="count(*) WHERE is_bot IS NULL AND {UA/self-probe clause}",
        parts=["is_bot", "user_agent", "is_poll"],
        updates_every=24 * 3600,
        tolerance=Tolerance(rel=0.05),
        checks=["classifier_dependency"],
        seeds_defect=(
            "#8 The series is NOT STABLE AGAINST ITS OWN CLASSIFIER. One "
            "enumerator (Chrome/122.0.0.0, DE) ran a rock-steady ~970 pv/day "
            "while is_bot_writer's catch rate swung 0%->94%: 12-27 966 rows/0 "
            "human, 12-31 970/914, 01-01 972/279. The -15.4% 'drop' on Jan 1 "
            "was classifier variance, not traffic. A number whose value depends "
            "on classifier state MUST DECLARE that dependency."
        ),
        notes=(
            "Also the register's answer to JJ's #6 and #7: the cure for "
            "reasoning from memory is that every value, source and formula is "
            "resolvable in one read."
        ),
    ),
]


def by_id(nid: str) -> PublicNumber:
    for n in REGISTER:
        if n.id == nid:
            return n
    raise KeyError(nid)


def ids() -> list[str]:
    return [n.id for n in REGISTER]
