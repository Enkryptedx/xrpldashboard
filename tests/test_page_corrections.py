"""Site-wide 7-day correction window (Charlie 2026-12-10).

Guards the shared helper AND its wiring. Pure: imports page_corrections
(no DB, no network, no `import app` -- which makes live RPC calls at import
on this codebase) plus text assertions on app.py / amendments_permalink.py /
templates/amendments.html.
"""

import ast
import os
import re
import sys
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import page_corrections as pc  # noqa: E402

APP_PY = os.path.join(ROOT, "app.py")
PERMALINK_PY = os.path.join(ROOT, "amendments_permalink.py")
AMENDMENTS_HTML = os.path.join(ROOT, "templates", "amendments.html")

# The two real notes in amendment_majority_history as of 2026-12-10. Pinned
# verbatim because they are the exact rows this change has to retire.
REAL_DB_NOTES = [
    ("Corrected Sep 25: an earlier version of this row used the moment we "
     "polled the ledger, not the ledger's own flag point. Fixed to the flag "
     "ledger where the majority actually re-formed. The reach time itself "
     "was always right."),
    ("Corrected Sep 25: an earlier version used the moment we detected the "
     "loss, not the ledger's own flag point. Majority state only changes at "
     "a flag ledger, so it was fixed to that point. Verified on-ledger."),
]


def _src(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ── the window itself ────────────────────────────────────────────────────
def test_window_is_seven_days():
    assert pc.CORRECTION_WINDOW_DAYS == 7


def test_today_and_inside_window_are_visible():
    today = date(2026, 12, 10)
    assert pc.is_within_window("2026-12-10", today)
    assert pc.is_within_window("2026-12-08", today)


def test_boundary_day_seven_visible_day_eight_hidden():
    """Off-by-one is the whole risk in a windowed rule, so pin both sides."""
    today = date(2026, 12, 10)
    assert pc.is_within_window(str(today - timedelta(days=7)), today)
    assert not pc.is_within_window(str(today - timedelta(days=8)), today)


def test_future_dates_are_withheld():
    """A typo must not pin a correction on the page forever."""
    today = date(2026, 12, 10)
    assert not pc.is_within_window("2026-12-11", today)
    assert not pc.is_within_window("2099-01-01", today)


def test_missing_or_malformed_dates_are_hidden_not_shown():
    """Fail-CLOSED. With no establishable date there is no 7-day claim."""
    today = date(2026, 12, 10)
    for bad in (None, "", "not-a-date", "2026-13-45", "Sep 25", 17, {}, []):
        assert not pc.is_within_window(bad, today), bad


# ── curated lists (the /regulation shape) ────────────────────────────────
def test_visible_corrections_filters_by_date():
    today = date(2026, 12, 10)
    entries = [
        {"date": "2026-12-08", "text": "fresh"},
        {"date": "2026-09-25", "text": "stale"},
        {"date": "2026-12-25", "text": "future"},
    ]
    got = [c["text"] for c in pc.visible_corrections(entries, today)]
    assert got == ["fresh"]


def test_one_malformed_entry_does_not_take_the_route_down():
    today = date(2026, 12, 10)
    entries = [
        {"date": "not-a-date", "text": "bad"},
        {"nodate": True},
        {"date": "2026-12-09", "text": "good"},
    ]
    got = [c.get("text") for c in pc.visible_corrections(entries, today)]
    assert got == ["good"]


def test_empty_and_none_lists_are_safe():
    assert pc.visible_corrections(None) == []
    assert pc.visible_corrections([]) == []


# ── free-text notes (the DB-column shape) ────────────────────────────────
def test_dated_note_text_visible_then_expires():
    today = date(2026, 12, 10)
    note = "Correction 2026-12-09: the number above was off by one."
    assert pc.visible_note_text(note, today) == note, "fresh note must show"
    assert pc.visible_note_text(note, date(2026, 12, 20)) is None


def test_visible_note_returns_text_unchanged():
    """Callers drop this in front of an existing field; no reformatting."""
    today = date(2026, 12, 10)
    note = "Correction 2026-12-10: exact  spacing   preserved."
    assert pc.visible_note_text(note, today) == note


def test_the_two_real_sep_25_db_notes_are_hidden():
    """THE case this change exists for: both say "Sep 25" with no year, so
    no ISO date parses and they stop rendering -- while the DB rows are
    never modified."""
    for note in REAL_DB_NOTES:
        assert pc.extract_note_date(note) is None
        assert pc.visible_note_text(note, date(2026, 12, 10)) is None
        # Still hidden the day after they were written -- not a date bug,
        # they are simply undated.
        assert pc.visible_note_text(note, date(2026, 9, 26)) is None


def test_undated_note_is_hidden_so_the_next_author_must_date_it():
    today = date(2026, 12, 10)
    assert pc.visible_note_text("Corrected: we fixed a thing.", today) is None
    assert pc.visible_note_text("", today) is None
    assert pc.visible_note_text(None, today) is None


def test_iso_date_extraction_is_digit_bounded():
    """A ledger index or a longer digit run must not read as a date."""
    assert pc.extract_note_date("Correction 2026-12-10: x") == date(2026, 12, 10)
    assert pc.extract_note_date("ledger 12026-12-100 moved") is None


# ── wiring: the helper is actually CALLED on every rendering surface ─────
def test_regulation_delegates_to_the_shared_helper():
    src = _src(APP_PY)
    assert "from page_corrections import" in src
    assert "visible_corrections(REGULATION_CORRECTIONS, today," in src, (
        "/regulation must go through the shared helper, not a private copy"
    )


def test_regulation_window_matches_the_shared_constant():
    """app.py keeps a LITERAL 7 because test_regulation_audit_cleanup.py
    AST-extracts that assignment and exec's it in a bare namespace, where an
    imported name cannot resolve. This is the guard that stops the literal
    drifting away from the shared constant -- read from source, no import app.
    """
    src = _src(APP_PY)
    m = re.search(r"^REGULATION_CORRECTION_WINDOW_DAYS = (\d+)$",
                  src, re.M)
    assert m, "REGULATION_CORRECTION_WINDOW_DAYS must stay a module-level literal"
    assert int(m.group(1)) == pc.CORRECTION_WINDOW_DAYS, (
        "/regulation's window drifted from the site-wide constant"
    )


def test_regulation_helper_import_is_function_local():
    """The audit test exec's this function out of an AST subset, so a
    module-level import would be out of scope and NameError at call time --
    which is exactly how four of its guards broke during this refactor.
    """
    tree = ast.parse(_src(APP_PY))
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef)
               and n.name == "_visible_regulation_corrections"), None)
    assert fn is not None, "helper disappeared from app.py"
    imports = [n for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)]
    assert any(n.module == "page_corrections" for n in imports), (
        "the page_corrections import must live INSIDE the function"
    )


