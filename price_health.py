"""Per-source health for the XRP/USD price check, each venue in its own terms.

WHY. The old guard (`_rlusd_diverges_from_both`) refused to serve whenever
RLUSD disagreed with EVERY sanity source by >3%. It had no notion of health,
so on 2026-11-29 two dead pools outvoted a live one:

    RLUSD         1,910,791 XRP reserve   impact@$1k  0.37%
    USDC            140,613 XRP reserve   impact@$1k  0.86%
    USD.GateHub      10,035 XRP reserve   impact@$1k  9.01%
    USD.Bitstamp      4,040 XRP reserve   impact@$1k 20.16%

GateHub and Bitstamp had drifted +14% and +5% off market, both disagreed with
RLUSD, so the oracle withheld every USD figure site-wide — while RLUSD and
USDC agreed with each other AND with an outside reference to within 0.1%.
The guard could not tell "the primary is wrong" from "both references are
dead", because it only ever compared them to each other.

HEALTH IS MEASURED ON THE VENUE WE PRICE FROM. The oracle derives its number
from AMM pool reserves (`amm_info`), not order books — `book_offers` appears
zero times in price_oracle.py. So an AMM is judged on reserve size and price
impact; "spread" is meaningless for a constant-product curve. An order book
is judged on depth and spread. Mixing the two was a real mistake made and
caught during this work.

A cross-check may be either venue, and the XRP/USDC ORDER BOOK is included
as a backup so one small pool draining cannot switch the price off.
"""
from __future__ import annotations

import logging
import os

# ── thresholds (Charlie, 2026-11-29) ────────────────────────────────
#
# Set from the live measurements above, not from taste. Each separates the
# live venues from the dead ones by roughly an order of magnitude.
MIN_AMM_XRP_RESERVE = 100_000.0   # RLUSD 1.91M, USDC 140K pass; GH 10K, BS 4K fail
MAX_AMM_IMPACT_PCT = 1.0          # RLUSD 0.37%, USDC 0.86% pass; GH 9.01%, BS 20.16% fail
AMM_IMPACT_NOTIONAL_USD = 1_000.0

MIN_BOOK_DEPTH_USD = 10_000.0     # RLUSD $54K, USDC $42K pass; GH $4.2K, BS $4 fail
MAX_BOOK_SPREAD_PCT = 1.0         # RLUSD 0.07%, USDC 0.18% pass; GH 1.31%, BS 4.73% fail

MAX_DIVERGENCE_PCT = 3.0

# NOTE on 1.0 vs 1.5 for MAX_AMM_IMPACT_PCT: USDC measured 0.86%, only 14%
# under this ceiling, so a modest withdrawal removes our only cross-check and
# fails the site closed. Charlie ruled 1.0% and added the XRP/USDC ORDER BOOK
# as a second USDC source precisely so that one pool cannot do that.

AGREED = "agreed"
DISAGREED = "disagreed"
IGNORED = "ignored"
NOT_COMPARED = "not compared"

# book_id -> the name a visitor reads. Internal ids leak the issuer slug
# ('XRP/USDC.circle'), which is precise and unreadable.
#
# SEVEN sources, and every name states its VENUE. GateHub and Bitstamp are
# each present TWICE -- once as a pool judged on reserve and impact, once as
# an order book judged on depth and spread. An earlier version rendered a
# pool verdict under the name "GateHub USD order book", so a visitor read
# "order book ignored -- pool reserve below the minimum": the right verdict
# wearing the wrong venue's name. Renaming could not fix that; the source had
# to be built as both.
FRIENDLY_NAMES = {
    "XRP/USDC.circle": "USDC order book",
    "XRP/USD.gatehub": "GateHub USD order book",
    "XRP/USD.bitstamp": "Bitstamp USD order book",
}

