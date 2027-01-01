"""v6 behavioural rule 5 -- /lang/<code> switcher-only fetchers.

Pins BOTH halves of the 2026-12-30 change in one file, because shipping the
writer arm without the canary arm is the specific failure this rule's history
already contains: rules 3 and 4 moved the is_bot COLUMN while
_legacy_bot_pred() still counted those visitors human, the gap grew with every
tagging run, and BetterStack paged at delta=-341 (3.79%) on 2026-11-05 about
what was actually an improvement.

DB-free by construction: every assertion reads the SQL text and the parameter
list the two modules build, never a live row.
"""

import re
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import db  # noqa: E402


def _canary():
    """Import scripts/is_bot_canary.py without running it."""
    import importlib.util

    path = REPO / "scripts" / "is_bot_canary.py"
    spec = importlib.util.spec_from_file_location("_is_bot_canary_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- constants


def test_rule_constants_exist_and_are_a_prefix():
    assert db.LANG_SWITCHER_PATH_PREFIX == "/lang/"
    assert db.LANG_SWITCHER_LOOKBACK_DAYS == 400
    # A prefix, not an exact path: the family spans ~11 locales plus the
    # observed /lang/en.php and trailing-slash variants. If someone narrows
    # this to an exact path the rule silently stops matching most of them.
    assert db.LANG_SWITCHER_PATH_PREFIX.endswith("/")


def test_sizing_block_records_go_time_numbers_not_the_parked_draft():
    """The 2026-12-16 proposal figures are superseded; the comment must carry
    the numbers measured at go-time, or a reader re-quotes a 14-day-stale
    sizing as current."""
    src = (REPO / "db.py").read_text()
    block = src.split("v6 rule 5:")[1].split("LANG_SWITCHER_PATH_PREFIX =")[0]
    for token in ("11,471", "-10,135", "-7.39%", "-9,711", "-4.67%", "1,335"):
        assert token in block, f"go-time figure {token!r} missing from sizing block"
    # The floor caveat and the deliberately-unscoped group must both survive.
    assert "FLOOR" in block
    assert "OWN-SITE referrer" in block
    assert "FORWARD-ONLY" in block


# ------------------------------------------------------------- writer half


def _writer_arm_sql():
    src = (REPO / "db.py").read_text()
    assert "_lang_arm_rows" in src, "writer arm missing entirely"
    return src.split("CREATE TEMP TABLE _lang_arm_rows AS")[1].split(
        "INSERT INTO _desired_bot_hashes"
    )[0]


def test_writer_arm_uses_exact_equality_never_gte():
    """An open tab is never a bot (standing rule 2026-10-14). Exact equality
    is what makes that structurally true: a polling tab accumulates
    pageviews, so >= would reach the most engaged readers on the site."""
    arm = _writer_arm_sql()
    assert "COUNT(*) = 1" in arm
    assert "COUNT(DISTINCT path) = 1" in arm
    assert ">=" not in arm
    assert "COUNT(*) >" not in arm


def test_writer_arm_requires_no_referrer_on_the_single_hit():
    """A human clicking the switcher carries OUR OWN referrer. Dropping this
    clause widens the rule onto the own-site-referrer population the owner
    deliberately left human."""
    arm = _writer_arm_sql()
    assert "referrer IS NOT NULL AND referrer <> ''" in arm
    assert ") = 0" in arm


def test_writer_arm_binds_the_prefix_rather_than_inlining_a_percent():
    """A literal % in parameterised SQL is rejected at call time by psycopg
    (PR #132: a bare '%.' crashed the daily report)."""
    arm = _writer_arm_sql()
    assert "MIN(path) LIKE %s" in arm
    assert "'/lang/" not in arm, "path prefix must be bound, not inlined"


def test_writer_arm_is_ctas_for_the_same_reason_as_the_contact_arm():
    """Postgres gives no parallel plan to a data-modifying statement, so the
    identical 400-day GroupAggregate as INSERT..SELECT runs single-threaded
    (contact arm: 12,481 ms of a 17,454 ms refresh before the CTAS switch)."""
    src = (REPO / "db.py").read_text()
    assert "CREATE TEMP TABLE _lang_arm_rows AS" in src
    # Dropped on both sides: CTAS takes no ON COMMIT DROP, and this
    # connection goes through Neon's pooler where sessions are reused.
    assert 'DROP TABLE IF EXISTS _lang_arm_rows' in src
    assert 'cur.execute("DROP TABLE _lang_arm_rows")' in src


def test_writer_arm_inserts_hash_type_explicitly():
    """_desired_bot_hashes is (hash_type, hash); a bare SELECT visitor_hash
    would insert one value into two columns."""
    arm = _writer_arm_sql()
    assert "'visitor' AS hash_type" in arm


def test_writer_arm_adds_no_new_select_distinct():
    """tests/test_distinct_appears_exactly_twice proves only the two session
    arms carry the 2026-10-09 planner hint. This arm must not add a third."""
    arm = _writer_arm_sql()
    assert "SELECT DISTINCT" not in arm


# ------------------------------------------------------------- canary half


def test_canary_arm_ships_in_the_same_change():
    """The whole point of this file. A writer arm without a canary arm makes
    the two arms measure different populations and pages at 1% drift."""
    frag, params = _canary()._legacy_bot_pred()
    assert "MIN(path) LIKE %s" in frag, "canary lang arm missing"
    assert db.LANG_SWITCHER_PATH_PREFIX + "%" in params


def test_canary_arm_matches_the_writer_shape_clause_for_clause():
    frag, _ = _canary()._legacy_bot_pred()
    lang = frag.split("MIN(path) LIKE %s")[0].rsplit("visitor_hash IN (", 1)[1]
    assert "COUNT(*) = 1 AND COUNT(DISTINCT path) = 1" in lang
    tail = frag.split("MIN(path) LIKE %s")[1]
    assert "referrer IS NOT NULL AND referrer <> ''" in tail


def test_canary_params_align_with_placeholders():
    """A misaligned param list silently shifts every later bind, so the
    canary would compare against a predicate nobody intended."""
    frag, params = _canary()._legacy_bot_pred()
    assert frag.count("%s") == len(params), (
        f"{frag.count('%s')} placeholders vs {len(params)} params"
    )


def test_canary_rederives_from_page_views_never_from_the_writers_output():
    """Reading page_view_bot_hashes would make both arms agree by
    construction and lose the ability to catch a writer stamping the WRONG
    rows -- the single thing the canary exists for."""
    frag, _ = _canary()._legacy_bot_pred()
    assert "page_view_bot_hashes" not in frag
    lang = frag.rsplit("MIN(path) LIKE %s", 1)[0].rsplit("visitor_hash IN (", 1)[1]
    assert "FROM page_views" in lang


def test_canary_lookback_comes_from_the_db_constant():
    """Definition from db, computation independent -- so the two
    implementations cannot drift on what the rule MEANS."""
    src = (REPO / "scripts" / "is_bot_canary.py").read_text()
    assert "db.LANG_SWITCHER_LOOKBACK_DAYS" in src
    assert "db.LANG_SWITCHER_PATH_PREFIX" in src
    frag, params = _canary()._legacy_bot_pred()
    expected_floor = int(time.time()) - db.LANG_SWITCHER_LOOKBACK_DAYS * 86400
    assert any(
        isinstance(p, int) and abs(p - expected_floor) < 120 for p in params
    ), "lang lookback timestamp not bound"


# ------------------------------------------------------- arms signature


def test_window_arms_signature_covers_the_new_constants(monkeypatch):
    """Once the windowed arms run hourly rather than every tick, an edit to
    this rule would otherwise sit unapplied for up to an hour."""
    before = db.bot_window_arms_signature()
    monkeypatch.setattr(db, "LANG_SWITCHER_PATH_PREFIX", "/locale/")
    assert db.bot_window_arms_signature() != before
    monkeypatch.setattr(db, "LANG_SWITCHER_PATH_PREFIX", "/lang/")
    monkeypatch.setattr(db, "LANG_SWITCHER_LOOKBACK_DAYS", 30)
    assert db.bot_window_arms_signature() != before


def test_window_arms_signature_is_stable_when_nothing_changed():
    assert db.bot_window_arms_signature() == db.bot_window_arms_signature()


# ------------------------------------------------------------- annotation


def test_annotation_doc_carries_the_approved_wording_and_the_measured_step():
    doc = (REPO / "docs" / "LANG_SWITCHER_RULE_2026-12-30.md").read_text()
    assert "From 2026-12-30, single-pageview visitors" in doc
    # The draft said "14-16%"; go-time measurement is ~14%. The published
    # note must not carry a range the data no longer supports.
    assert "roughly\n> 14% of visitors" in doc or "roughly 14% of visitors" in doc
    assert "definition change, not a traffic change" in doc
    # Reversibility must name WHICH half, never be claimed bare.
    assert "does NOT return those rows to NULL" in doc
    # Forward-only must be stated with its reason.
    assert "Figures before that date are" in doc


def test_annotation_doc_is_referenced_from_the_code():
    src = (REPO / "db.py").read_text()
    assert "docs/LANG_SWITCHER_RULE_2026-12-30.md" in src
