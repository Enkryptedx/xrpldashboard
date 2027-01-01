"""The What's-new strip must show a DATE, derived from its own timestamp.

2027-01-01 audit. The homepage strip rendered "10:45 PM ET (03:45 UTC)" with
no date. It shows the most recent daily envelope, which is up to ~24h old, so
a reader at 9:17 PM ET saw a stamp 1.5h in the FUTURE and reported it as a
clock bug. It was not: the ledger index beside it was ~23.6h behind, matching
a day-old envelope exactly. The defect was a missing date qualifier on a
stale-by-design summary.

THE TRAP THIS FILE GUARDS. The obvious fix is to print envelope["date"]
alongside the time. That is WRONG. header.date is the envelope's UTC label:
for a run at 2027-01-01T03:45Z it reads "2027-01-01", while that instant is
10:45 PM ET on 2026-12-31. Pairing the UTC date with the ET time misstates it
by a full day -- and changes_walker always fires between 00:00 and 05:00 UTC,
so it would be wrong every single time. Charlie caught this before it shipped.

The date is therefore derived from the SAME timestamp as the time, so the two
cannot contradict. Same rule as the /cold-storage escrow labels.

No DB, no network -- the formatter is pure.
"""

import datetime as dt
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from changes_builder import _fmt_as_of_et_first  # noqa: E402


# --------------------------------------------------------------------------
# The approved format
# --------------------------------------------------------------------------

def test_live_envelope_renders_the_approved_format():
    """Charlie's worked example, the real 2027-01-01 envelope."""
    assert (_fmt_as_of_et_first("2027-01-01T03:45:02Z")
            == "Dec 31, 10:45 PM ET (2027-01-01 03:45 UTC)")


def test_both_clocks_carry_their_own_date():
    out = _fmt_as_of_et_first("2027-01-01T03:45:02Z")
    assert "Dec 31" in out, "ET side must carry the ET date"
    assert "2027-01-01" in out, "UTC side must carry the UTC date"


# --------------------------------------------------------------------------
# THE TRAP: the ET date must come from the timestamp, never envelope["date"]
# --------------------------------------------------------------------------

def test_et_date_is_the_et_day_not_the_utc_day():
    """The whole point. 03:45 UTC on Jan 1 is 10:45 PM ET on Dec 31.

    If this ever renders "Jan 1, 10:45 PM ET" the formatter has started
    trusting the UTC calendar day, which is wrong for every changes_walker
    run (it fires 00:00-05:00 UTC).
    """
    out = _fmt_as_of_et_first("2027-01-01T03:45:02Z")
    assert not out.startswith("Jan 1,"), (
        "ET date taken from the UTC day -- off by one, the exact bug Charlie "
        "caught before this shipped"
    )
    assert out.startswith("Dec 31,")


def test_midnight_utc_is_the_previous_et_evening():
    assert _fmt_as_of_et_first("2027-01-01T00:00:00Z").startswith(
        "Dec 31, 7:00 PM ET")


def test_same_day_when_utc_and_et_agree():
    """Not every run crosses the boundary -- a midday UTC stamp must keep its
    own day rather than always reaching backwards."""
    out = _fmt_as_of_et_first("2027-01-01T12:00:00Z")
    assert out == "Jan 1, 7:00 AM ET (2027-01-01 12:00 UTC)"


def test_et_date_matches_a_zone_conversion_of_the_same_instant():
    """Property check across a year, rather than trusting four examples.

    Guards against any reintroduction of month arithmetic: the rendered ET
    date must always equal zoneinfo's conversion of that exact instant.
    """
    import zoneinfo
    et_zone = zoneinfo.ZoneInfo("America/New_York")
    for month in range(1, 13):
        iso = f"2027-{month:02d}-01T03:45:00Z"
        utc = dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc)
        expected_day = utc.astimezone(et_zone)
        expected = f"{expected_day.strftime('%b')} {expected_day.strftime('%-d')}"
        out = _fmt_as_of_et_first(iso)
        assert out.startswith(expected + ","), (
            f"{iso}: rendered {out!r}, expected ET day {expected!r}"
        )


# --------------------------------------------------------------------------
# DST comes from the zone, not from month guessing
# --------------------------------------------------------------------------

def test_summer_stamp_uses_edt():
    assert (_fmt_as_of_et_first("2026-07-04T16:00:00Z")
            == "Jul 4, 12:00 PM ET (2026-07-04 16:00 UTC)")


def test_winter_and_summer_offsets_differ():
    """16:00 UTC is noon in July (EDT, -4) and 11am in January (EST, -5)."""
    jul = _fmt_as_of_et_first("2026-07-04T16:00:00Z")
    jan = _fmt_as_of_et_first("2027-01-04T16:00:00Z")
    assert "12:00 PM ET" in jul
    assert "11:00 AM ET" in jan


# --------------------------------------------------------------------------
# Degradation
# --------------------------------------------------------------------------

def test_missing_or_unparseable_returns_none():
    """The partial guards on truthiness, so None omits the clause rather than
    printing a half-formed stamp."""
    assert _fmt_as_of_et_first(None) is None
    assert _fmt_as_of_et_first("") is None
    assert _fmt_as_of_et_first("garbage") is None
    assert _fmt_as_of_et_first("2027-01-01") is None


# --------------------------------------------------------------------------
# as_of_utc is deliberately untouched (Charlie, 2027-01-01)
# --------------------------------------------------------------------------

def test_as_of_utc_still_comes_straight_from_the_envelope():
    """Only the human-facing as_of_display gains a date. The machine field
    stays the raw ISO stamp -- consumers parse it."""
    src = open(os.path.join(HERE, "changes_builder.py"), encoding="utf-8").read()
    assert src.count('"as_of_utc": envelope.get("generated_at_utc")') >= 2


def test_formatter_is_not_used_for_as_of_utc():
    src = open(os.path.join(HERE, "changes_builder.py"), encoding="utf-8").read()
    assert '"as_of_utc": _fmt_as_of_et_first' not in src


def test_display_field_still_wired_to_the_formatter():
    src = open(os.path.join(HERE, "changes_builder.py"), encoding="utf-8").read()
    assert ('"as_of_display": _fmt_as_of_et_first(envelope.get("generated_at_utc"))'
            in src)
