"""No hand-written amendment copy may carry a typed vote count.

Why this guard exists (2026-12-15). `templates/_amendment_summaries.html`
(until 2026-12-17, `templates/amendments.html`) holds a
`{% set summaries = { ... } %}` block of hand-edited plain-English copy, one
entry per amendment. Three of those entries had vote tallies TYPED INTO the
prose:

    CryptoConditionsSuite  "Not enabled; 0 of 35 vote yes in our node's roll call..."
    XChainBridge           "...roll call: 6 of 35 trusted validators vote yes; needs 29 of 35."
    fixXChainRewardRounding "...roll call: 12 of 35 trusted validators vote yes; needs 29 of 35."

Nothing recomputed them. The 6 and the 12 were that amendment's
data.xrpl.org UNL count back in October 2026 (both appear in the signed
snapshots for 2026-10-01 and 2026-10-17) and were still rendering in
December, by which time the live roll-call table beneath them read 0 for
all three. The copy also mis-attributed the figure: it said "our node's
roll call" for a number that came from the Foundation's vote feed, and
cited xrpl.org Known Amendments, a third source that carries no tally.

The template already states this rule in a comment at the roll-call card:
"NUMBERS ARE TEMPLATED, never typed. A literal '29 of 35' rots the..." —
the violations sat ~60 lines above it. This test is that comment, enforced.

Live vote figures belong to the roll-call table and the vote line, both of
which render from state on every request. Prose must carry none.
"""

import re
from pathlib import Path

import pytest

# Redesign PR 2 (2026-12-17): the `{% set summaries = { ... } %}` block moved
# out of amendments.html into this partial so /amendments/<name> renders the
# same approved copy. This guard follows the CONTENT, not the filename -- left
# pointing at amendments.html it would raise on a missing block (as it did in
# the chain run that caught this), or worse, pass vacuously once the old file
# no longer contains the copy it exists to police.
TEMPLATE = (Path(__file__).resolve().parent.parent
            / "templates" / "_amendment_summaries.html")

# The hand-written copy block. Anchored on the Jinja assignment so a renamed
# or moved block fails loudly here rather than silently scanning nothing.
BLOCK_START = "{% set summaries = {"

# Copy fields a reader actually sees. Handles escaped quotes and a value that
# wraps across lines.
COPY_FIELD_RE = re.compile(
    r'"(plain|explain|summary)":\s*_\(\s*"((?:[^"\\]|\\.)*)"\s*\)',
    re.S,
)

# Each pattern is one way a moving quantity gets frozen into prose.
TYPED_COUNT_PATTERNS = [
    (re.compile(r"\b\d+\s+of\s+\d+\b"), 'literal "N of M" vote count'),
    (re.compile(r"\b\d+\s*/\s*\d+\s+yes\b"), 'literal "N/M yes" tally'),
    (re.compile(r"\bneeds\s+\d+\b", re.I), 'literal "needs N" majority bar'),
    (
        re.compile(r"\b\d+\s+(?:trusted\s+)?validators?\b", re.I),
        "literal validator count",
    ),
    (re.compile(r"\b\d+\s*%\s*(?:support|yes)\b", re.I), "literal support percentage"),
]

# Strings that MUST be rejected. This pins the patterns themselves, so a
# rotted regex (one that matches nothing) fails the suite instead of
# reporting a clean template. These are the three real violations removed
# on 2026-12-15, verbatim.
KNOWN_BAD_SAMPLES = [
    "Not enabled; 0 of 35 vote yes in our node's roll call; xrpl.org lists it as obsolete.",
    "Not enabled. Our node's roll call: 6 of 35 trusted validators vote yes; needs 29 of 35. Source: xrpl.org Known Amendments.",
    "Not enabled. Our node's roll call: 12 of 35 trusted validators vote yes; needs 29 of 35. Source: xrpl.org Known Amendments.",
]

# Legitimate copy that must NOT trip the patterns — version numbers, spec
# numbers, years, hash algorithm names. Keeps the guard from being "fixed"
# by loosening it until it catches nothing.
KNOWN_GOOD_SAMPLES = [
    "Shipped in rippled v2.2.0; the amendment has since been retired in rippled's develop branch.",
    "Native cross-chain bridge primitive, including the EVM-compatible sidechain announced by Ripple in 2023.",
    "beyond PREIMAGE-SHA-256 to include the other families defined in the IETF draft (PREFIX-SHA-256, THRESHOLD, RSA-SHA-256, ED25519-SHA-256).",
    "Re-shipped version of PermissionDelegation with the v2.6.1 bug fixed.",
    "Shipped in rippled v3.3.0 alongside the base amendment, superseding the original.",
]


def _copy_block() -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    start = src.find(BLOCK_START)
    assert start != -1, (
        f"{BLOCK_START!r} not found in {TEMPLATE.name} — the copy block was "
        "renamed or moved. Re-anchor this test rather than deleting it."
    )
    # End at the Jinja close of the block.
    end = src.find("} %}", start)
    assert end != -1, "could not find the end of the summaries block"
    return src[start:end]


def _copy_fields() -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in COPY_FIELD_RE.finditer(_copy_block())]


def _offenders(text: str) -> list[str]:
    return [label for rx, label in TYPED_COUNT_PATTERNS if rx.search(text)]


def test_copy_block_is_found_and_substantial():
    """Guard the guard: a parser that silently matches nothing reads green."""
    fields = _copy_fields()
    assert len(fields) >= 30, (
        f"only {len(fields)} copy fields parsed out of the summaries block; the "
        "extractor is probably broken, which would make the scan below vacuous"
    )
    kinds = {k for k, _ in fields}
    assert {"plain", "explain", "summary"} & kinds, f"unexpected field kinds: {kinds}"


@pytest.mark.parametrize("sample", KNOWN_BAD_SAMPLES)
def test_patterns_reject_the_real_violations(sample):
    """The three strings removed on 2026-12-15 must still be detected."""
    assert _offenders(sample), (
        "pattern set no longer catches a known typed count; a loosened regex "
        f"would let this back in: {sample!r}"
    )


@pytest.mark.parametrize("sample", KNOWN_GOOD_SAMPLES)
def test_patterns_allow_legitimate_copy(sample):
    """Version/spec numbers and years are not vote counts."""
    assert not _offenders(sample), (
        f"pattern set is too broad — it flags legitimate copy: {sample!r}"
    )


def test_no_typed_vote_counts_in_amendment_copy():
    """The actual check: no reader-visible amendment copy carries a tally."""
    failures = []
    for kind, text in _copy_fields():
        hits = _offenders(text)
        if hits:
            failures.append(f'  [{kind}] {"; ".join(hits)}\n      {text[:160]}')
    assert not failures, (
        "hand-written amendment copy contains typed vote counts. Live figures "
        "belong to the roll-call table and the vote line, which render from "
        "state on every request; prose goes stale and cannot be corrected by "
        "the data.\n" + "\n".join(failures)
    )
