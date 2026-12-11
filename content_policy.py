"""Single source of truth for what we serve and what must never appear in it.

Extracted from tests/test_no_owner_name_leak.py (PR #247, merged 2026-12-06)
on Charlie's instruction 2026-12-10: "reuse the allowlist from #247's leak
test (one source of truth)". That test keeps every one of its assertions and
now imports these constants instead of carrying its own copies, so the
nightly Layer 1 audit and the CI guard can never disagree about policy.

Nothing here does I/O. Pure data + pure predicates, so both callers can be
tested with no DB, no network and no `import app`.
"""

from __future__ import annotations

import re

# ══ 1. Owner-name policy (verbatim from #247) ════════════════════════════
OWNER_PATTERNS = re.compile(r"Charlie|\bJJ\b|owner ruling", re.I)

# The ONLY permitted occurrences. Each is a deliberate authorship signature.
# MARKER-BASED, NOT ROUTE-BASED (Charlie ruling 2026-12-06): a route-level
# exemption for /about would have hidden 7 real leaks on that one page, since
# it carries both the deliberate byline and internal notes.
AUTHORSHIP_MARKERS = (
    "person-charlie",                      # JSON-LD @id, about.html
    '"name": "Charlie Bruce"',             # JSON-LD Person name
    "Charlie Bruce is the developer",      # about.html bio
    "operated by Charlie Bruce",           # terms.html ownership
    '"curator": "Charlie Bruce"',          # receipt_pubkey.json
    "Primary curator:</strong> Charlie Bruce",   # /registry/taxonomy rendered
    "Primary curator:** Charlie Bruce",          # same, raw markdown
    "Charlie Bruce",                       # bare byline inside the above blocks
)

# TWO ENTRIES WERE NOT SERVED PATHS (found 2026-12-10 when this list was
# first driven with status assertions instead of a skip-on-404):
#   "/agents.json" -> 404 on prod AND locally; the served path is
#       "/.well-known/agents.json" (app.py:1200). The agents.json surface --
#       17.9 KB of prose -- had therefore NEVER been leak-checked.
#   "/wallet"      -> 404; the route is "/wallet/<address>" (app.py:10219),
#       so the 147 KB wallet page had never been checked either. Pinned to a
#       well-known stable address (Bitstamp cold wallet, same fixture value
#       tests/conftest.py already uses) so the page really renders.
# Both previously resolved to the 404 error page and were silently skipped,
# which is why the old route-level skip was replaced by a pinned status.
PUBLIC_ROUTES = [
    "/", "/amendments", "/contact", "/about", "/terms", "/tokens",
    "/wallet/rEhxGqkqPPSxQ3P25J66ft5TwpzV14k2de",
    "/whales", "/pools", "/rwa", "/regulation", "/methodology", "/coverage",
    "/network", "/learn", "/credentials", "/registry/taxonomy", "/robots.txt",
    "/.well-known/agents.json", "/llms.txt", "/openapi.json", "/check.json",
    "/.well-known/snapshots/receipt_pubkey.json",
    "/.well-known/verified-tokens.json",
]

STATIC_TEXT_SUFFIXES = (".js", ".css", ".txt", ".json", ".svg", ".xml", ".md")

# How much text around a hit is searched for an allowlisted marker. #247 used
# 90 characters either side; kept identical so behaviour does not shift.
MARKER_WINDOW = 90


def owner_name_leaks(body: str, window: int = MARKER_WINDOW) -> list[str]:
    """Owner-name occurrences that are NOT one of the agreed markers."""
    out = []
    for m in OWNER_PATTERNS.finditer(body or ""):
        ctx = (body or "")[max(0, m.start() - window): m.end() + window]
        if any(a in ctx for a in AUTHORSHIP_MARKERS):
            continue
        out.append(ctx.replace("\n", " ").strip()[:150])
    return out


