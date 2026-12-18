"""Yes-votes-over-time chart on /amendments/<name> — redesign PR 3.

What carries the trust weight:

1. COUNTS ONLY, STRUCTURALLY. The series reads amendment_roll_call_tallies,
   whose columns are (voting_ledger_index, amendment_hash, yes_votes_round,
   yes_votes_carried, passes_rippled) -- no validator identity exists there.
   amendment_roll_call_votes, the ONLY table carrying master_key/signing_key,
   must never appear in the query. Pinned by reading the built SQL.

2. ONE POINT PER ET DAY, that day's LAST round. Raw cadence is ~17 minutes
   (1,142 rows over 14 days for fixCleanup3_5_0, up to 7,082 for amendments
   tallied since 2026-09-26). Last-of-day, not max-of-day: max would overstate
   support on any day the count dipped and recovered.

3. ACCESSIBLE. role="img" plus <title>/<desc> wired through aria-labelledby,
   and a <details> table carrying every plotted number so the chart is
   readable without the graphic.

The chart is asserted from FIXTURES via render_template, not through the route,
because CI runs with DATABASE_URL="" -> db.pg_available() is False -> the
helper returns [] and the route would render the empty state. A route-level
assertion would therefore pass while testing nothing -- the same vacuum that
made an earlier manual check report "0 points" and look like a helper bug.
"""
import re

import pytest

DETAIL = "templates/amendment_detail.html"


def _src(path=DETAIL):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _series_code():
    """Executable body of _amendment_vote_series, docstring and comments removed.

    Scanning raw source is wrong here: that function's own docstring NAMES
    amendment_roll_call_votes in order to say it is never joined, and its
    comments name master_key/signing_key for the same reason. A guard that
    reads prose describing an absence as evidence of a presence fails on
    correct code -- which is exactly what happened the first time this was
    written. Strip the narration, assert on the code.
    """
    src = _src("app.py")
    k = src.find("def _amendment_vote_series(")
    assert k != -1, "series helper not found"
    body = src[k:src.find("\ndef ", k + 10)]
    # Remove ONLY the leading docstring. Stripping every triple-quoted block
    # would also delete the SQL, which lives in an f"""...""" literal -- that
    # mistake made these guards fail by deleting the very text they assert on.
    parts = body.split('"""')
    if len(parts) >= 3:
        body = parts[0] + '"""'.join(parts[2:])
    # Full-line comments only; a blanket '#' strip could cut inside the SQL.
    body = re.sub(r"(?m)^\s*#.*$", " ", body)
    assert "SELECT" in body, "docstring strip removed the query"
    return body


SERIES = [
    {"et_day": "2026-12-04", "yes": 2, "needed": 29, "seen": 35},
    {"et_day": "2026-12-08", "yes": 8, "needed": 29, "seen": 35},
    {"et_day": "2026-12-15", "yes": 15, "needed": 29, "seen": 35},
    {"et_day": "2026-12-16", "yes": 25, "needed": 29, "seen": 35},
    {"et_day": "2026-12-17", "yes": 30, "needed": 29, "seen": 35},
]


def _render(series=SERIES, chart_range="90d", rc_row="__d", roll_call="__d"):
    import app
    from flask import render_template
    if rc_row == "__d":
        rc_row = {"hash": "7300E101", "name": "fixCleanup3_5_0", "yes_carried": 30,
                  "needed": 29, "short_by": 0, "status": "passing",
                  "enabled": False, "unrecognized": False}
    if roll_call == "__d":
        roll_call = {"seen": 35, "unl_size": 35}
    amend = {"name": "fixCleanup3_5_0", "hash": "7300E101" * 8,
             "network_vote": {"count": 30, "validations": 35, "needed": 28}}
    with app.app.test_request_context("/amendments/fixCleanup3_5_0"):
        return render_template(
            "amendment_detail.html", amend=amend, bucket="in_flight",
            roll_call=roll_call, rc_row=rc_row, history=[],
            state={"ok": True, "network_votes_source": {}},
            chart_series=series, chart_range=chart_range,
            chart_windows=(("30d", 30), ("90d", 90), ("all", None)),
            cite={"date": "2026-12-17"})


# ------------------------------------------------- 1. counts only, in the SQL

def test_series_query_never_joins_the_per_validator_table():
    """amendment_roll_call_votes is the only table with validator identity."""
    body = _series_code()
    assert "amendment_roll_call_tallies" in body
    assert "amendment_roll_call_votes" not in body, (
        "the chart must never read the per-validator table")
    for col in ("master_key", "signing_key", "validator_key"):
        assert col not in body, f"validator identity in the series query: {col}"


def test_series_buckets_by_et_day_taking_the_last_round():
    body = _series_code()
    assert "DISTINCT ON" in body
    assert "America/New_York" in body, "days must be bucketed in ET, not UTC"
    # DESC on the observation time is what makes it the day's LAST round
    assert "observed_iso::timestamptz DESC" in body, (
        "without DESC this takes the day's FIRST round, not its close")


def test_series_is_best_effort_and_never_500s():
    body = _series_code()
    assert "pg_available" in body
    assert "return []" in body


# ------------------------------------------------------- 2. route behaviour

def test_unknown_range_falls_back_rather_than_404ing():
    import app
    c = app.app.test_client()
    for bad in ("?range=bogus", "?range=", "?range=30D%20OR%201=1", ""):
        r = c.get("/amendments/fixCleanup3_5_0" + bad)
        assert r.status_code == 200, bad


