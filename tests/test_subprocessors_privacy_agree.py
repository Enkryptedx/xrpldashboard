"""/subprocessors and /privacy must not contradict each other about Neon.

2027-01-01 audit. Two pages described the SAME managed Postgres database in
opposite terms:

  templates/subprocessors.html:120  "... No PII; no per-visitor data."
  templates/privacy.html:143        "Stores public XRPL data and page_views,
                                     including a daily hashed visitor id."

Same vendor, same database, incompatible claims. An outside audit reported it
and I initially cleared it as a misquote, because I found the privacy wording
and assumed it was the only one -- the subprocessors denial was real and I had
not grepped for the reporter's exact string.

Resolved TOWARD the more-disclosing page. A privacy disclosure must never be
quietly downgraded to resolve an inconsistency, and privacy.html is the page a
regulator or a careful reader would hold us to.

No DB, no network.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SUBPROC = ("templates", "subprocessors.html")
PRIVACY = ("templates", "privacy.html")


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as fh:
        return fh.read()


def _read_no_comments(*parts):
    """Jinja {# #} comments stripped -- a 'this text must be gone' assertion
    will otherwise match the comment documenting its removal."""
    return re.sub(r"\{#.*?#\}", "", _read(*parts), flags=re.S)


# --------------------------------------------------------------------------
# The contradiction is gone
# --------------------------------------------------------------------------

def test_subprocessors_no_longer_denies_per_visitor_data():
    src = _read_no_comments(*SUBPROC)
    assert "no per-visitor data" not in src, (
        "subprocessors still denies per-visitor data while privacy.html "
        "discloses a daily hashed visitor id"
    )


def test_subprocessors_no_longer_claims_no_pii():
    """A daily hashed visitor id is pseudonymous and arguably personal data
    under GDPR; 'No PII' beside it is the least defensible claim on the page."""
    src = _read_no_comments(*SUBPROC)
    assert "No PII" not in src


def test_subprocessors_now_discloses_the_hashed_visitor_id():
    src = _read(*SUBPROC)
    assert "page_views including a daily hashed visitor id" in src


def test_approved_wording_verbatim():
    src = _read(*SUBPROC)
    assert ("Aggregated on-chain figures (whale events, pool rollups, "
            "snapshot metadata, MPT registry), plus page_views including a "
            "daily hashed visitor id. No accounts, no wallet keys, no raw "
            "IPs.") in src


# --------------------------------------------------------------------------
# Don't over-delete: the true negatives must survive
# --------------------------------------------------------------------------

def test_the_three_genuine_negatives_survive():
    """Dropping 'No PII' must not take the accurate disclaimers with it."""
    src = _read(*SUBPROC)
    for neg in ("No accounts", "no wallet keys", "no raw IPs"):
        assert neg in src, f"lost a true disclaimer: {neg!r}"


def test_the_data_categories_are_still_listed():
    src = _read(*SUBPROC)
    for cat in ("whale events", "pool rollups", "snapshot metadata",
                "MPT registry"):
        assert cat in src


# --------------------------------------------------------------------------
# The two pages must agree
# --------------------------------------------------------------------------

def test_both_pages_disclose_the_daily_hashed_visitor_id():
    """The property that matters: neither page may describe Neon's contents
    in a way the other contradicts."""
    sub = _read(*SUBPROC)
    priv = _read(*PRIVACY)
    assert "daily hashed visitor id" in sub
    assert "daily hashed visitor id" in priv


def test_neither_page_denies_what_the_other_discloses():
    for parts in (SUBPROC, PRIVACY):
        src = _read_no_comments(*parts)
        assert "no per-visitor data" not in src, (
            f"{parts[-1]} denies per-visitor data that the other page "
            "discloses"
        )


def test_privacy_neon_bullet_is_unchanged():
    """This PR changes subprocessors only. privacy.html was already correct
    and is the wording being aligned TO -- editing it would defeat the point."""
    priv = _read(*PRIVACY)
    assert ("managed Postgres database. Stores public XRPL data and "
            "page_views, including a daily hashed visitor id. No accounts, "
            "no wallet keys, and no raw IPs.") in priv
