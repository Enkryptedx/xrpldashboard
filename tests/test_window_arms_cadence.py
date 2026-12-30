"""The windowed arms run hourly, and their diff never runs without them.

WHY. Per-statement timers (#288) measured the 11:11 ET tick: the WINDOWED
arms plus the diff they feed were 16,540 of 17,454 ms. That measurement was
taken when there were three of them; rule 5 (/lang switcher, 2026-12-30) made
it four. The figures below are kept as the historical evidence that motivated
the gate, not as a current inventory -- re-measure before quoting them.

    08 create_temp._desired_bot_hashes      60 ms
    09 delete._desired_bot_hashes           32 ms
    10 insert._desired_bot_hashes          878 ms   growth-path  (30 d)
    11 insert._desired_bot_hashes       12,481 ms   contact      (400 d)
    12 insert._desired_bot_hashes          410 ms   claims       (400 d)
    13 insert.page_view_bot_hashes       2,188 ms   diff insert
    14 update.page_view_bot_hashes         439 ms   leaving-window marker
    15 delete.page_view_bot_hashes          52 ms   diff delete

Their inputs are 30- and 400-day windows, so running them every 5 minutes
re-derives a verdict that cannot have changed for anyone inactive since the
last run. Hourly gives back ~16.5 s on 11 of every 12 ticks.

THE DANGEROUS PART, which this file exists to pin. The diff's UPDATE and
DELETE are scoped by `NOT EXISTS (SELECT 1 FROM _desired_bot_hashes ...)`. An
empty desired set therefore does not read as "nothing changed" -- it reads as
"nothing is desired any more". If the diff ran on a tick where the arms were
skipped, it would clear or delete EVERY window_owned row, eleven times an
hour. So the arms and the diff must sit inside ONE gate, and nothing touching
_desired_bot_hashes may run outside it.

That is the same shape as the defect that took the walker down this morning:
#285 and #286 fixed section 5c while its two siblings kept the identical bug,
because nothing asserted the class. Here the class is "statements that depend
on the desired set".

HERMETIC: pure functions plus an AST read of db.py. No DB, no network.
"""
from __future__ import annotations

import ast
import os

import pytest

import db

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "db.py")

DESIRED = "_desired_bot_hashes"
GATE_VAR = "_arms_due"


# ── the pure decision ──────────────────────────────────────────────────
def test_first_run_is_due():
    due, why = db.window_arms_due(None, 1_000_000, None, "sig")
    assert due and why == "first-run"
    due, why = db.window_arms_due("", 1_000_000, "sig", "sig")
    assert due and why == "first-run"


def test_inside_the_interval_is_not_due():
    due, why = db.window_arms_due("1000000", 1_000_600, "sig", "sig")
    assert not due
    assert why == "next in 3000s"


def test_interval_elapsed_is_due():
    due, why = db.window_arms_due("1000000", 1_003_600, "sig", "sig")
    assert due
    assert why.startswith("interval-elapsed 3600s>=3600s")


def test_a_config_change_does_not_wait_out_the_hour():
    """The reason bot_window_arms_signature() exists."""
    due, why = db.window_arms_due("1000000", 1_000_060, "oldsig", "newsig")
    assert due, (
        "an edit to CONTACT_SCANNER_PATH or the growth/claims lists must take "
        "effect on the next tick, not up to an hour later"
    )
    assert "signature-changed" in why and "oldsig->newsig" in why


def test_a_backwards_clock_reads_as_due_not_as_a_lockout():
    due, why = db.window_arms_due("1000000", 999_000, "sig", "sig")
    assert due and "clock-went-backwards" in why, (
        "running too often costs a slow tick; never running leaves bot rows "
        "untagged indefinitely"
    )


def test_interval_is_an_hour_and_overridable():
    assert db.BOT_HASH_WINDOW_ARMS_INTERVAL_SECS == 3600
    due, _why = db.window_arms_due("1000000", 1_000_120, "s", "s",
                                   interval_secs=60)
    assert due


