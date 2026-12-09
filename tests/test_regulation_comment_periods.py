"""The two CFTC comment windows on /regulation must describe themselves from
their own close dates, not from typed prose.

Why (2026-12-09): both lines read "is open for public comment until
<date>" as literal text. FR 2026-20888's window closes 2026-12-14, so from
2026-12-15 the page would have invited the public to comment on a
rulemaking that had stopped accepting comments, with nothing scheduled to
notice. The second notice (2026-24896, closing 2027-02-08) carried the same
defect on a longer fuse.

The fix computes the reader-visible lead from ``comments_close_on``. These
tests cover the boundary day, the flip, the constants against the Federal
Register's own values, the template wiring, and -- the part that actually
keeps it honest -- that app.py's real call site passes the helper's output
to the template, so the route cannot drift back to prose while these tests
still pass.

Pure: imports the helper module directly, plus text and AST reads of app.py
and the template. No DB, no network, no ``import app``.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

TEMPLATE_PATH = os.path.join(REPO, "templates", "regulation.html")
APP_PATH = os.path.join(REPO, "app.py")

from regulation_comment_periods import (  # noqa: E402
    CFTC_COMMENT_PERIODS,
    CLOSED_LEAD,
    OPEN_LEAD,
    UNPARSEABLE_LEAD,
    comment_period_phrase,
    regulation_comment_phrases,
)

TRANSACTIONS = "cftc-comment-close-2026-12-14"
CUSTOMER = "cftc-retail-protection-2026-12-08"


def _template():
    with open(TEMPLATE_PATH, encoding="utf-8") as fh:
        return fh.read()


# ------------------------------------------------- the constants

def test_close_dates_match_the_federal_register():
    """Read from the FR API's own comments_close_on field on 2026-12-09.

    If the agency extends a window these must be updated together with the
    data-expect markers; the sweep fetches the same API daily and fails
    first, which is the intended order of discovery.
    """
    assert CFTC_COMMENT_PERIODS == {
        TRANSACTIONS: "2026-12-14",
        CUSTOMER: "2027-02-08",
    }


def test_every_period_is_wired_into_the_template():
    """A constant nobody renders is dead code; a claim id the template asks
    for that the dict lacks is a KeyError on a live route."""
    body = _template()
    for cid in CFTC_COMMENT_PERIODS:
        assert f"comment_phrases['{cid}']" in body, (
            f"{cid} is in CFTC_COMMENT_PERIODS but the template never "
            "renders it"
        )
    for cid in re.findall(r"comment_phrases\['([^']+)'\]", body):
        assert cid in CFTC_COMMENT_PERIODS, (
            f"the template asks for comment_phrases[{cid!r}], which the "
            "helper does not define -- that is a KeyError on /regulation"
        )


def test_prose_and_sweep_marker_cannot_disagree():
    """Each claim's data-expect marker is its close date, so the date the
    sentence shows and the date the daily sweep verifies are the same
    value. A silent edit to one of them is what this catches."""
    body = _template()
    for cid, close_iso in CFTC_COMMENT_PERIODS.items():
        m = re.search(
            r'data-claim-id="' + re.escape(cid) + r'"[^>]*?data-expect="([^"]*)"',
            body,
        )
        assert m, f"no data-expect found for {cid}"
        assert m.group(1) == close_iso, (
            f"{cid} renders close date {close_iso} but its sweep marker is "
            f"{m.group(1)!r}"
        )


# ------------------------------------------------- the boundary

def test_window_is_open_well_before_the_close_date():
    p = comment_period_phrase("2026-12-14", today=date(2026, 12, 9))
    assert p["lead"] == OPEN_LEAD
    assert p["date"] == "2026-12-14"
    assert p["closed"] is False


def test_the_close_date_itself_still_reads_as_open():
    """A Federal Register window closes at the END of comments_close_on, so
    2026-12-14 is still a day on which a comment can be filed. Flipping to
    'closed' here would tell a reader not to file while they still can --
    the more damaging direction of the two."""
    p = comment_period_phrase("2026-12-14", today=date(2026, 12, 14))
    assert p["lead"] == OPEN_LEAD
    assert p["closed"] is False


def test_the_day_after_flips_to_closed():
    """The discriminating case: this is the day the old typed prose became
    false, and the only assertion here that the pre-change page fails."""
    p = comment_period_phrase("2026-12-14", today=date(2026, 12, 15))
    assert p["lead"] == CLOSED_LEAD
    assert p["date"] == "2026-12-14"
    assert p["closed"] is True


def test_long_after_close_is_still_closed_not_reopened():
    p = comment_period_phrase("2026-12-14", today=date(2027, 6, 1))
    assert p["lead"] == CLOSED_LEAD
    assert p["closed"] is True


def test_the_rendered_sentences_read_correctly_in_both_states():
    """The lead sits immediately before the bolded date, so each state has
    to be grammatical as '<lead> <date>'."""
    before = comment_period_phrase("2026-12-14", today=date(2026, 12, 14))
    after = comment_period_phrase("2026-12-14", today=date(2026, 12, 15))
    assert f"{before['lead']} {before['date']}" == (
        "open for public comment until 2026-12-14")
    assert f"{after['lead']} {after['date']}" == (
        "comment period closed on 2026-12-14")


def test_both_notices_on_the_day_after_the_first_closes():
    """On 2026-12-15 the two lines must disagree with each other: the
    transactions window has shut while the customer-protection one runs to
    2027-02-08. One shared flag would get this wrong."""
    phrases = regulation_comment_phrases(today=date(2026, 12, 15))
    assert phrases[TRANSACTIONS]["closed"] is True
    assert phrases[TRANSACTIONS]["lead"] == CLOSED_LEAD
    assert phrases[CUSTOMER]["closed"] is False
    assert phrases[CUSTOMER]["lead"] == OPEN_LEAD


def test_a_malformed_date_degrades_instead_of_raising():
    """This renders inside the /regulation status block; a bad constant must
    not become a render-killer."""
    p = comment_period_phrase("not-a-date", today=date(2026, 12, 9))
    assert p["lead"] == UNPARSEABLE_LEAD
    assert p["closed"] is False


# ------------------------------------------------- the real call site

def test_the_template_no_longer_types_the_status_as_prose():
    """The whole point. If the literal lead reappears next to a typed date,
    the time bomb is back even though the helper still exists."""
    body = _template()
    for cid, close_iso in CFTC_COMMENT_PERIODS.items():
        typed = f"open for public comment until <strong>{close_iso}</strong>"
        assert typed not in body, (
            f"templates/regulation.html types the comment status for {cid} "
            f"again ({typed!r}); it must render the computed lead instead"
        )


def test_app_passes_the_computed_phrases_to_the_template():
    """AST, not grep: proves the /regulation route itself hands
    regulation_comment_phrases() to render_template, so the helper cannot be
    left wired up to nothing.
    """
    with open(APP_PATH, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())

    fn = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.FunctionDef) and n.name == "regulation"),
        None,
    )
    assert fn is not None, "no regulation() view found in app.py"

    render = None
    for node in ast.walk(fn):
        if (isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "render_template"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "regulation.html"):
            render = node
            break
    assert render is not None, "regulation() does not render regulation.html"

    kw = {k.arg: k.value for k in render.keywords}
    assert "comment_phrases" in kw, (
        "render_template('regulation.html', ...) does not pass "
        "comment_phrases, so the template would raise on a live request"
    )
    value = kw["comment_phrases"]
    assert isinstance(value, ast.Call), (
        "comment_phrases should be the helper's return value, not a literal"
    )
    assert getattr(value.func, "id", None) == "regulation_comment_phrases", (
        "comment_phrases must come from regulation_comment_phrases(); got "
        f"{ast.dump(value.func)}"
    )


def test_app_imports_the_helper():
    with open(APP_PATH, encoding="utf-8") as fh:
        body = fh.read()
    assert (
        "from regulation_comment_periods import regulation_comment_phrases"
        in body
    )
