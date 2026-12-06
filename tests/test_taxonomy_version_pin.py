"""docs/registry/taxonomy_v1.md is load-bearing for the NIGHTLY SIGN.

Its location under docs/ does not advertise this, which is the hazard. The
signer reads it at signed_snapshot.py:712 and feeds the parsed version into
`registry_state`, which is one of the metrics hashed into the daily leaf
(signed_snapshot.py:780/822/836) and into the signed registry envelope
(signed_registry_snapshot.py:88/242).

Two distinct ways a documentation edit can hurt the chain:

  1. SHIFT the value -> the leaf hash changes for a reason unrelated to the
     ledger, and the anchored record shows a taxonomy bump that never
     happened.
  2. BREAK the parse -> _read_taxonomy_version is a strict-refuse path. A
     malformed `**Version:** X.Y.Z` line raises SystemExit and blocks signing
     entirely, so a careless doc edit can stop the nightly sign.

Motivating incident (2026-12-06): removing the owner's name from this doc
rewrote the parenthetical on the Version line itself --
`**Version:** 1.0.0 (draft, awaiting Charlie's approval before public)`
became `(draft, awaiting the curator's approval before public)`. The capture
group stops at the digits, so the value held at '1.0.0' and registry_state
came out byte-identical -- but that was verified, not assumed, and this test
makes it impossible to get wrong silently next time.

Hermetic: pure file read + regex. No database, no network.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import signed_snapshot as ss  # noqa: E402

EXPECTED_TAXONOMY_VERSION = "1.0.0"


def test_taxonomy_doc_parses_to_the_expected_version():
    """The pin. If the taxonomy genuinely bumps, this constant moves in the
    same commit as the doc -- deliberately, and visibly in review."""
    assert ss._read_taxonomy_version() == EXPECTED_TAXONOMY_VERSION


def test_the_version_line_is_present_and_well_formed():
    path = os.path.join(_REPO, "docs", "registry", "taxonomy_v1.md")
    src = open(path, encoding="utf-8").read()
    m = ss._TAXONOMY_VERSION_RE.search(src)
    assert m, (
        "no `**Version:** X.Y.Z` line in the taxonomy doc. "
        "_read_taxonomy_version strict-refuses on this and the nightly sign "
        "would STOP, not degrade."
    )
    assert m.group(1) == EXPECTED_TAXONOMY_VERSION


def test_prose_after_the_version_number_cannot_shift_the_parsed_value(tmp_path):
    """Editing the parenthetical must never move the hashed value.

    This is exactly what the 2026-12-06 owner-name removal did to this line.
    """
    for tail in (
        "(draft, awaiting Charlie's approval before public)",
        "(draft, awaiting the curator's approval before public)",
        "(approved 2026-09-07)",
        "",
    ):
        p = tmp_path / "tax.md"
        p.write_text(f"# Taxonomy\n\n**Version:** {EXPECTED_TAXONOMY_VERSION} {tail}\n",
                     encoding="utf-8")
        assert ss._read_taxonomy_version(str(p)) == EXPECTED_TAXONOMY_VERSION, tail


def test_a_malformed_version_line_refuses_rather_than_defaulting(tmp_path):
    """Strict-refuse is the correct behaviour: a silent 'unknown' would let a
    v2 taxonomy ship while the anchored record still claimed v1."""
    p = tmp_path / "tax.md"
    p.write_text("# Taxonomy\n\n**Version:** draft\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ss._read_taxonomy_version(str(p))


def test_a_missing_doc_refuses_rather_than_defaulting(tmp_path):
    with pytest.raises(SystemExit):
        ss._read_taxonomy_version(str(tmp_path / "does_not_exist.md"))