# ── reason CODES, not sentences ────────────────────────────────
#
# The walker used to store prose like
#   "funded depth $0 within 1% of mid, below $10,000; spread 4.49%..."
# straight into book_health.reason, which Render then rendered. Two problems:
# the figures violate the no-dollar rule on a fail-closed page, and prose in
# a database column cannot be re-worded without a migration.
#
# Codes are stored; the TEXT lives here and is figure-free by construction.
REASON_TEXT = {
    "depth_below_min": "too little depth near the mid price",
    "spread_above_max": "the spread is too wide",
    "empty_book": "no offers on the book",
    "reserve_below_min": "pool reserve below the minimum",
    "impact_above_max": "a trade would move the price too far",
    "pool_empty": "pool is empty",
    "pool_not_found": "pool not found",
    "fetch_failed": "the measurement could not be completed",
    "no_recent_measurement": "no recent measurement",
    "unparseable_offer": "an offer could not be read",
}
REASON_FALLBACK = "reason unavailable"


def reason_to_text(reason: str | None) -> str:
    """Turn stored codes into figure-free text. NEVER raises.

    A clause carrying a '$' or an unknown code is DROPPED and logged rather
    than rendered -- nothing in the request path may raise, and a visitor
    must never be shown a dollar figure on a page that says it has no price.
    If every clause is dropped, the caller gets REASON_FALLBACK.
    """
    if not reason:
        return REASON_FALLBACK
    out = []
    for raw in str(reason).split(","):
        code = raw.strip()
        if not code:
            continue
        if "$" in code or code not in REASON_TEXT:
            logging.getLogger(__name__).warning(
                "dropping unrenderable reason clause %r", code)
            continue
        out.append(REASON_TEXT[code])
    return "; ".join(out) if out else REASON_FALLBACK


# Reason phrases, split by the rule family that can produce them. A pool is
# judged on reserve size and price impact; a book on depth, spread and the
# age of its stored measurement. A reason crossing families means a verdict
# was built by the wrong code path, which the cross-family test catches.
POOL_REASON_PHRASES = (
    "pool reserve below the minimum",
    "a trade would move the price too far",
    "pool is empty",
    "pool request failed",
    "pool not found",
)
BOOK_REASON_PHRASES = (
    "too little depth near the mid price",
    "the spread is too wide",
    "empty order book",
    "book request failed",
    "last measured",            # "... older than 180s"
    "measurement failed",
    "unparseable offer",
    "book unhealthy",
)


def friendly(name: str) -> str:
    return FRIENDLY_NAMES.get(name, name)


def reason_crosses_family(venue: str, reason: str) -> bool:
    """True when a reason belongs to the OTHER venue's rule family.

    Used by a test rather than at runtime: the point is to fail the build if a
    pool verdict ever acquires a book reason or vice versa, which is how
    "order book ignored -- pool reserve below the minimum" reached a visitor.
    """
    if not reason:
        return False
    own, other = ((POOL_REASON_PHRASES, BOOK_REASON_PHRASES)
                  if venue == "pool"
                  else (BOOK_REASON_PHRASES, POOL_REASON_PHRASES))
    return (any(p in reason for p in other)
            and not any(p in reason for p in own))

# ── USDC issuer, READ from our verified records ─────────────────────
#
# NEVER hand-type this. price_oracle._STABLE_KEYS carried
#   ("USDC", "rcEGREd8NmkKRE8GE424sksyt1tJVFZwu")  # placeholder
# with both a wrong address AND the wrong currency format (bare "USDC"
# instead of the 40-char hex), so it could never match a real trustline and
# USDC was silently absent from the anchor set entirely.
#
# token_names.json holds the walker-verified entry: tier `toml`, verified_via
# https://circle.com/.well-known/xrp-ledger.toml. Reading it means the
# cross-check issuer is whatever we have actually proven, and a test asserts
# the two agree.
USDC_HEX = "5553444300000000000000000000000000000000"

# Resolved RELATIVE TO THIS MODULE, never an absolute machine path.
#
# This was "/Users/charliebruce/xrpl_test/token_names.json", which passed
# every local run because the file exists on that Mac -- and failed on the
# GitHub runner, where CI caught it. The same path would also have been
# wrong on Render (/opt/render/project/src) and on the Lenovo
# (/home/charlie/xrpldashboard), so verified_usdc_issuer() would have raised
# in production, left usdc_issuer = None, and failed the price check CLOSED
# on every request. A machine-specific path is invisible to a local replay by
# construction.
_TOKEN_NAMES = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "token_names.json")


