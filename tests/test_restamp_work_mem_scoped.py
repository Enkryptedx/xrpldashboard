"""The bot-hashes re-stamp runs with work_mem raised, inside a real txn.

WHAT BROKE (2026-12-12 01:38 ET). `is_bot_writer`'s TRUE-only re-stamp
UPDATE had run in ~0.4s for months. At 01:33:31 ET autoanalyze ran on
`page_view_bot_hashes`, giving the planner accurate row counts (visitor
161,819 / ip_day 124,097). A hashed subplan is only chosen when the
estimated hash table fits `work_mem`, and at the 4MB default the VISITOR
subplan no longer fit -- so it was demoted from `hashed SubPlan` to
`Materialize` + Seq Scan, a per-row linear re-scan across 1.45M rows.
Measured with EXPLAIN against production:

    4MB  work_mem -> cost 2,899,741,860   (SubPlan 1 = Materialize)
    32MB work_mem -> cost        84,683   (both subplans hashed)

It then exceeded the 25s statement_timeout on all 40 subsequent ticks.

WHY THE TRANSACTION WRAPPER IS LOAD-BEARING. `rpc_loop_safe_pg_connect()`
opens the connection with `autocommit=True`. An autocommit connection never
issues BEGIN, so a bare `SET LOCAL` expires with the SET statement's own
implicit transaction and is a SILENT NO-OP before the UPDATE runs. Measured
2026-12-12 as `jj_ro`:

    baseline work_mem      : 4MB
    after bare SET LOCAL   : 4MB     <- no-op
    inside BEGIN           : work_mem=32MB  max_parallel_workers_per_gather=0
    after COMMIT           : 4MB / 2 <- reverts

psycopg3 emits BEGIN unconditionally for `conn.transaction()`
(`transaction.py` -> `_get_tx_start_command()` -> `b"BEGIN"`, with no
autocommit branch), which is what makes `SET LOCAL` effective here. The
same autocommit trap is documented in `db.py`'s pytest write guard.

WHY THIS TEST IS STRUCTURAL RATHER THAN LIVE. The owner asked for a test
asserting `SHOW work_mem` returns 32MB inside the block and reverts after.
That needs a real connection, and every ci.yml step runs with
`DATABASE_URL=""` -- a live assertion could never execute in CI, so it
would pass vacuously and guard nothing. The live proof is the measurement
above, quoted in the PR. What CI can and must guard is the STRUCTURE that
made the fix effective: that both SET LOCALs are issued INSIDE the
`conn.transaction()` block and BEFORE the UPDATE. Remove the wrapper, drop
a SET, reorder them after the UPDATE, or change the sizes, and this fails.

Hermetic: pure AST read of the source. No DB, no network, no imports of
app or db.
"""
from __future__ import annotations

import ast
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "scripts", "is_bot_writer.py")

EXPECTED_SETS = [
    "SET LOCAL work_mem = '32MB'",
    "SET LOCAL max_parallel_workers_per_gather = 0",
]


def _tree():
    with open(SRC, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def _is_transaction_with(node):
    """True for a `with conn.transaction():` statement."""
    if not isinstance(node, ast.With):
        return False
    for item in node.items:
        call = item.context_expr
        if (isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "transaction"):
            return True
    return False


def _execute_literals(node):
    """Every string literal passed to a .execute(...) under `node`, in order."""
    out = []
    for sub in ast.walk(node):
        if (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "execute"
                and sub.args):
            arg = sub.args[0]
            parts = []
            for piece in ast.walk(arg):
                if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                    parts.append(piece.value)
            if parts:
                out.append("".join(parts))
    return out


def _restamp_block():
    """The transaction block containing the BOT-HASHES TRUE-only re-stamp.

    LOCATOR NARROWED 2026-12-12 (PR C), assertions unchanged. This used to
    take the first `conn.transaction():` block whose statements began with
    "UPDATE page_views p SET is_bot = TRUE". PR C gave the same treatment to
    the other two re-stamp triggers (section 5 cohort via _restamp_true_only,
    section 5b scanner combos), so THREE blocks now match that prefix and
    `ast.walk` returned whichever came first -- the cohort one, whose
    predicate is appended with an f-string, so the literal ends at "AND " and
    test_the_update_predicate_is_unchanged read a statement it was never
    written about.

    Keying on page_view_bot_hashes pins this file to section 5c, the block it
    has always been about. The sibling blocks are covered by
    tests/test_restamp_trigger_ledgers.py, which asserts the same wrapper
    invariant for ALL re-stamp statements, so a fourth unprotected trigger
    still fails somewhere.
    """
    for node in ast.walk(_tree()):
        if not _is_transaction_with(node):
            continue
        stmts = _execute_literals(node)
        if any(s.startswith("UPDATE page_views p SET is_bot = TRUE")
               and "page_view_bot_hashes" in s for s in stmts):
            return node, stmts
    raise AssertionError(
        "no `with conn.transaction():` block containing the TRUE-only "
        "bot-hashes re-stamp UPDATE was found in scripts/is_bot_writer.py. "
        "The wrapper is load-bearing: without it SET LOCAL is a silent no-op "
        "on the autocommit connection and the UPDATE reverts to the 4MB plan "
        "that timed out on 2026-12-12."
    )


def test_restamp_update_is_inside_a_transaction_block():
    _restamp_block()  # raises with the explanation above if absent


def test_both_set_locals_precede_the_update_in_that_block():
    _, stmts = _restamp_block()
    update_idx = next(i for i, s in enumerate(stmts)
                      if s.startswith("UPDATE page_views p SET is_bot = TRUE"))
    before = stmts[:update_idx]
    assert before == EXPECTED_SETS, (
        f"expected exactly {EXPECTED_SETS} issued before the re-stamp "
        f"UPDATE inside the transaction, got {before!r}. Both are required: "
        f"work_mem=32MB restores the hashed subplans, and "
        f"max_parallel_workers_per_gather=0 keeps peak memory to one "
        f"allocation instead of one per parallel worker."
    )


def test_sizes_are_exactly_the_measured_values():
    """32MB, not 4MB (too small to hash) and not 64MB (per-worker peak)."""
    _, stmts = _restamp_block()
    joined = " | ".join(stmts)
    assert "SET LOCAL work_mem = '32MB'" in joined
    assert "SET LOCAL max_parallel_workers_per_gather = 0" in joined


def test_set_local_not_plain_set():
    """Plain SET would leak into the rest of this long-lived rpc loop.

    SET LOCAL reverts at block exit even on an exception path.
    """
    _, stmts = _restamp_block()
    for s in stmts:
        if s.startswith("SET ") and "work_mem" in s:
            assert s.startswith("SET LOCAL "), (
                f"{s!r} must be SET LOCAL so it cannot leak to later "
                f"statements on this connection"
            )


def test_the_update_predicate_is_unchanged():
    """This PR is a planner fix; the classification must not drift."""
    _, stmts = _restamp_block()
    upd = next(s for s in stmts
               if s.startswith("UPDATE page_views p SET is_bot = TRUE"))
    for fragment in (
        "p.visitor_hash IS NOT NULL",
        "WHERE hash_type = 'visitor'",
        "p.ip_day_hash IS NOT NULL",
        "WHERE hash_type = 'ip_day'",
        "AND (p.is_bot IS NULL OR p.is_bot = FALSE)",
    ):
        assert fragment in upd, f"re-stamp predicate lost {fragment!r}"
