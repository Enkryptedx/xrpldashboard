"""/cold-storage must show finishable-but-unclaimed escrows as their own state.

2027-01-01: the page had exactly two escrow sections and an escrow could fall
between them. `db.read_upcoming_escrow_releases` filters `finish_after > now`,
so an escrow left "Upcoming releases" the instant it became finishable;
"Monthly release history" is built from OBSERVED EscrowFinish rows, which do
not exist until someone submits the finish. The hero's "unlocked but not yet
swept" figure counts SWEPT liquid balance, so it does not cover it either.

Net effect that morning: three escrows totalling 1,000,000,000 XRP became
releasable at 00:00 UTC and appeared in NO section of the page -- visible the
day before, invisible the day they actually became claimable.

These tests need no DB and no network: the label is a pure function, the
partition property is asserted against the two SQL predicates, and the
section is rendered through the real Jinja env with injected context.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import datetime  # noqa: E402

RIPPLE_EPOCH = 946684800


def _ripple(dt):
    return int(dt.timestamp()) - RIPPLE_EPOCH


# --------------------------------------------------------------------------
# Eastern-first label (the text Charlie approved verbatim)
# --------------------------------------------------------------------------

def test_label_matches_approved_text_exactly():
    from escrow_snapshot import releasable_since_label
    fa = _ripple(datetime.datetime(2027, 1, 1, 0, 0, tzinfo=datetime.timezone.utc))
    assert releasable_since_label(fa) == "7:00 PM ET Dec 31 (2027-01-01 00:00 UTC)"


def test_label_shows_both_clocks_across_the_month_boundary():
    """The whole point: 00:00 UTC Jan 1 is the previous EVENING in ET.

    An ET-only label would read as December and contradict the page; a
    UTC-only label would contradict the house Eastern-first rule. Both must
    appear.
    """
    from escrow_snapshot import releasable_since_label
    got = releasable_since_label(
        _ripple(datetime.datetime(2027, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)))
    assert "ET" in got and "UTC" in got
    assert "Dec 31" in got, "ET side must show the previous evening"
    assert "2027-01-01" in got, "UTC side must show the contract date"


def test_label_is_defensive_not_half_formed():
    from escrow_snapshot import releasable_since_label
    assert releasable_since_label(None) is None
    assert releasable_since_label("abc") is None


def test_label_handles_daylight_time():
    from escrow_snapshot import releasable_since_label
    got = releasable_since_label(
        _ripple(datetime.datetime(2027, 7, 4, 16, 0, tzinfo=datetime.timezone.utc)))
    assert got == "12:00 PM ET Jul 4 (2027-07-04 16:00 UTC)"


# --------------------------------------------------------------------------
# Partition property: exactly one section, never both, never neither
# --------------------------------------------------------------------------

def test_the_two_queries_partition_on_finish_after():
    """`> now` and `<= now` must stay strictly complementary.

    Asserted against source because the failure mode is somebody "tidying"
    one predicate to `>=`, which would show an escrow in BOTH sections, or to
    `<`, which would resurrect the blind spot at the exact boundary second.
    """
    src = open(os.path.join(HERE, "db.py"), encoding="utf-8").read()

    def _predicate(func_name):
        i = src.index(f"def {func_name}(")
        body = src[i:i + 3000]
        m = re.search(r"AND finish_after (<=|>=|<|>) %s", body)
        assert m, f"no finish_after predicate found in {func_name}"
        return m.group(1)

    upcoming = _predicate("read_upcoming_escrow_releases")
    releasable = _predicate("read_releasable_unclaimed_escrows")
    assert upcoming == ">", f"upcoming predicate drifted to {upcoming!r}"
    assert releasable == "<=", f"releasable predicate drifted to {releasable!r}"
    assert {upcoming, releasable} == {">", "<="}, (
        "the two sections must partition finish_after exactly: one `>` and one "
        f"`<=`, got {upcoming!r} and {releasable!r}"
    )


def test_releasable_orders_by_amount_desc_not_finish_after():
    """Two escrows sharing one account and one timestamp must read as
    distinct lines, so the list is amount-ordered (Charlie's choice 2)."""
    src = open(os.path.join(HERE, "db.py"), encoding="utf-8").read()
    i = src.index("def read_releasable_unclaimed_escrows(")
    body = src[i:i + 3000]
    assert "ORDER BY amount_drops DESC" in body


# --------------------------------------------------------------------------
# Rendered section
# --------------------------------------------------------------------------

def _render(escrows):
    import app as A
    tmpl = A.app.jinja_env.get_template("_cold_storage_releasable.html")
    with A.app.test_request_context("/cold-storage"):
        return tmpl.render(escrows=escrows)


def _row(amount_xrp, label, owner_name):
    return {"amount_xrp": amount_xrp, "releasable_since_label": label,
            "owner_name": owner_name, "owner_short": "rXXXX…YYYY", "owner": "rXXXX"}


def test_populated_section_renders_the_approved_lines():
    label = "7:00 PM ET Dec 31 (2027-01-01 00:00 UTC)"
    html = _render({
        "releasable_unclaimed": [
            _row(500_000_000, label, "Ripple Escrow #02"),
            _row(300_000_000, label, "Ripple Escrow #03"),
            _row(200_000_000, label, "Ripple Escrow #03"),
        ],
        "releasable_total_xrp": 1_000_000_000.0,
        "releasable_owner_count": 2,
        "snapshot_age_seconds": 180,
        "snapshot_ledger_index": 109_383_854,
    })
    assert "Releasable now — not yet claimed" in html
    assert "1,000,000,000 XRP" in html
    assert "across" in html and "3 escrows" in html and "2 accounts" in html
    assert "500,000,000 XRP" in html
    assert "300,000,000 XRP" in html
    assert "200,000,000 XRP" in html
    assert html.count(label) == 3
    assert "releasable since" in html
    assert "not yet claimed" in html
    assert "Ripple Escrow #02" in html
    assert 'data-releasable-unclaimed="3"' in html
    # gettext output is NOT HTML-escaped here: assert the literal em dash.
    assert "&mdash;" not in html


def test_empty_state_is_explicit_not_blank():
    html = _render({
        "releasable_unclaimed": [],
        "releasable_total_xrp": 0.0,
        "releasable_owner_count": 0,
        "snapshot_age_seconds": 60,
        "snapshot_ledger_index": 109_383_854,
    })
    assert "No cohort escrows are currently releasable but unclaimed." in html
    assert 'data-releasable-empty="1"' in html
    assert 'data-releasable-unclaimed="0"' in html
    assert "1,000,000,000" not in html


def test_singular_grammar_for_one_escrow():
    html = _render({
        "releasable_unclaimed": [_row(500_000_000, "x", "Ripple Escrow #02")],
        "releasable_total_xrp": 500_000_000.0,
        "releasable_owner_count": 1,
        "snapshot_age_seconds": 60,
        "snapshot_ledger_index": 1,
    })
    assert "1 escrow" in html and "1 escrows" not in html
    assert "1 account" in html and "1 accounts" not in html


def test_missing_label_degrades_without_dangling_separator():
    html = _render({
        "releasable_unclaimed": [_row(500_000_000, None, "Ripple Escrow #02")],
        "releasable_total_xrp": 500_000_000.0,
        "releasable_owner_count": 1,
        "snapshot_age_seconds": 60,
        "snapshot_ledger_index": 1,
    })
    assert "not yet claimed" in html
    assert "releasable since ," not in html
    assert "releasable since  ," not in html
