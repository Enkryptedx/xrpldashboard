"""Stage 0 request provenance on page_views (Charlie approved 2026-12-10).

Observation only: these columns measure how much traffic reaches the Render
origin without passing through OUR Cloudflare zone. Measured 2026-12-10,
`https://xrpldashboard.onrender.com` answers HTTP 200, and the zone logged
~6.4k GETs for Dec 2-5 while `route_status_log` shows 55,363 `/check` GETs
over Dec 2-4 alone -- all method GET, so a GET-only zone counter does not
explain the ~49k gap. `page_views` had no `host` or `cf_ray` column, so that
gap could not be attributed per request.

Two properties carry this change and each has a concrete trap behind it:

1. A `cf_ray`-only trust test would be WRONG and would invert the
   measurement. `*.onrender.com` sits behind Render's OWN Cloudflare account
   and returns a cf-ray too (measured: `cf-ray: a67e6c71ec88b4a8-IND`
   alongside `x-render-origin-server: gunicorn`). So the origin-direct
   traffic we are hunting would be marked trusted.

2. The had_q group and the provenance group must be INDEPENDENTLY skippable.
   One shared "columns exist" flag would be a live bug: the had_q migration
   is already applied, so a shared flag reads true, the writer would name
   host/cf_ray/trusted_provenance as well, and EVERY insert would fail on
   columns that do not exist yet -- turning a partial migration into total
   pageview loss.

Pure: imports db directly (no connection is opened) plus text/AST reads of
app.py. No DB, no network, no `import app`.
"""

from __future__ import annotations

import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import db  # noqa: E402

APP_PATH = os.path.join(REPO, "app.py")
ZONE = ("xrpldashboard.com", "www.xrpldashboard.com")