# Circle's USDC issuer on the XRP Ledger, PINNED.
#
# The address also lives in token_names.json, verified tier="toml" against
# https://circle.com/.well-known/xrp-ledger.toml. Pinning it here means the
# one address that can qualify a price is stated in code and changes only by
# a reviewed edit -- a data file is easier to change than a constant, and a
# silently swapped issuer would let the wrong token vouch for the site's
# price. test_usdc_issuer_constant.py fails if the two ever disagree.
USDC_ISSUER = "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE"


def verified_usdc_issuer(path: str = _TOKEN_NAMES) -> str:
    """The Circle USDC issuer from our verified records. Raises if absent
    or not toml-verified -- failing loudly beats falling back to a guess.

    Also raises if the verified record disagrees with the pinned
    USDC_ISSUER. A new issuer address should arrive as a reviewed code
    change, never as a quiet edit to a JSON file that the price check then
    trusts on sight.
    """
    import json
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    for rec in data.values():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("currency_display", "")).upper() != "USDC":
            continue
        issuer = rec.get("issuer")
        tier = rec.get("tier")
        via = str(rec.get("verified_via") or "")
        if not issuer:
            continue
        if tier != "toml" or "circle.com" not in via:
            raise ValueError(
                f"USDC record for {issuer} is not toml-verified against "
                f"circle.com (tier={tier!r}, verified_via={via!r})")
        if issuer != USDC_ISSUER:
            raise ValueError(
                f"verified USDC issuer {issuer} does not match the pinned "
                f"USDC_ISSUER {USDC_ISSUER}; a changed issuer must be a "
                f"reviewed code change")
        return issuer
    raise ValueError(f"no verified USDC record found in {path}")


class Verdict:
    """One source's health and, if healthy, its agreement with the primary."""

    def __init__(self, name: str, venue: str, price: float | None,
                 healthy: bool, reason: str = "",
                 numbers: str = ""):
        self.name = name
        self.venue = venue          # "pool" | "book"
        self.price = price
        self.healthy = healthy
        self.reason = reason        # why ignored, when unhealthy
        self.numbers = numbers      # the measurements, for the log
        self.status = IGNORED if not healthy else None
        self.divergence_pct: float | None = None
        # Set on the RLUSD pool only. Drives the "price source" phrasing and
        # keeps it out of the divergence loop.
        self.is_primary = False
        # True only for the Circle USDC sources. Only they can SATISFY the
        # rule; the four legacy sources can fail it but never qualify it.
        self.counts_as_usdc = False

    def as_phrase(self) -> str:
        """The per-source fragment shown in the failure hover.

        NEVER claims agreement without a measured divergence. A fail-closed
        path can short-circuit before evaluate() compares anything, leaving
        status and divergence_pct unset -- the earlier version fell through to
        the "agreed" branch in that case and crashed on
        None.__format__, which was the lucky outcome. Had divergence_pct been
        0.0 instead of None it would have told a visitor a source agreed when
        nothing had been compared.
        """
        label = friendly(self.name)
        if not self.healthy:
            return f"{label} ignored — {reason_to_text(self.reason)}"
        # The primary is the PRICE SOURCE. It cannot agree or disagree with
        # itself, so rendering it with a divergence phrase was nonsense --
        # earlier copy read "RLUSD pool agreed — 0.05% apart", which was the
        # USDC gap wearing the primary's name.
        if self.is_primary:
            return f"{label}: price source"
        if self.divergence_pct is None:
            return (f"{label} not compared — the check stopped before "
                    f"reaching it")
        if self.status == DISAGREED:
            return (f"{label} disagreed — {self.divergence_pct:.2f}% apart, "
                    f"above the {MAX_DIVERGENCE_PCT:.0f}% limit")
        return f"{label} agreed — {self.divergence_pct:.2f}% apart"


def amm_impact_pct(xrp_reserve: float, token_reserve: float,
                   fee_pct: float, notional_usd: float = AMM_IMPACT_NOTIONAL_USD
                   ) -> float | None:
    """Price impact of buying `notional_usd` of XRP from the pool.

    Constant product: paying dy tokens (net of fee) returns
    dx = X*dy/(Y+dy). Impact is how far the effective rate lands from spot.
    A pool with no spread still punishes size, which is the AMM analogue of a
    wide book.
    """
    if xrp_reserve <= 0 or token_reserve <= 0 or notional_usd <= 0:
        return None
    spot_usd_per_xrp = token_reserve / xrp_reserve
    dy = notional_usd * (1.0 - max(0.0, fee_pct) / 100.0)
    dx = xrp_reserve * dy / (token_reserve + dy)
    if dx <= 0:
        return None
    effective = notional_usd / dx          # USD per XRP actually paid
    return abs(effective - spot_usd_per_xrp) / spot_usd_per_xrp * 100.0


