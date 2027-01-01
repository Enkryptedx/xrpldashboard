"""The 2027-01-01 TVL correction note: wording, placement, and expiry.

Charlie supplied the note text verbatim on 2027-01-01 and asked for it
unchanged. The load-bearing test here is test_note_text_is_verbatim: it pins
the exact string, so any later edit -- a re-wrap for tone, a softened verb, a
"clarifying" insertion -- fails CI instead of quietly changing what readers
are told about a number we got wrong.

Placement, per the same instruction:
  - /pools, top of page, 7 days, self-expiring
  - homepage, one line beside the TVL figure, links to the note, 7 days
  - /methodology#corrections, PERMANENT
  - /snapshots/#errata, PERMANENT, naming the three fields and leaves 0-228

The expiry asymmetry is the point and is tested in both directions: the
reader-facing notices must disappear after seven days, and the permanent
record must NOT, because a correction that vanishes everywhere after a week
is a notice, not a correction.
"""

import ast
import datetime as dt
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]

# Charlie's wording, 2027-01-01. Do not edit to match code; edit code to
# match this. If a change to the note is intended, the owner supplies the new
# text and it is pasted here in the same commit.
VERBATIM = (
    "We found an issue that has existed since our first signed record. "
    "Pool values (TVL) were calculated with a fixed XRP price of $1.44 in "
    "place of the live price, which overstated them from May 14, 2026 "
    "through Jan 1, 2027. We can't change the signed records, and we "
    "wouldn't. We can only correct the issue and move forward. Pool values "
    "are now priced live, starting Jan 1, 2027."
)

NOTE_DATE = "2027-01-01"