def _app_src():
    with open(APP_PATH, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------- the trust heuristic

def test_zone_host_with_cf_ray_is_trusted():
    assert db.is_trusted_provenance(
        "xrpldashboard.com", "a67e6c704c1dd164-DFW", ZONE) is True
    assert db.is_trusted_provenance(
        "www.xrpldashboard.com", "a67e6c704c1dd164-DFW", ZONE) is True


def test_onrender_host_with_a_cf_ray_is_NOT_trusted():
    """The discriminating case, and the whole reason the rule needs two
    conditions. Render's own Cloudflare supplies a real cf-ray on
    *.onrender.com, so cf_ray presence proves nothing about OUR zone."""
    assert db.is_trusted_provenance(
        "xrpldashboard.onrender.com", "a67e6c71ec88b4a8-IND", ZONE) is False


def test_zone_host_without_a_cf_ray_is_not_trusted():
    assert db.is_trusted_provenance("xrpldashboard.com", None, ZONE) is False
    assert db.is_trusted_provenance("xrpldashboard.com", "", ZONE) is False


def test_host_matching_is_case_insensitive_and_null_safe():
    assert db.is_trusted_provenance("XrplDashboard.COM", "r", ZONE) is True
    assert db.is_trusted_provenance(None, "r", ZONE) is False
    assert db.is_trusted_provenance("xrpldashboard.com", "r", None) is False
    assert db.is_trusted_provenance("  xrpldashboard.com  ", "r", ZONE) is True


def test_a_lookalike_host_is_not_trusted():
    for bad in ("xrpldashboard.com.evil.test", "notxrpldashboard.com",
                "xrpldashboard.onrender.com"):
        assert db.is_trusted_provenance(bad, "r", ZONE) is False, bad


# ---------------------------------------------- insert shape

def _shape(has_had_q, has_provenance):
    return db.page_view_insert_shape(
        path="/check", visitor_hash="v", referrer=None, user_agent="ua",
        country="US", utm_source=None, ip_day_hash="i", region_code="US-IN",
        status=200, is_bot=None, is_poll=False, had_q=True,
        host="xrpldashboard.com", cf_ray="r", trusted_provenance=True,
        has_had_q=has_had_q, has_provenance=has_provenance, now=1700000000,
    )


def test_neither_group_present_writes_only_base_columns():
    cols, vals = _shape(False, False)
    assert "had_q" not in cols
    for c in ("host", "cf_ray", "trusted_provenance"):
        assert c not in cols
    assert len(cols) == 12


def test_provenance_can_be_present_while_had_q_is_absent():
    """Independence, direction one. A shared flag would make this impossible
    to express -- and this is the state a lone provenance migration creates.
    """
    cols, _ = _shape(False, True)
    assert "had_q" not in cols
    assert cols[-3:] == ["host", "cf_ray", "trusted_provenance"]


def test_had_q_can_be_present_while_provenance_is_absent():
    """Independence, direction two -- and this is PRODUCTION's exact state
    between the had_q migration and the Stage 0 one. If the writer named the
    provenance columns here, every pageview insert would fail."""
    cols, _ = _shape(True, False)
    assert "had_q" in cols
    for c in ("host", "cf_ray", "trusted_provenance"):
        assert c not in cols
    assert len(cols) == 13


def test_both_groups_present_writes_everything():
    cols, vals = _shape(True, True)
    assert len(cols) == 16
    assert cols[-4:] == ["had_q", "host", "cf_ray", "trusted_provenance"]
    assert len(cols) == len(vals)


def test_columns_and_values_always_align():
    """A mismatch here is a silently shifted row, not an error."""
    for a in (True, False):
        for b in (True, False):
            cols, vals = _shape(a, b)
            assert len(cols) == len(vals), (a, b)


def test_base_column_order_is_stable():
    cols, vals = _shape(False, False)
    assert cols[0] == "ts" and vals[0] == 1700000000
    assert cols[1] == "path" and vals[1] == "/check"
    assert cols == list(db._PAGE_VIEW_BASE_COLUMNS)


def test_values_track_their_columns():
    cols, vals = _shape(True, True)
    m = dict(zip(cols, vals))
    assert m["host"] == "xrpldashboard.com"
    assert m["cf_ray"] == "r"
    assert m["trusted_provenance"] is True
    assert m["had_q"] is True


def test_inline_base_columns_match_the_constant():
    """Guards a deliberate duplication.

    log_page_view writes the BASE column list and its 12 placeholders out
    literally, so that source-reading guards (tests/test_poll_detection.py)
    and a human auditor can still see which columns a pageview writes.
    Joining them from the constant made that guard vacuous -- it passed
    locally and failed in CI on 2026-12-10.

    The cost of that choice is two places holding the same list. This test
    is the price: if they drift, every row's values shift silently against
    their column names, which is far worse than a red test.
    """
    with open(os.path.join(REPO, "db.py"), encoding="utf-8") as fh:
        src = fh.read()
    i = src.index("def log_page_view(")
    region = src[src.index("INSERT INTO page_views", i):]
    # Deliberately positional rather than parsed. Two earlier attempts tried
    # to extract the paren-delimited list and both mis-parsed: the appended
    # group contains `for c in extra_cols)`, so the first `)` is inside that
    # expression, and starting the scan mid-string offsets every quote pair
    # so a literal-matching regex captures the GAPS between literals. The
    # column list spans several adjacent string literals, so there is no
    # single token to parse. Presence plus ordering catches the drift this
    # guard exists for -- a dropped, renamed or reordered base column --
    # without pretending to parse Python.
    head = region[:region.index("VALUES")]
    positions = []
    for col in db._PAGE_VIEW_BASE_COLUMNS:
        assert col in head, (
            f"base column {col!r} is missing from log_page_view's inline "
            f"column list; it has drifted from _PAGE_VIEW_BASE_COLUMNS"
        )
        positions.append(head.index(col))
    assert positions == sorted(positions), (
        "inline base columns are not in _PAGE_VIEW_BASE_COLUMNS order; the "
        "values would be written against the wrong column names"
    )
    # At least one literal placeholder per base column, or the appended
    # optional ones land on the wrong positions.
    #
    # Deliberately `>=`, not `==`: the window unavoidably also contains the
    # `", %s" * len(extra_cols)` multiplier, so an exact count is off by one
    # against correct code -- which is how this assertion first failed.
    # test_poll_detection.py uses the same `>=` convention.
    assert region[:600].count("%s") >= len(db._PAGE_VIEW_BASE_COLUMNS)


# ---------------------------------------------- probe independence

def test_the_two_probes_are_separate_functions_with_separate_state():
    assert db.page_views_has_had_q is not db.page_views_has_provenance
    for g in ("_PROVENANCE_STATE", "_PROVENANCE_PROBED_AT",
              "_PROVENANCE_REPROBE_SECONDS", "_HAD_Q_STATE",
              "_HAD_Q_PROBED_AT", "_HAD_Q_REPROBE_SECONDS"):
        assert hasattr(db, g), g


def test_the_provenance_group_is_all_three_columns():
    assert set(db._PROVENANCE_COLUMNS) == {
        "host", "cf_ray", "trusted_provenance"}


def test_negative_probe_reprobes_on_the_same_cadence_as_had_q():
    """So the columns start recording shortly after the owner-run migration
    with no deploy and no restart -- the property that made the had_q
    migration order-independent."""
    assert db._PROVENANCE_REPROBE_SECONDS == db._HAD_Q_REPROBE_SECONDS == 600


# ---------------------------------------------- the real call site

def test_app_passes_all_three_provenance_fields_to_log_page_view():
    """AST, not grep: proves the after_request logger actually hands the
    fields over, so the columns cannot sit empty while the code 'supports'
    them."""
    tree = ast.parse(_app_src())
    call = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "log_page_view"):
            call = node
            break
    assert call is not None, "no db.log_page_view(...) call found in app.py"
    kw = {k.arg for k in call.keywords}
    for field in ("host", "cf_ray", "trusted_provenance"):
        assert field in kw, f"log_page_view call omits {field}"


def test_app_derives_zone_hosts_from_site_url_not_a_literal():
    """A typed hostname would silently stop matching after a SITE_URL change
    and quietly mark all traffic untrusted."""
    src = _app_src()
    assert "_ZONE_HOSTS" in src
    assert "urlparse" in src.split("_zone_hosts")[1][:400]


def test_app_uses_the_shared_predicate_rather_than_its_own_copy():
    src = _app_src()
    assert "db.is_trusted_provenance(" in src, (
        "app.py must call the shared predicate so the tests above cover the "
        "code that actually runs"
    )