# ── the signature contract ─────────────────────────────────────────────
def test_signature_is_stable_and_distinct_from_the_pattern_one():
    assert db.bot_window_arms_signature() == db.bot_window_arms_signature()
    assert db.bot_window_arms_signature() != db.bot_pattern_signature(), (
        "the windowed arms must not key off the pattern arms' signature; "
        "that is the gap this closes"
    )


@pytest.mark.parametrize("attr,new", [
    ("GROWTH_PATH_LOOKBACK_DAYS", 31),
    ("GROWTH_PATH_DISTINCT_THRESHOLD", 6),
    ("CONTACT_SCANNER_PATH", "/contact-us"),
    ("CONTACT_SCANNER_LOOKBACK_DAYS", 401),
    ("CLAIMS_SCANNER_PATH_PREFIX", "/claim/"),
    ("CLAIMS_SCANNER_LOOKBACK_DAYS", 399),
    ("LANG_SWITCHER_PATH_PREFIX", "/locale/"),
    ("LANG_SWITCHER_LOOKBACK_DAYS", 399),
])
def test_editing_any_windowed_constant_changes_the_signature(
        monkeypatch, attr, new):
    before = db.bot_window_arms_signature()
    monkeypatch.setattr(db, attr, new)
    assert db.bot_window_arms_signature() != before, (
        f"{attr} is scanned by a windowed arm, so changing it must force a run"
    )


def test_editing_a_windowed_list_changes_the_signature(monkeypatch):
    before = db.bot_window_arms_signature()
    monkeypatch.setattr(db, "CLAIMS_REFERRER_HOSTS",
                        tuple(db.CLAIMS_REFERRER_HOSTS) + ("example.invalid",))
    assert db.bot_window_arms_signature() != before


def test_reordering_a_list_is_cosmetic(monkeypatch):
    before = db.bot_window_arms_signature()
    monkeypatch.setattr(db, "GROWTH_PATH_PATTERNS",
                        tuple(reversed(list(db.GROWTH_PATH_PATTERNS))))
    assert db.bot_window_arms_signature() == before, (
        "same contract as bot_pattern_signature(): order is cosmetic, "
        "membership is semantic"
    )


# ── AST: the arms and the diff share ONE gate ──────────────────────────
def _refresh_fn():
    with open(SRC, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if (isinstance(node, ast.FunctionDef)
                and node.name == "refresh_bot_hash_tables"):
            return node
    raise AssertionError("refresh_bot_hash_tables() not found")


def _gate_node(fn):
    for node in ast.walk(fn):
        if (isinstance(node, ast.If)
                and isinstance(node.test, ast.Name)
                and node.test.id == GATE_VAR):
            return node
    raise AssertionError(
        f"no `if {GATE_VAR}:` gate found in refresh_bot_hash_tables(); the "
        "windowed arms and their diff must be gated together"
    )


def _sql_literals(node):
    out = []
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "execute"
                and sub.args):
            continue
        arg = sub.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            out.append((" ".join(arg.value.split()), sub.lineno))
        elif isinstance(arg, ast.JoinedStr):
            out.append((" ".join("".join(
                v.value for v in arg.values
                if isinstance(v, ast.Constant)
                and isinstance(v.value, str)).split()), sub.lineno))
    return out


def test_nothing_touching_the_desired_set_runs_outside_the_gate():
    """THE safety assertion."""
    fn = _refresh_fn()
    gate = _gate_node(fn)
    gate_lines = {ln for _s, ln in _sql_literals(gate)}
    outside = [(s, ln) for s, ln in _sql_literals(fn)
               if DESIRED in s and ln not in gate_lines]
    assert not outside, (
        "these statements reference _desired_bot_hashes but are NOT inside "
        f"the `if {GATE_VAR}:` gate. On a skipped tick the desired set is "
        "empty, and the diff's NOT EXISTS scoping would clear or delete every "
        f"window_owned row: {[(s[:70], ln) for s, ln in outside]}"
    )


