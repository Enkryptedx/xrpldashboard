"""The contact arm is materialised via CTAS, so it gets a parallel plan.

WHY. Per-statement timers (#288) caught one statement at 12,481 ms of a
17,454 ms refresh on the 11:11 ET tick -- 72% of it -- and 15,736 ms on the
next. It is the 400-day contact-scanner aggregate. The aggregate itself is
fine; the problem is that Postgres gives NO parallel plan to a data-modifying
statement, so as `INSERT .. SELECT` it runs single-threaded. `CREATE TABLE AS`
is exempt.

Measured read-only against production, same aggregate, back to back, both
write forms targeting temp tables inside a rolled-back transaction:

    INSERT .. SELECT  : parallel_nodes=0  4,011 ms  cost 376,556
    CREATE TEMP .. AS : parallel_nodes=2  1,770 ms  cost 365,617
    bare SELECT       : parallel_nodes=2  1,705 ms  (control)

CTAS launches 2 workers (Gather Merge over a Parallel Seq Scan) and lands
within 4% of the bare SELECT -- the write target was the only thing
suppressing parallelism. 4,011 ms is a warm-cache best case for the INSERT
form (production measured 12,481 and 15,736 ms), so 2.3x is the reliable
figure rather than the absolute.

WHAT THIS FILE GUARDS. A rewrite of HOW a classification rule is computed must
not change WHAT it classifies, so the predicate is asserted fragment by
fragment. And because `CREATE TABLE AS` accepts no `ON COMMIT DROP` clause
while this connection runs through Neon's pooler with reused sessions, the
scratch table must be dropped explicitly on both sides -- a leaked temp table
would outlive the tick and collide on the next one.

HERMETIC: pure AST read of db.py. No DB, no network, nothing executed.
"""
from __future__ import annotations

import ast
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "db.py")

SCRATCH = "_contact_arm_rows"
DESIRED = "_desired_bot_hashes"

#: Every fragment of the contact-scanner predicate. Losing any one of these
#: silently changes who is classified as a bot.
PREDICATE_FRAGMENTS = (
    "visitor_hash IS NOT NULL",
    "ts > %s",
    "GROUP BY visitor_hash",
    "COUNT(*) = 1",
    "COUNT(DISTINCT path) = 1",
    "MIN(path) = %s",
    "COUNT(*) FILTER (",
    "referrer IS NOT NULL AND referrer <> ''",
    ") = 0",
)


def _refresh_statements():
    """Every statement literal in refresh_bot_hash_tables(), in order."""
    with open(SRC, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef)
              and n.name == "refresh_bot_hash_tables")
    out = []
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            sql = arg.value
        elif isinstance(arg, ast.JoinedStr):
            sql = "".join(v.value for v in arg.values
                          if isinstance(v, ast.Constant)
                          and isinstance(v.value, str))
        else:
            continue
        out.append((" ".join(sql.split()), node.lineno))
    return sorted(out, key=lambda s: s[1])


def _find(fragment):
    return [(s, ln) for s, ln in _refresh_statements() if fragment in s]


def test_the_contact_arm_is_a_ctas():
    hits = _find(f"CREATE TEMP TABLE {SCRATCH} AS")
    assert len(hits) == 1, (
        "the contact arm must be computed by CREATE TEMP TABLE .. AS; as "
        "INSERT .. SELECT it cannot get a parallel plan and measured "
        "12,481 ms in production"
    )


def test_the_old_insert_select_form_is_gone():
    for sql, ln in _refresh_statements():
        if sql.startswith(f"INSERT INTO {DESIRED}") and "MIN(path) = %s" in sql:
            raise AssertionError(
                f"line {ln}: the contact aggregate is still inside an "
                "INSERT .. SELECT, which Postgres will not parallelise"
            )


def test_the_predicate_is_unchanged():
    """A performance fix must not move a classification boundary."""
    ctas = _find(f"CREATE TEMP TABLE {SCRATCH} AS")[0][0]
    missing = [f for f in PREDICATE_FRAGMENTS if f not in ctas]
    assert not missing, (
        f"the contact-scanner predicate lost {missing} -- that changes who is "
        "classified as a bot, which is not what a planner fix may do"
    )


