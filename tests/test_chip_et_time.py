"""Price chip: Eastern 12-hour clock (2026-12-03).

The chip used to read "· as of 14:34 UTC". It now reads
"· as of 9:34 AM ET", and its hover opens with
"measured 9:34:39 AM ET (14:34:39 UTC)" before the source line.

Asserts against app.chip_time_strings -- the real call site the context
processor uses -- not a copy of the f-string. The render tests inject
context explicitly so they need no DB: in CI the context processor hits
its fail-closed branch and would exercise the UNAVAILABLE chip instead.

Pins, each one a mistake that survives a green run otherwise:
  * the stamp derives from fetched_at (when the price was SAMPLED), never
    now(), so the chip cannot claim a freshness it does not have;
  * America/New_York, so the DST transition is handled -- a fixed offset
    is wrong twice a year, and _NODE_TZ (Indianapolis) is the wrong zone;
  * no leading zero on the hour, and midnight/noon map to 12, not 0;
  * the partial emits BOTH xrp-price-chip and xrp-chip (the latter is
    still keyed on by app.py::_static_unavailable_chip and by
    test_price_chip_render.py::_hovers);
  * the XRPCHIP markers survive, because app.py regex-replaces that
    region in a cached body.
"""
from __future__ import annotations

import importlib.util
import os
import re

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _app():
    spec = importlib.util.spec_from_file_location(
        "app_under_test", os.path.join(REPO, "app.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


A = _app()


# ───────────────────────── the pure formatter ─────────────────────────

def test_chip_stamp_is_12_hour_with_no_leading_zero():
    # 2026-12-03 14:34:39Z -> EST (UTC-5) -> 9:34:39 AM
    hhmm, measured = A.chip_time_strings(1796308479)
    assert hhmm == "9:34 AM"
    assert measured == "measured 9:34:39 AM ET (14:34:39 UTC)"
    assert not hhmm.startswith("0"), "no leading zero on the hour"


def test_afternoon_is_pm():
    # 2026-12-03 20:50:14Z -> EST -> 3:50:14 PM
    hhmm, measured = A.chip_time_strings(1796331014)
    assert hhmm == "3:50 PM"
    assert measured == "measured 3:50:14 PM ET (20:50:14 UTC)"


def test_dst_is_handled_by_the_zone_not_a_fixed_offset():
    """THE PIN: the same call must shift by an hour across the DST boundary.

    A hardcoded -0500 (or -0400) is wrong for half the year, and
    _NODE_TZ=America/Indiana/Indianapolis does not always share Eastern's
    offset either.
    """
    # 2026-01-15 17:00:00Z -> EST (UTC-5) -> 12:00 PM
    jan, _ = A.chip_time_strings(1768496400)
    # 2026-06-15 17:00:00Z -> EDT (UTC-4) ->  1:00 PM
    jun, _ = A.chip_time_strings(1781542800)
    assert jan == "12:00 PM"
    assert jun == "1:00 PM"
    assert jan != jun, "same UTC wall time must differ across DST"


@pytest.mark.parametrize("ts,expect", [
    (1796274000, "12:00 AM"),   # 2026-12-03 05:00:00Z -> midnight ET
    (1796317200, "12:00 PM"),   # 2026-12-03 17:00:00Z -> noon ET
])
def test_midnight_and_noon_are_12_not_0(ts, expect):
    hhmm, _ = A.chip_time_strings(ts)
    assert hhmm == expect


@pytest.mark.parametrize("bad", [None, 0, "", "not-a-number", float("nan")])
def test_unusable_stamp_yields_no_strings(bad):
    """So the template's {% if %} keeps the marker off entirely."""
    assert A.chip_time_strings(bad) == (None, None)


def test_measured_line_shape():
    _, measured = A.chip_time_strings(1796331014)
    assert re.fullmatch(
        r"measured \d{1,2}:\d{2}:\d{2} (?:AM|PM) ET \(\d{2}:\d{2}:\d{2} UTC\)",
        measured), measured


def test_stamp_comes_from_fetched_at_not_now():
    """Two different fetched_at values must give two different stamps."""
    a, _ = A.chip_time_strings(1796308479)
    b, _ = A.chip_time_strings(1796331014)
    assert a != b


# ───────────────────────── the rendered chip ─────────────────────────

CTX = dict(
    live_xrp_usd=0.9575,
    live_xrp_usd_fetched_et_hhmm="3:50 PM",
    live_xrp_usd_chip_title=(
        "measured 3:50:14 PM ET (20:50:14 UTC)\nderived from the pool"),
)


def _render(variant):
    with A.app.test_request_context("/"):
        return A.render_template("_xrp_chip.html", chip_variant=variant, **CTX)


def test_chip_says_as_of_et_not_utc():
    html = _render("desktop")
    assert "· as of 3:50 PM ET" in html
    assert "UTC</span>" not in html, "the chip line must not print UTC"
    assert "XRP $0.9575" in html


def test_hover_opens_with_the_measured_line_then_the_source_line():
    html = _render("desktop")
    title = re.search(r'title="([^"]*)"', html, re.S).group(1)
    assert title.startswith("measured 3:50:14 PM ET (20:50:14 UTC)")
    assert title.splitlines()[-1] == "derived from the pool"


@pytest.mark.parametrize("variant,expect", [
    ("desktop", "xrp-price-chip xrp-chip"),
    ("wallet", "xrp-price-chip xrp-chip xrp-chip-wallet"),
])
def test_both_classes_are_emitted(variant, expect):
    """xrp-chip must stay: _static_unavailable_chip and _hovers key on it."""
    assert f'class="{expect}"' in _render(variant)


@pytest.mark.parametrize("variant", ["desktop", "wallet", "mobile"])
def test_xrpchip_markers_survive(variant):
    html = _render(variant)
    assert f"<!--XRPCHIP:{variant}-->" in html
    assert f"<!--/XRPCHIP:{variant}-->" in html


@pytest.mark.parametrize("variant", ["desktop", "wallet", "mobile"])
def test_nothing_renders_between_marker_and_element(variant):
    """app.py replaces that region with a regex, not a parser.

    Asserted on RENDERED output, not template source. The source DOES carry
    a Jinja {#- -#} comment between the marker and the tag, and that is
    fine -- comments render to nothing. A source-level scan fails here while
    the regex it protects works perfectly, which is the wrong signal.
    """
    html = _render(variant).strip()
    marker = f"<!--XRPCHIP:{variant}-->"
    between = html.split(marker, 1)[1].split("<", 1)[0]
    assert between.strip() == "", repr(between)
    assert "{%" not in html and "{{" not in html, "unrendered Jinja leaked"


# ───────────────── CSS consolidation + the API contract ─────────────────

def test_base_styles_live_in_one_shared_stylesheet():
    css = open(os.path.join(REPO, "static/xrp-chip.css"), encoding="utf-8").read()
    assert ".xrp-price-chip {" in css
    assert ".xrp-price-chip.xrp-chip-wallet {" in css
    head = open(os.path.join(REPO, "templates/_vibes_head.html"),
                encoding="utf-8").read()
    assert "xrp-chip.css" in head, "shared sheet must be linked once"


def test_wallet_no_longer_declares_the_pill():
    wallet = open(os.path.join(REPO, "templates/wallet.html"),
                  encoding="utf-8").read()
    assert not re.search(r"^\s*\.xrp-chip-wallet[^{]*\{", wallet, re.M)


def test_nav_keeps_only_placement():
    nav = open(os.path.join(REPO, "templates/_nav.html"), encoding="utf-8").read()
    block = re.search(r"\.nav \.xrp-chip \{([^}]*)\}", nav).group(1)
    for appearance in ("background:", "border:", "border-radius:",
                       "font-family:", "color:"):
        assert appearance not in block, f"{appearance} belongs in the sheet"
    assert "padding:" in block and "font-size:" in block


def test_index_constellation_rules_are_untouched():
    """A different component that shares the class name. Out of scope."""
    idx = open(os.path.join(REPO, "templates/index.html"), encoding="utf-8").read()
    assert ".xrp-chip .dot {" in idx
    assert ".xrp-chip-qual {" in idx
    assert ".xrp-price-chip" not in idx


def test_api_xrp_usd_still_publishes_as_of_in_iso_utc():
    src = open(os.path.join(REPO, "app.py"), encoding="utf-8").read()
    route = src.split('@app.route("/api/xrp-usd")', 1)[1][:3000]
    assert "as_of" in route
    assert "chip_time_strings" not in route, "the API must stay ISO UTC"
