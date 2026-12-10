"""Site-wide 7-day window for reader-facing correction notes.

Charlie ruling 2026-12-10, generalising the /regulation mechanism added
2026-12-08: EVERY "Correction"/"Corrected" note on ANY page shows for
CORRECTION_WINDOW_DAYS after its own date and is then hidden. The permanent
record lives in git history (and, for DB-sourced notes, in the row itself) --
never on the page forever.

Why: a correction block on /amendments was 76 days old and still rendering in
amber, which reads as a current erratum about today's numbers. A window means
nobody has to remember to remove one.

TWO ENTRY POINTS, because the site has two shapes of correction note:

  visible_corrections(entries)  -- curated lists like REGULATION_CORRECTIONS,
                                   where the date is a separate field.
  visible_note_text(text)       -- free-text notes stored WITHOUT a date
                                   field (e.g. the DB column
                                   amendment_majority_history.correction_note).
                                   The date must appear IN the text as an ISO
                                   date, because that string is the only
                                   machine-readable date we have.

FAIL-CLOSED, on purpose. A note whose date is missing, malformed, or absent
from its own text is HIDDEN, not shown. The rule is "visible for 7 days after
its date"; with no establishable date there is no 7-day claim to make, so
showing it forever is the one outcome the rule exists to prevent. This is what
retires the two 2026-09-25 "Corrected Sep 25:" rows on /amendments and its
permalink WITHOUT deleting the data (Charlie, 2026-12-10) -- their text says
"Sep 25" with no year, so no ISO date parses and they drop off the page while
the DB rows stay exactly as written.

Consequence for whoever writes the NEXT note: put an ISO date in the text
("Correction 2026-12-10: ...") or it will never display. That is deliberate --
an undated correction is unmaintainable.

Future-dated entries are withheld too, so a typo cannot pin a correction on
the page forever.
"""

import re
from datetime import date, datetime

CORRECTION_WINDOW_DAYS = 7

# An ISO date anywhere in the note text. Anchored to digit boundaries so
# "2026-12-108" or a ledger index cannot masquerade as a date.
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")


def _parse(value):
    """ISO date string -> date, or None. Never raises."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except Exception:
        return None


def is_within_window(value, today=None, window_days=CORRECTION_WINDOW_DAYS):
    """True when `value` is a date within [today - window_days, today].

    Unparseable/None -> False (hidden). Future -> False (withheld).
    """
    d = _parse(value)
    if d is None:
        return False
    today = today or date.today()
    age = (today - d).days
    return 0 <= age <= window_days


def visible_corrections(entries, today=None,
                        window_days=CORRECTION_WINDOW_DAYS):
    """Filter a curated list of {"date": "YYYY-MM-DD", "text": ...} entries.

    Skips malformed entries rather than raising -- one bad entry must not take
    a whole route down.
    """
    out = []
    for c in entries or []:
        try:
            if is_within_window(c.get("date"), today, window_days):
                out.append(c)
        except Exception:
            continue
    return out


def extract_note_date(text):
    """The FIRST ISO date appearing in a free-text note, or None."""
    if not isinstance(text, str):
        return None
    m = _ISO_DATE_RE.search(text)
    return _parse(m.group(1)) if m else None


def visible_note_text(text, today=None, window_days=CORRECTION_WINDOW_DAYS):
    """A free-text correction note, or None once it is out of the window.

    Returns the text UNCHANGED when visible, so callers can drop this in front
    of an existing field without reformatting it.
    """
    if not text:
        return None
    d = extract_note_date(text)
    if d is None:
        return None
    return text if is_within_window(d, today, window_days) else None