def amm_verdict(name: str, xrp_reserve: float, token_reserve: float,
                fee_pct: float) -> Verdict:
    """Health of an AMM pool: reserve size AND price impact at $1,000."""
    if xrp_reserve <= 0 or token_reserve <= 0:
        return Verdict(name, "pool", None, False, "pool_empty",
                       "xrp_reserve=0")
    price = token_reserve / xrp_reserve
    impact = amm_impact_pct(xrp_reserve, token_reserve, fee_pct)
    nums = (f"xrp_reserve={xrp_reserve:,.0f} token_reserve={token_reserve:,.0f} "
            f"fee={fee_pct:.3f}% impact@${AMM_IMPACT_NOTIONAL_USD:,.0f}="
            f"{(impact if impact is not None else float('nan')):.2f}%")
    # Reasons carry NO figures. They are rendered to visitors on a
    # fail-closed page, where a dollar amount would read as a live quote for
    # a price we are explicitly declining to publish. The measurements live
    # in `nums`, which only ever reaches the logs.
    # CODES, matching the walker. as_phrase() runs every reason through
    # reason_to_text(), so prose here would be dropped as an unknown code and
    # every unhealthy pool would render "reason unavailable".
    why = []
    if xrp_reserve < MIN_AMM_XRP_RESERVE:
        why.append("reserve_below_min")
    if impact is None or impact > MAX_AMM_IMPACT_PCT:
        why.append("impact_above_max")
    return Verdict(name, "pool", price, not why, ",".join(why), nums)


def book_verdict(name: str, best_bid: float | None, best_ask: float | None,
                 depth_within_1pct_usd: float) -> Verdict:
    """Health of an order book: depth within 1% AND spread."""
    if not best_bid or not best_ask or best_bid <= 0 or best_ask <= 0:
        return Verdict(name, "book", None, False, "empty_book", "no offers")
    mid = (best_bid + best_ask) / 2.0
    spread = (best_ask - best_bid) / mid * 100.0
    nums = (f"bid={best_bid:.4f} ask={best_ask:.4f} spread={spread:.2f}% "
            f"depth_1pct=${depth_within_1pct_usd:,.0f}")
    # Figure-free, same reason as amm_verdict.
    # CODES, same reason as amm_verdict.
    why = []
    if depth_within_1pct_usd < MIN_BOOK_DEPTH_USD:
        why.append("depth_below_min")
    if spread > MAX_BOOK_SPREAD_PCT:
        why.append("spread_above_max")
    return Verdict(name, "book", mid, not why, ",".join(why), nums)


class Decision:
    """The overall outcome. `price` is None whenever we fail closed."""

    def __init__(self, price: float | None, primary: Verdict,
                 crosschecks: list[Verdict], failure_reason: str = ""):
        self.price = price
        self.primary = primary
        self.crosschecks = crosschecks
        self.failure_reason = failure_reason

    @property
    def serving(self) -> bool:
        return self.price is not None


def annotate(primary: Verdict, crosschecks: list[Verdict]) -> None:
    """Give EVERY source a real verdict, independent of the overall outcome.

    "not compared" is reserved for a source that genuinely could not be
    measured. It used to leak out for sources that were fetched perfectly
    well, because every fail-closed path returned a Decision WITHOUT calling
    evaluate() -- so a healthy USDC pool sitting 0.02% from the primary was
    reported to visitors as "not compared - the check stopped before reaching
    it". The check had not stopped; nobody had asked the question.

    That mattered because the hover is the only place a reader can see WHY a
    price was withheld. Telling them four of seven sources were never looked
    at, when they were, misdescribes the system as broken rather than
    cautious.

    Idempotent, so evaluate() calling it after a fail-closed path already did
    is harmless.
    """
    if primary.price is None:
        # No trustworthy baseline exists, so "not compared" is the honest
        # answer for every healthy cross-check -- there was nothing to
        # compare AGAINST.
        return
    for c in crosschecks:
        if not c.healthy or c.price is None:
            continue          # unhealthy renders as "ignored - <reason>"
        c.divergence_pct = abs(primary.price - c.price) / primary.price * 100.0
        c.status = (DISAGREED if c.divergence_pct > MAX_DIVERGENCE_PCT
                    else AGREED)


