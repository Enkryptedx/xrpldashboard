"""A roll-call row for a hash our node has no definition for must say so.

Why this exists (2026-12-15). The roll-call recorder tallies every amendment
hash UNL validators attach to a validation. Some of those hashes are absent
from our own node's `feature` RPC, so `fetch_amendments_state` never puts
them in `in_flight` (that loop requires `features[h]['supported']`) and
`build_card` has no display name for them. The row then degraded to a bare
8-char prefix -- on 2026-12-15 the live page showed:

    7300E101        8        8 / 29      short by 21

with a real vote count beside a hex string and nothing saying why it has no
name. That is the row a reader is most likely to misread as an amendment the
page merely failed to label.

The label deliberately does NOT claim a "newer build". Checked 2026-12-15
against the recorder's own `server_version` column: the 8 validators voting
yes on 7300E101... reported encoded version 0x183b030500c00000, the SAME
version as the 26 validators NOT voting for it, and the single validator on a
higher version (0x183b030501000000) was not among the yes votes. A newer
binary is therefore disproven, not merely unproven. The probable cause is an
explicit hash in those operators' rippled.cfg [amendments] stanza, which we
cannot see, so the copy states only what we can show.

The count in the label is templated from the tally. A typed count is what
PR #300 removed from this same page; this test keeps it from coming back by
a different door.
"""

import re
from pathlib import Path

import roll_call_card

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "amendments.html"

UNKNOWN_HASH = "7300E10109D19BF1E87ACE63D3A79CD4ED6B9851C37D93ED94DE9BD41CF56835"
KNOWN_HASH = "2110E4A19966E2EF517C0A8C56A5F35099D7665B0BB89D7B126B30D50B86AAD5"


def _round(tallies, *, vl=109013503, seen=35, unl=35):
    return {
        "voting_ledger": vl,
        "flag_ledger": vl + 1,
        "observed_iso": "2026-12-15T21:31:08Z",
        "unl_size": unl,
        "seen": seen,
        "trusted_available": unl,
        "threshold": (seen * 80) // 100,
        "needed": ((seen * 80) // 100) + 1,
        "unl_sequence": 86,
        "tallies": tallies,
        "rounds_recorded": 400,
        "first_round_iso": "2026-10-01T00:00:00Z",
    }


def _card(**kw):
    tallies = {
        KNOWN_HASH: (21, 21, False),
        UNKNOWN_HASH: (8, 8, False),
    }
    in_flight = [{"hash": KNOWN_HASH, "name": "ConfidentialTransfer"}]
    return roll_call_card.build_card([_round(tallies, **kw)], in_flight)


def _row(card, h):
    return next(r for r in card["rows"] if r["hash"] == h.upper())


def test_unrecognized_hash_is_flagged():
    card = _card()
    assert _row(card, UNKNOWN_HASH)["unrecognized"] is True


def test_recognized_amendment_is_not_flagged():
    """Guard the guard: a flag that is always True would label every row."""
    card = _card()
    assert _row(card, KNOWN_HASH)["unrecognized"] is False


def test_unrecognized_row_still_carries_its_live_count():
    """The label's whole value is that the count is real."""
    row = _row(_card(), UNKNOWN_HASH)
    assert row["yes_carried"] == 8
    assert row["name"] == UNKNOWN_HASH[:8]


def test_enabled_amendment_is_not_flagged_unrecognized():
    """An enabled amendment gets its name from recognized_enabled, not in_flight."""
    tallies = {KNOWN_HASH: (30, 30, True)}
    card = roll_call_card.build_card(
        [_round(tallies)],
        [],
        enabled=[{"hash": KNOWN_HASH, "name": "BatchV1_1"}],
    )
    row = _row(card, KNOWN_HASH)
    assert row["unrecognized"] is False
    assert row["name"] == "BatchV1_1"


# ── the rendered label ──

def _unrecognized_span() -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    k = src.find("data-roll-call-unrecognized")
    assert k != -1, (
        "the unrecognized-row label is gone from templates/amendments.html. "
        "It exists so a bare hash is never shown with a live vote count and "
        "no explanation -- re-add it rather than deleting this test."
    )
    start = src.rfind("<", 0, k)
    end = src.find("</span>", k)
    assert end != -1
    return src[start:end]


def test_label_wording_is_present_and_approved():
    span = _unrecognized_span()
    assert "Not in our node\\'s software" in span or "Not in our node's software" in span
    assert "does not carry a definition for this amendment" in span
    assert "show the vote count but not what it does" in span


def test_label_count_is_templated_not_typed():
    """No literal tally may be baked into the label (cf. PR #300)."""
    span = _unrecognized_span()
    assert "yes_carried" in span, "the count must come from the row, not be typed"
    assert "ngettext" in span, "singular/plural must be handled, not hardcoded"
    # No bare "N validator(s)" literal.
    typed = re.search(r"\b\d+\s+validators?\b", span)
    assert not typed, f"typed validator count in the label: {typed.group(0)!r}"


def test_label_does_not_claim_a_newer_build():
    """Disproven on 2026-12-15 via the recorder's server_version column."""
    span = _unrecognized_span()
    lowered = span.lower()
    for banned in ("newer build", "newer version", "newer binary", "upgraded build"):
        assert banned not in lowered, (
            f"label claims {banned!r}, which the server_version check disproved: "
            "the yes-voters ran the same encoded version as the abstainers."
        )