@pytest.mark.parametrize("rng", ["30d", "90d", "all"])
def test_each_window_renders(rng):
    import app
    r = app.app.test_client().get(f"/amendments/fixCleanup3_5_0?range={rng}")
    assert r.status_code == 200
    assert f'data-chart-range="{rng}"'.encode() in r.data or \
        b"No roll-call rounds recorded in this window." in r.data


def test_window_set_is_validated_against_a_fixed_tuple():
    src = _src("app.py")
    assert "AMENDMENT_CHART_WINDOWS" in src
    assert "AMENDMENT_CHART_DEFAULT" in src
    k = src.find("_req_range")
    assert "in _windows" in src[k:k + 400], "range must be validated, not trusted"


# --------------------------------------------------------------- 3. the SVG

def test_svg_is_labelled_for_screen_readers():
    html = _render()
    assert 'role="img"' in html
    m = re.search(r'aria-labelledby="([^"]+)"', html)
    assert m, "no aria-labelledby"
    for ref in m.group(1).split():
        assert f'id="{ref}"' in html, f"aria-labelledby points at missing id {ref}"
    assert "<title id=" in html and "<desc id=" in html


def test_desc_states_the_shape_in_words():
    html = _render()
    d = re.search(r"<desc[^>]*>(.*?)</desc>", html, re.S).group(1)
    assert "5 days of recorded rounds" in d
    assert "30" in d and "29" in d, "latest count and threshold belong in the desc"


def test_yes_line_has_one_point_per_series_entry():
    html = _render()
    pts = re.search(r'class="yes-line" points="([^"]+)"', html).group(1).split()
    assert len(pts) == len(SERIES)


def test_yes_line_rises_as_votes_rise():
    """SVG y is inverted, so a rising count must produce DECREASING y."""
    html = _render()
    ys = [float(p.split(",")[1])
          for p in re.search(r'class="yes-line" points="([^"]+)"', html).group(1).split()]
    assert ys == sorted(ys, reverse=True), ys


def test_threshold_line_is_dashed_and_separate():
    html = _render()
    assert 'class="need-line"' in html
    src = _src()
    m = re.search(r"\.vote-chart \.need-line \{[^}]*\}", src)
    assert m and "dash" in m.group(0), "the needed line must be visually dashed"


def test_threshold_line_tracks_the_data_not_a_constant():
    """needed is read per round, so a changing threshold must move the line."""
    moving = [dict(p, needed=20 + i) for i, p in enumerate(SERIES)]
    html = _render(series=moving)
    ys = [float(p.split(",")[1])
          for p in re.search(r'class="need-line" points="([^"]+)"', html).group(1).split()]
    assert len(set(ys)) > 1, "threshold line is flat despite a changing threshold"


def test_chart_is_server_rendered_with_no_script():
    src = _src()
    k = src.find("yes votes over time")
    seg = src[src.find("{# ---", k - 400):src.find("majority history", k)]
    assert "<script" not in seg.lower(), "the chart must work with JS off"


# ------------------------------------------------- 4. the text alternative

def test_details_table_carries_every_plotted_number():
    html = _render()
    rows = re.findall(r"<tr><td>(2026-\d\d-\d\d)</td><td[^>]*>(\d+)</td><td[^>]*>(\d+)</td>", html)
    assert len(rows) == len(SERIES)
    assert [r[0] for r in rows] == [p["et_day"] for p in SERIES]
    assert [int(r[1]) for r in rows] == [p["yes"] for p in SERIES]


def test_table_headers_are_the_approved_strings():
    html = _render()
    assert re.findall(r"<th>([^<]*)</th>", html) == [
        "Date (ET)", "Validators voting yes", "Votes needed"]


# ------------------------------------------------------------- 5. toggles

def test_active_toggle_is_not_a_link_and_others_are():
    html = _render(chart_range="90d")
    found = re.findall(r'<(a|span) class="toggle([^"]*)"[^>]*>([^<]*)<', html)
    kinds = {t[2].strip(): t[0] for t in found}
    assert kinds == {"30d": "a", "90d": "span", "all": "a"} or \
           kinds == {"30d": "a", "90d": "span", "All": "a"}, kinds
    assert 'aria-current="true"' in html


def test_toggles_are_plain_links_carrying_the_range():
    html = _render()
    assert 'href="/amendments/fixCleanup3_5_0?range=30d#vote-history"' in html


# ---------------------------------------------------------- 6. empty window

def test_empty_window_uses_the_approved_sentence():
    html = _render(series=[])
    assert "No roll-call rounds recorded in this window." in html
    assert 'class="yes-line"' not in html


def test_empty_window_still_shows_the_toggles():
    """A reader on an empty 30d must be able to switch to 90d."""
    html = _render(series=[], chart_range="30d")
    assert 'href="/amendments/fixCleanup3_5_0?range=90d#vote-history"' in html


# ------------------------------------------------- 7. approved strings only

def test_the_approved_chart_strings_render():
    html = _render()
    for s in ("Yes votes over time", "Validators voting yes", "Votes needed",
              "Date (ET)", "Show as a table"):
        assert s in html, s


def test_chart_is_labelled_with_the_existing_source_label():
    html = _render()
    assert "Counted from our own node&#39;s validations stream." in html or \
           "Counted from our own node's validations stream." in html


def test_no_validator_identity_in_the_rendered_chart():
    html = _render()
    for token in ("master_key", "signing_key", "validator_key", "voted_yes"):
        assert token not in html