# ══ 2. Banned words (Charlie 2026-12-10) ═════════════════════════════════
# "scam" and "impostor" are banned outright on reader-facing surfaces: we
# describe what the ledger shows and let the reader conclude. Calling an
# account a scam is an accusation we cannot substantiate from ledger data,
# and it is the kind of claim that attracts a legal letter.
ALWAYS_BANNED = ("scam", "impostor")

# "verified" is banned EXCEPT as one of our two-way-proof tier labels. The
# word implies we checked something; it is only true where the on-ledger
# Domain field and that domain's xrp-ledger.toml agree (the two-way chain).
CONDITIONAL_BANNED = ("verified",)

# Contexts where "verified" IS the two-way-proof tier label and is therefore
# correct. Matched as substrings in a window around the hit, same mechanism
# as the authorship markers.
VERIFIED_TWO_WAY_MARKERS = (
    "two-way verified",                  # /about summary line
    "Verified issuers display",          # /about mechanism description
    "verified-tokens.json",              # the published attestation file
    "two_way_proof",                     # machine field name
    "xrp-ledger.toml",                   # the other half of the chain
    "#attestation",                      # link to the methodology anchor
)

# SIGNATURE-VERIFICATION SENSE -- ALLOWED OUTRIGHT (Charlie ruling
# 2026-12-10 18:27 ET, resolving the question Layer 1 raised on arrival).
# This is the permalink's leaf verdict: a cryptographic statement that the
# signed snapshot's signature verifies. "Verified" is literally what
# happened and it is checkable by anyone, so it is correct usage.
VERIFIED_SIGNATURE_MARKERS = (
    "VERIFICATION FAILED",        # the negative arm of the same verdict
    "chain link unproven",        # the partial arm
    "still verifies",             # leaf-unchanged note
    "re-verified by anyone",      # permalink intro, independent verifiability
    "signed snapshot",
    "leaf",                       # within +-90 chars of "verified" on the
                                  # permalink this reliably means the leaf
                                  # verdict, not an issuer identity claim
)

# AWAITING A REWORD, kept at severity "review" (Charlie 2026-12-10: "keep
# /check's 'All findings verified' at review; I'll reword it myself later").
# That pill means every checkable item has a first-party identity claim on
# file -- NOT the two-way domain proof and NOT a signature check. The page
# itself has to add that verified does not mean safe to send money, which is
# the tell that the word is carrying more weight than it earns. Reported at
# "review" so it stays on the list until he rewords it, rather than being
# silently exempted and then forgotten.
VERIFIED_PENDING_RULING = (
    "status-pill--verified",
    "All findings verified",
    "tier == 'verified'",
)


def banned_word_hits(body: str, window: int = MARKER_WINDOW) -> list[dict]:
    """Banned-word occurrences on a reader-facing body.

    Returns dicts: {"word", "severity", "evidence"}. severity is "error" for
    a real violation and "review" for a "verified" usage that belongs to a
    mechanism awaiting Charlie's ruling.
    """
    text = body or ""
    out: list[dict] = []
    for word in ALWAYS_BANNED:
        for m in re.finditer(rf"\b{re.escape(word)}\w*", text, re.I):
            ctx = text[max(0, m.start() - window): m.end() + window]
            out.append({
                "word": word,
                "severity": "error",
                "evidence": " ".join(ctx.split())[:150],
            })
    for word in CONDITIONAL_BANNED:
        for m in re.finditer(rf"\b{re.escape(word)}\w*", text, re.I):
            ctx = text[max(0, m.start() - window): m.end() + window]
            if any(a in ctx for a in VERIFIED_TWO_WAY_MARKERS):
                continue                      # correct two-way-proof label
            if any(a in ctx for a in VERIFIED_SIGNATURE_MARKERS):
                continue                      # correct signature statement
            sev = ("review"
                   if any(a in ctx for a in VERIFIED_PENDING_RULING)
                   else "error")
            out.append({
                "word": word,
                "severity": sev,
                "evidence": " ".join(ctx.split())[:150],
            })
    return out
