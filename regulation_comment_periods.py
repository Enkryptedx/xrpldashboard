"""CFTC comment-period phrasing for /regulation, COMPUTED from the date.

Why this is its own module and not a helper inside app.py: the other
/regulation CI steps run with no DB, no network and no ``import app``, and
importing app.py to test one string would drag a Flask app and a database
URL into a pure text assertion. Keeping the composition here lets the test
call the SAME function the route calls, rather than re-implementing the
f-string in the test and locking a copy of it.

The defect this closes (2026-12-09): both CFTC lines on /regulation typed
their status as prose -- "is open for public comment until 2026-12-14" --
so the day after a window closed the page went on inviting comments on a
rulemaking that had stopped accepting them. FR 2026-20888 closes
2026-12-14, five days after this module was written, so the page was five
days from being wrong with nobody scheduled to notice.

Close dates are confirmed from the Federal Register API's own
``comments_close_on`` field, read 2026-12-09:

  2026-20888 -> 2026-12-14   (RIN 3038-AF80, published 2026-10-13)
  2026-24896 -> 2027-02-08   (RIN 3038-AF84, published 2026-12-08)

Those are also the ``data-expect`` markers on the two claims in
templates/regulation.html, so the daily claim sweep re-reads the same dates
from the FR API and fails if the agency moves one.
"""

from __future__ import annotations

from datetime import date, datetime

# claim id (as used in templates/regulation.html) -> comments_close_on
CFTC_COMMENT_PERIODS = {
    "cftc-comment-close-2026-12-14": "2026-12-14",
    "cftc-retail-protection-2026-12-08": "2027-02-08",
}

# Reader-visible leads. Each renders immediately before the bolded date, so
# every one of them has to read correctly as "<lead> <date>".
OPEN_LEAD = "open for public comment until"
CLOSED_LEAD = "comment period closed on"
UNPARSEABLE_LEAD = "with a comment period ending"


def comment_period_phrase(close_iso: str, today=None) -> dict:
    """Return ``{"lead", "date", "closed"}`` for one comment window.

    The close date itself still reads as OPEN: a Federal Register comment
    window closes at the END of its ``comments_close_on`` date, so a notice
    whose window closes 2026-12-14 is still accepting comments on
    2026-12-14. Only 2026-12-15 flips it to closed. Getting that boundary
    the other way would retire a live window a day early, which is the more
    damaging of the two errors -- it tells a reader not to file when they
    still can.

    An unparseable date degrades to a neutral phrasing that is true either
    way instead of raising. This renders inside the /regulation status
    block, and a malformed constant must not take the route down -- the
    same rule ``_visible_regulation_corrections`` follows.
    """
    try:
        close_d = datetime.strptime(close_iso, "%Y-%m-%d").date()
    except Exception:
        return {"lead": UNPARSEABLE_LEAD, "date": str(close_iso), "closed": False}
    today = today or date.today()
    if today > close_d:
        return {"lead": CLOSED_LEAD, "date": close_iso, "closed": True}
    return {"lead": OPEN_LEAD, "date": close_iso, "closed": False}


def regulation_comment_phrases(today=None) -> dict:
    """claim id -> phrase dict, for the /regulation template."""
    return {
        cid: comment_period_phrase(close_iso, today)
        for cid, close_iso in CFTC_COMMENT_PERIODS.items()
    }
