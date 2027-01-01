"""Publicly-served pages must not label themselves internal.

2027-01-01 audit. Two surfaces return HTTP 200 to anyone and are indexable,
while telling the reader they were not meant to be seen:

  templates/coverage_register.html  "coverage register - internal"
                                    "internal - pre-public soak"
  docs/registry/taxonomy_v1.md      "1.0.0 (draft, awaiting the curator's
                                     approval before public)"

Neither was a leak -- both are deliberately public. The labels were simply
left over from before launch, and "awaiting approval before public" on a page
that IS public reads as either a mistake or a confession. Charlie's wording
("public draft") keeps the honesty about maturity without the implication.

Source-level tests: no DB, no network, no render.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

COVERAGE = ("templates", "coverage_register.html")
TAXONOMY = ("docs", "registry", "taxonomy_v1.md")


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Template source with Jinja {# #} comments stripped.

    The comment documenting a removal quotes the removed string, so a
    "this text must be gone" assertion will match its own explanation.
    Learned the hard way in tests/test_counts_from_data.py.
    """
    return re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)


# --------------------------------------------------------------------------
# The approved replacements, verbatim
# --------------------------------------------------------------------------

def test_coverage_title_is_the_approved_text():
    src = _read(*COVERAGE)
    assert "<title>coverage register · public draft · xrpldashboard</title>" in src


def test_coverage_body_badge_is_the_approved_text():
    src = _read(*COVERAGE)
    assert "public draft · actively maintained" in src


def test_taxonomy_version_line_is_the_approved_text():
    src = _read(*TAXONOMY)
    assert ("**Version:** 1.0.0 (public draft — published for review; "
            "categories may still be revised)") in src


# --------------------------------------------------------------------------
# The old labels must be gone
# --------------------------------------------------------------------------

def test_coverage_no_longer_calls_itself_internal():
    src = _read_no_comments(*COVERAGE)
    assert "coverage register · internal" not in src
    assert "internal · pre-public soak" not in src


def test_taxonomy_no_longer_awaits_approval_before_public():
    src = _read(*TAXONOMY)
    assert "awaiting the curator's approval before public" not in src
    assert "(draft, awaiting" not in src


def test_no_pre_public_marker_survives_on_coverage():
    """Catches a reworded variant sneaking back in."""
    src = _read_no_comments(*COVERAGE).lower()
    assert "pre-public" not in src
    assert "soak" not in src


# --------------------------------------------------------------------------
# Don't over-delete: the page must still say it is a draft
# --------------------------------------------------------------------------

def test_coverage_still_discloses_draft_status():
    """The point was to stop implying a leak, NOT to claim the register is
    finished. Both surfaces must still read as a draft."""
    src = _read(*COVERAGE).lower()
    assert "public draft" in src


def test_taxonomy_still_discloses_draft_status_and_revisability():
    src = _read(*TAXONOMY).lower()
    assert "public draft" in src
    assert "may still be revised" in src


def test_taxonomy_version_number_unchanged():
    """Relabelling is not a version bump."""
    src = _read(*TAXONOMY)
    assert "**Version:** 1.0.0" in src