def test_all_four_windowed_arms_are_inside_the_gate():
    """2026-12-30: was three. Rule 5 (/lang switcher) is the fourth.

    The count alone is weak -- four arms of the wrong kind would pass it --
    so each arm is also pinned by the scratch table or predicate only it
    carries. A fifth arm added outside the gate still fails
    test_no_desired_statement_escapes_the_gate above; this one catches an arm
    that is gated but silently dropped.
    """
    stmts = [s for s, _ln in _sql_literals(_gate_node(_refresh_fn()))]
    arms = [s for s in stmts if s.startswith(f"INSERT INTO {DESIRED}")]
    assert len(arms) == 4, (
        f"expected the growth, contact, claims and lang arms inside the gate, "
        f"found {len(arms)}"
    )
    # Pin each arm by the source only it selects from. The claims arm's
    # referrer-host clause is built as an f-string fragment, so it is NOT
    # present in the SQL literal this AST walker sees -- match its FROM
    # instead of reaching for SUBSTRING(referrer FROM ...), which is absent
    # here for that reason rather than because the arm is missing.
    joined = "\n".join(arms)
    assert "FROM _contact_arm_rows" in joined, "contact arm not gated"
    assert "FROM _lang_arm_rows" in joined, "lang arm not gated"
    assert "SELECT DISTINCT 'visitor', visitor_hash FROM (" in joined, (
        "growth arm not gated")
    assert "SELECT DISTINCT 'visitor', visitor_hash FROM page_views" in joined, (
        "claims arm not gated")


def test_the_diff_is_inside_the_gate_with_them():
    stmts = [s for s, _ln in _sql_literals(_gate_node(_refresh_fn()))]
    assert any(s.startswith("INSERT INTO page_view_bot_hashes")
               and DESIRED in s for s in stmts), "diff insert not gated"
    assert any(s.startswith("UPDATE page_view_bot_hashes")
               and DESIRED in s for s in stmts), "leaving-window UPDATE not gated"
    assert any(s.startswith("DELETE FROM page_view_bot_hashes")
               and DESIRED in s for s in stmts), "diff DELETE not gated"


def test_the_run_stamp_is_written_inside_the_gate():
    """A failed arm must retry next tick, not wait out the hour."""
    gate = _gate_node(_refresh_fn())
    assert any("page_view_classification_meta" in s
               for s, _ln in _sql_literals(gate)), (
        "the last-run stamp must be written inside the gate so a rollback "
        "takes it with the work"
    )


def test_the_cheap_every_tick_work_is_left_outside_the_gate():
    """Pattern arms, combos arm, sync and ratchet stay on every tick."""
    fn = _refresh_fn()
    gate = _gate_node(fn)
    gate_lines = {ln for _s, ln in _sql_literals(gate)}
    outside = [s for s, ln in _sql_literals(fn) if ln not in gate_lines]
    joined = " || ".join(outside)
    assert "page_view_scanner_combos_confirmed" in joined, (
        "the auto-ratchet upsert must keep running every tick"
    )
    assert any(s.startswith("INSERT INTO page_view_bot_hashes")
               and DESIRED not in s for s in outside), (
        "the pattern arms must keep running every tick"
    )
    assert any("GROUP BY path, user_agent" in s for s in outside), (
        "the 7d scanner-combos arm must keep running every tick"
    )


def test_sync_key_table_is_still_called_every_tick():
    fn = _refresh_fn()
    gate_lines = {
        node.lineno
        for node in ast.walk(_gate_node(fn))
        if isinstance(node, ast.Call)
    }
    calls = [node.lineno for node in ast.walk(fn)
             if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name)
             and node.func.id == "_sync_key_table"]
    assert calls, "_sync_key_table call not found"
    assert all(ln not in gate_lines for ln in calls), (
        "_sync_key_table syncs page_view_scanner_combos, which the windowed "
        "arms do not feed; it must stay on every tick"
    )