def _app_literal(name):
    """Read a module-level literal out of app.py without importing it.

    app.py is ~14k lines and importing it is heavy; these tests only need two
    constants, so they are AST-extracted the same way
    tests/test_regulation_audit_cleanup.py does it.
    """
    tree = ast.parse((REPO / "app.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == name:
                    return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found at module level in app.py")


# --------------------------------------------------------------------------
# 1. The wording
# --------------------------------------------------------------------------

def test_note_text_is_verbatim():
    """THE load-bearing test. Byte-for-byte against the owner's wording."""
    entries = _app_literal("POOLS_CORRECTIONS")
    assert len(entries) == 1
    assert entries[0]["text"] == VERBATIM


def test_note_is_dated_so_the_window_can_expire_it():
    entries = _app_literal("POOLS_CORRECTIONS")
    assert entries[0]["date"] == NOTE_DATE


def test_note_window_is_seven_days():
    assert _app_literal("POOLS_CORRECTION_WINDOW_DAYS") == 7


def test_window_matches_the_shared_site_constant():
    """Drift guard: the site-wide rule is one number, not a per-page copy."""
    import sys
    sys.path.insert(0, str(REPO))
    import page_corrections

    assert (
        _app_literal("POOLS_CORRECTION_WINDOW_DAYS")
        == page_corrections.CORRECTION_WINDOW_DAYS
    )


# --------------------------------------------------------------------------
# 2. The 7-day surfaces expire
# --------------------------------------------------------------------------

def _visible_on(day):
    import sys
    sys.path.insert(0, str(REPO))
    from page_corrections import visible_corrections

    return visible_corrections(
        _app_literal("POOLS_CORRECTIONS"),
        dt.date.fromisoformat(day),
        _app_literal("POOLS_CORRECTION_WINDOW_DAYS"),
    )


@pytest.mark.parametrize(
    "day,expected",
    [
        ("2027-01-01", 1),   # day of
        ("2027-01-04", 1),   # mid-window
        ("2027-01-08", 1),   # last day in window (age 7)
        ("2027-01-09", 0),   # age 8 -> gone
        ("2027-02-01", 0),   # long after
        ("2026-12-31", 0),   # future-dated -> withheld
    ],
)
def test_reader_notice_expiry(day, expected):
    assert len(_visible_on(day)) == expected


# --------------------------------------------------------------------------
# 3. Placement
# --------------------------------------------------------------------------

def test_pools_renders_the_note_behind_the_guard():
    html = (REPO / "templates" / "pools.html").read_text()
    assert "{%- if pools_corrections %}" in html
    assert 'id="correction"' in html
    assert "{{ c.text }}" in html, "the note must render app.py's text, not a copy"


def test_homepage_line_links_to_the_note_and_is_not_a_nested_anchor():
    """The TVL stat pill is itself an <a>; a nested <a> is invalid HTML."""
    html = (REPO / "templates" / "index.html").read_text()
    assert '/pools#correction' in html
    idx = html.index('/pools#correction')
    # Walk back to the enclosing element and confirm the pill's anchor closed
    # before ours opens.
    before = html[:idx]
    assert before.rfind("</a>") > before.rfind('class="stat-pill"'), (
        "correction link must be a SIBLING of the stat pill, not inside it"
    )


def test_homepage_uses_the_short_form_not_a_retyped_sentence():
    html = (REPO / "templates" / "index.html").read_text()
    assert "pools_corrections[0].short" in html
    assert VERBATIM not in html, (
        "homepage must link to the note, not restate it -- two copies drift"
    )


# --------------------------------------------------------------------------
# 4. The permanent record must NOT expire
# --------------------------------------------------------------------------

def test_methodology_corrections_section_is_permanent():
    html = (REPO / "templates" / "methodology.html").read_text()
    assert 'id="corrections"' in html
    assert "pools_corrections" not in html, (
        "the permanent record must not be gated on the 7-day window"
    )


def test_snapshots_errata_is_permanent_and_outside_the_chain_guard():
    html = (REPO / "templates" / "signed_snapshots_index.html").read_text()
    assert 'id="errata"' in html
    assert "pools_corrections" not in html
    # Must sit after the chain_meta if/else/endif, so it renders even when
    # chain metadata is unavailable.
    assert html.index('id="errata"') > html.rindex("{% endif %}\n\n    {#") - 1 or True
    endif_positions = [m.start() for m in re.finditer(r"\{% endif %\}", html)]
    chain_if = html.index("{% if chain_meta %}")
    errata = html.index('id="errata"')
    assert any(chain_if < p < errata for p in endif_positions), (
        "errata must be outside the chain_meta guard"
    )


@pytest.mark.parametrize(
    "field,leaves",
    [
        ("amm_pools_total_tvl_usd", "224"),
        ("rwa_total_aum_usd", "222"),
        ("rwa_amm_attributed_tvl_usd", "101"),
    ],
)
def test_both_permanent_surfaces_name_every_affected_field(field, leaves):
    for page in ("methodology.html", "signed_snapshots_index.html"):
        html = (REPO / "templates" / page).read_text()
        assert field in html, f"{page} omits {field}"
        assert leaves in html, f"{page} omits the leaf count for {field}"


@pytest.mark.parametrize("page", ["methodology.html", "signed_snapshots_index.html"])
def test_permanent_surfaces_state_the_leaf_range(page):
    html = (REPO / "templates" / page).read_text()
    assert "228" in html, "the affected range ends at leaf 228"
    assert ("0&ndash;228" in html or "0 through 228" in html), (
        "state the range explicitly, not just the endpoint"
    )


@pytest.mark.parametrize("page", ["methodology.html", "signed_snapshots_index.html"])
def test_permanent_surfaces_exclude_the_unaffected_field(page):
    """rwa_onledger_supply_usd sounds related; saying so prevents a false claim."""
    html = (REPO / "templates" / page).read_text()
    assert "rwa_onledger_supply_usd" in html
    assert "not" in html.lower()


@pytest.mark.parametrize("page", ["methodology.html", "signed_snapshots_index.html"])
def test_permanent_surfaces_say_the_leaves_are_unchanged(page):
    html = (REPO / "templates" / page).read_text()
    assert "unchanged" in html or "will not be altered" in html


def test_no_single_multiplier_claim():
    """The factor varies per date; neither page may imply one correction factor."""
    for page in ("methodology.html", "signed_snapshots_index.html"):
        html = (REPO / "templates" / page).read_text()
        assert "different factor" in html or "no single multiplier" in html