def test_the_rows_still_reach_the_desired_set_with_dedup():
    hits = [(s, ln) for s, ln in _refresh_statements()
            if s.startswith(f"INSERT INTO {DESIRED}") and SCRATCH in s]
    assert len(hits) == 1, (
        f"the CTAS output must be copied into {DESIRED}, or the arm "
        "contributes nothing and every contact scanner goes untagged"
    )
    sql = hits[0][0]
    assert "ON CONFLICT DO NOTHING" in sql, (
        "dedup against rows another arm already inserted must be preserved"
    )
    assert "SELECT hash_type, hash" in sql, (
        f"{DESIRED} is (hash_type, hash); the copy must select both by name"
    )


def test_the_scratch_table_is_dropped_on_both_sides():
    """CREATE TABLE AS takes no ON COMMIT DROP, and the pooler reuses sessions."""
    pre = _find(f"DROP TABLE IF EXISTS {SCRATCH}")
    post = [(s, ln) for s, ln in _refresh_statements()
            if s == f"DROP TABLE {SCRATCH}"]
    assert pre, (
        "a leaked scratch table from a previous tick on a pooled session "
        "would make the CTAS fail with 'relation already exists'"
    )
    assert post, (
        "the scratch table must be dropped after use; CREATE TABLE AS accepts "
        "no ON COMMIT DROP clause, so nothing else will clean it up"
    )


def test_no_on_commit_drop_on_the_ctas():
    ctas = _find(f"CREATE TEMP TABLE {SCRATCH} AS")[0][0]
    assert "ON COMMIT" not in ctas, (
        "CREATE TABLE AS does not accept ON COMMIT DROP -- Postgres rejects "
        "it as a syntax error, which is why the drops are explicit"
    )


def test_the_four_statements_are_in_the_right_order():
    order = []
    for sql, _ln in _refresh_statements():
        if sql == f"DROP TABLE IF EXISTS {SCRATCH}":
            order.append("drop_if_exists")
        elif sql.startswith(f"CREATE TEMP TABLE {SCRATCH} AS"):
            order.append("ctas")
        elif sql.startswith(f"INSERT INTO {DESIRED}") and SCRATCH in sql:
            order.append("copy")
        elif sql == f"DROP TABLE {SCRATCH}":
            order.append("drop")
    assert order == ["drop_if_exists", "ctas", "copy", "drop"], (
        f"expected drop_if_exists -> ctas -> copy -> drop, got {order}"
    )


def test_the_new_statements_get_useful_timer_labels():
    """#288 derives a label per statement; DROP was not in its verb table.

    `DROP TABLE IF EXISTS x` derived as "stmt.if", because the table regex
    handled only `IF NOT EXISTS` and so captured "IF" as the table name. A
    timer line reading `stmt.if ms=N` names nothing, which defeats the point
    of the breakdown that found this statement in the first place.
    """
    import db
    assert db._derive_step_label(
        "DROP TABLE IF EXISTS _contact_arm_rows") == "drop._contact_arm_rows"
    assert db._derive_step_label(
        "DROP TABLE _contact_arm_rows") == "drop._contact_arm_rows"
    assert db._derive_step_label(
        "CREATE TEMP TABLE _contact_arm_rows AS SELECT 1"
    ) == "create_temp._contact_arm_rows"
    # and the forms #288 already asserted are unchanged
    assert db._derive_step_label(
        "CREATE TABLE IF NOT EXISTS page_view_bot_hashes (a TEXT)"
    ) == "create_table.page_view_bot_hashes"


def test_the_sibling_arms_are_left_alone():
    """Scope discipline: the timers indicted one statement, not three.

    NB the claims arm is identified by `AND path LIKE %s` rather than by its
    referrer-host clause: that clause is interpolated from
    `claims_host_clause`, so it lives in a Python variable and never appears
    in the AST string literal. Asserting on a fragment the AST cannot see
    fails against correct code -- which is exactly what the first cut of this
    test did.
    """
    stmts = [s for s, _ln in _refresh_statements()]
    growth = [s for s in stmts if s.startswith(f"INSERT INTO {DESIRED}")
              and "COUNT(DISTINCT path) >=" in s]
    claims = [s for s in stmts if s.startswith(f"INSERT INTO {DESIRED}")
              and "AND path LIKE %s" in s]
    assert len(growth) == 1, (
        "the growth arm (878 ms) should still be a plain INSERT .. SELECT; "
        "this PR changes the one statement the measurement named"
    )
    assert len(claims) == 1, (
        "the claims arm (410 ms) should still be a plain INSERT .. SELECT"
    )