def evaluate(primary: Verdict, crosschecks: list[Verdict],
             usdc_names: tuple[str, ...]) -> Decision:
    """Serve the primary pool's price only if ALL of:

      * the primary pool is healthy;
      * at least one healthy USDC source exists (pool OR book);
      * every healthy cross-check agrees with the primary within 3%.

    Otherwise fail closed. The second condition is what stops a lone thin
    pool deciding the site's price, and the third is what stops health
    filtering alone from waving through a primary that has itself drifted.
    """
    # Annotate FIRST, so even the fail-closed returns below describe each
    # source accurately.
    annotate(primary, crosschecks)

    if not primary.healthy:
        return Decision(None, primary, crosschecks,
                        "the XRP/RLUSD pool is too small or too costly to "
                        "trade to derive a price from")

    healthy = [c for c in crosschecks if c.healthy]

    healthy_usdc = [c for c in healthy if c.name in usdc_names]
    if not healthy_usdc:
        return Decision(None, primary, crosschecks,
                        "no healthy XRP/USDC source was available to "
                        "cross-check against")

    if any(c.status == DISAGREED for c in healthy):
        return Decision(None, primary, crosschecks,
                        "a healthy cross-check disagreed with the "
                        "XRP/RLUSD pool")

    return Decision(primary.price, primary, crosschecks)


# ── strings ─────────────────────────────────────────────────────────

SOURCE_LINE = ("derived from the XRP/RLUSD pool on the XRP Ledger, "
               "cross-checked against XRP/USDC")
FAILURE_HEADER = "XRP price unavailable"


def failure_hover(decision: Decision) -> str:
    """Assemble the failure hover. REFUSES to build one for a serving
    verdict — a serving decision must never be able to render
    "XRP price unavailable", so this raises rather than returning text a
    caller might paste into the header.
    """
    if decision.serving:
        raise ValueError(
            "failure_hover() called on a SERVING decision; a served price "
            "must never render the unavailable string")
    # NO DOLLAR FIGURES on a fail-closed page. Publishing a number beside
    # "XRP price unavailable" would hand the visitor the very quote we are
    # declining to stand behind -- and it would be the figure that failed its
    # own cross-check. Prices appear only when the verdict is SERVE.
    parts = [f"No XRP/USD price could be verified: {decision.failure_reason}."]
    decision.primary.is_primary = True
    parts.append(decision.primary.as_phrase() + ".")
    for c in decision.crosschecks:
        parts.append(c.as_phrase() + ".")
    # LAST-RESORT SWEEP. reason_to_text() already drops unrenderable clauses,
    # but nothing in the request path may raise, so a figure that reaches here
    # by some other route is dropped and logged rather than thrown. A visitor
    # seeing one fewer clause is survivable; a 500 on every page is not.
    clean = []
    for part in parts:
        if "$" in part:
            logging.getLogger(__name__).warning(
                "dropping hover clause containing a figure: %r", part)
            continue
        clean.append(part)
    return " ".join(clean) if clean else (
        f"No XRP/USD price could be verified: {REASON_FALLBACK}.")


def log_row(decision: Decision, outside_label: str,
            outside_price: float | None) -> dict:
    """One structured row per hourly sample, for methodology history.

    Carries every source's price, its health numbers and verdict, plus the
    overall decision — the 7/30-day failure-rate question could not be
    answered tonight because nothing retained this.
    """
    srcs = [decision.primary] + list(decision.crosschecks)
    return {
        "decision": "serve" if decision.serving else "fail_closed",
        "served_price": decision.price,
        "failure_reason": decision.failure_reason or None,
        "outside_reference_label": outside_label,
        "outside_reference_price": outside_price,
        "sources": [
            {"name": s.name, "venue": s.venue, "price": s.price,
             "healthy": s.healthy, "status": s.status,
             "divergence_pct": s.divergence_pct,
             "reason": s.reason or None, "numbers": s.numbers}
            for s in srcs
        ],
    }