def test_regulation_no_longer_carries_its_own_window_arithmetic():
    """The duplicated filter loop is gone, not merely bypassed."""
    src = _src(APP_PY)
    assert "age <= REGULATION_CORRECTION_WINDOW_DAYS" not in src


def test_amendments_route_windows_the_db_note():
    src = _src(APP_PY)
    assert 'visible_note_text(r[12])' in src, (
        "/amendments renders amendment_majority_history.correction_note; "
        "it must pass through the window"
    )
    assert '"correction_note": r[12],' not in src, "raw note still rendered"


def test_permalink_windows_the_db_note_on_every_event_kind():
    """Three event kinds render the same column; all three need the gate, or
    a note hidden on /amendments is still live on the permalink."""
    src = _src(PERMALINK_PY)
    assert "from page_corrections import visible_note_text" in src
    gated = src.count('visible_note_text(r.get("correction_note"))')
    assert gated == 3, f"expected 3 gated sites, found {gated}"
    assert '"correction_note": r.get("correction_note"),' not in src


# ── /amendments copy: block removed, rule kept as a plain sentence ───────
def test_sep_25_top_block_is_gone():
    html = _src(AMENDMENTS_HTML)
    assert "Correction 2026-09-25:" not in html
    assert "maj-correction" in html, (
        "the row-level note markup stays -- those notes are hidden by the "
        "WINDOW, not by deleting the template"
    )


def test_majority_rule_sentence_is_present_and_templated():
    html = _src(AMENDMENTS_HTML)
    assert "A majority needs more than 80 percent of the validators heard" in html
    # The numbers must come from roll_call, never typed.
    assert "roll_call.needed_heard" in html
    assert "roll_call.seen" in html


def test_rule_sentence_has_the_number_free_fallback():
    html = _src(AMENDMENTS_HTML)
    assert ("A majority needs more than 80 percent of the validators heard, "
            "not exactly 80 percent.") in html, (
        "without the fallback an absent roll_call would print a bare dash "
        "or a stale denominator"
    )


def test_rule_sentence_hardcodes_no_validator_count():
    """A typed "29 of 35" is the time-bomb this sentence replaced."""
    html = _src(AMENDMENTS_HTML)
    start = html.index("A majority needs more than 80 percent")
    region = html[start - 400:start + 700]
    assert not re.search(r"\b29 of 35\b", region)
    assert not re.search(r"\b28 of 35\b", region)


def test_no_percent_interpolation_inside_gettext_for_the_new_sentence():
    """A stray % inside _() is a render-killer on this codebase."""
    html = _src(AMENDMENTS_HTML)
    start = html.index("A majority needs more than 80 percent")
    region = html[start:start + 400]
    assert "%(" not in region


def test_helper_module_parses():
    ast.parse(_src(os.path.join(ROOT, "page_corrections.py")))
