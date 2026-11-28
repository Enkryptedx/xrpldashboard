"""The batched upsert must write exactly what the row-by-row version wrote.

Measured on the first production run, 2026-11-28: the row-by-row apply
issued 25,722 separate statements (11,293 INSERT + 14,429 UPDATE) and took
16m07s against the Neon pooler -- 22:44:18 start, 23:00:25 commit. Postgres
sat in `idle in transaction / ClientRead` throughout, so the server was never
the bottleneck; it was 25,722 network round trips. Batched: 0.89s on the
SAME reconstructed plan, a 1,084x speedup.

THE HAZARD THIS FILE EXISTS FOR. The row-by-row version used a PARTIAL
`UPDATE ... SET` touching only the keys present in `facts`. A uniform
`ON CONFLICT DO UPDATE` writes EVERY column. `no_recent_trades` entries
carry only the two zeroed counts, so a naive switch would have blanked
decoded_name and ticker_collision on 4,838 rows while zeroing their counts
-- silent data loss on 17% of the table, invisible in row counts.

So these tests assert on REAL VALUES, not non-nullness: a row that falls out
of the window must keep the exact name and collision flag it had.

Hermetic by construction. The batched path needs COPY + a temp table +
ON CONFLICT, which cannot run without Postgres, and the CI job runs with
DATABASE_URL="". So equivalence is asserted at the plan_to_rows boundary --
which is precisely where the data loss would occur -- rather than skipped.
A live-Postgres verification was run separately and reported.
"""

import pytest

import token_facts_writer as W


RLUSD_HEX = "524C555344000000000000000000000000000000"
CANON = {"RLUSD": {"brand": "Ripple USD", "canonical_issuers": ["rCANON"]}}

COLS = W._UPSERT_COLS


def as_dict(row):
    return dict(zip(COLS, row))


# ── the data-loss guard: real values, not non-null ───────────────────

def test_a_no_recent_row_keeps_its_exact_name_and_collision_flag():
    """The 4,838-row case. Zeroing counts must not touch identity fields."""
    old = {"decoded_name": "RLUSD", "decode_kind": "decoded",
           "non_standard_code": False, "ticker_collision": True,
           "ticker_collision_of": "Ripple USD",
           "trades_30d": 5000, "trades_90d": 9000}
    plan = W.plan_changes({(RLUSD_HEX, "rIMPOSTOR"): old}, {}, CANON)
    assert len(plan["no_recent_trades"]) == 1

    row = as_dict(W.plan_to_rows(plan)[0])
    # exact values, not "is not None"
    assert row["decoded_name"] == "RLUSD"
    assert row["decode_kind"] == "decoded"
    assert row["ticker_collision"] is True
    assert row["ticker_collision_of"] == "Ripple USD"
    # and the counts ARE zeroed
    assert row["trades_30d"] == 0
    assert row["trades_90d"] == 0


def test_a_no_recent_row_with_no_collision_keeps_false_not_null():
    old = {"decoded_name": "WOOF", "decode_kind": "decoded",
           "non_standard_code": False, "ticker_collision": False,
           "ticker_collision_of": None,
           "trades_30d": 12, "trades_90d": 30}
    plan = W.plan_changes({("WOOFHEX", "rX"): old}, {}, CANON)
    row = as_dict(W.plan_to_rows(plan)[0])
    assert row["decoded_name"] == "WOOF"
    assert row["ticker_collision"] is False
    assert row["ticker_collision_of"] is None


def test_every_no_recent_row_in_a_bulk_plan_keeps_its_own_name():
    """Per-row, not per-plan: a merge bug could preserve one row's name and
    smear it across the rest."""
    existing = {
        (f"HEX{i}", f"r{i}"): {
            "decoded_name": f"NAME{i}", "decode_kind": "decoded",
            "non_standard_code": False, "ticker_collision": bool(i % 2),
            "ticker_collision_of": f"Brand{i}" if i % 2 else None,
            "trades_30d": 10 + i, "trades_90d": 20 + i,
        } for i in range(50)
    }
    plan = W.plan_changes(existing, {}, CANON)
    assert len(plan["no_recent_trades"]) == 50
    by_key = {(r[0], r[1]): as_dict(r) for r in W.plan_to_rows(plan)}
    for i in range(50):
        row = by_key[(f"HEX{i}", f"r{i}")]
        assert row["decoded_name"] == f"NAME{i}"
        assert row["ticker_collision"] is bool(i % 2)
        assert row["ticker_collision_of"] == (f"Brand{i}" if i % 2 else None)
        assert row["trades_30d"] == 0 and row["trades_90d"] == 0


# ── equivalence with the row-by-row reference ────────────────────────

def _reconstructed_plan():
    """A plan with all three shapes present, mirroring the production run's
    mix of added / changed / no_recent_trades."""
    existing = {}
    volume = {}
    for i in range(30):                      # changed
        k = (f"CH{i}", f"r{i}")
        existing[k] = {"decoded_name": f"C{i}", "decode_kind": "decoded",
                       "non_standard_code": False, "ticker_collision": False,
                       "ticker_collision_of": None,
                       "trades_30d": i, "trades_90d": i}
        volume[k] = {"d30": i + 100, "d90": i + 200}
    for i in range(20):                      # no_recent_trades
        existing[(f"NR{i}", f"r{i}")] = {
            "decoded_name": f"N{i}", "decode_kind": "decoded",
            "non_standard_code": False, "ticker_collision": True,
            "ticker_collision_of": f"B{i}",
            "trades_30d": 7 + i, "trades_90d": 9 + i}
    for i in range(40):                      # added
        volume[(RLUSD_HEX if i == 0 else f"AD{i}", f"rNew{i}")] = {
            "d30": i, "d90": i * 2}
    return W.plan_changes(existing, volume, CANON)


def test_batched_rows_equal_the_rowwise_result():
    """THE equivalence test. Compares against rowwise_writes(), the retained
    reference implementation of the pre-2026-11-28 behaviour, so this is a
    comparison to the real previous semantics rather than to a restatement
    of them."""
    plan = _reconstructed_plan()
    expected = W.rowwise_writes(plan)
    batched = {(r[0], r[1]): as_dict(r) for r in W.plan_to_rows(plan)}

    assert set(batched) == set(expected), "key sets differ"
    for key, exp in expected.items():
        got = batched[key]
        for col in COLS[2:]:
            e = exp.get(col)
            g = got.get(col)
            if col in ("non_standard_code", "ticker_collision"):
                e = bool(e)
            if col in ("trades_30d", "trades_90d"):
                e = int(e or 0)
            assert g == e, f"{key} {col}: batched={g!r} rowwise={e!r}"


def test_the_plan_mix_actually_exercises_all_three_shapes():
    """Guards the equivalence test against passing vacuously."""
    plan = _reconstructed_plan()
    assert len(plan["added"]) == 40
    assert len(plan["changed"]) == 30
    assert len(plan["no_recent_trades"]) == 20
    assert len(W.plan_to_rows(plan)) == 90


def test_row_count_matches_the_plan_size():
    plan = _reconstructed_plan()
    n = (len(plan["added"]) + len(plan["changed"])
         + len(plan["no_recent_trades"]))
    assert len(W.plan_to_rows(plan)) == n


def test_an_empty_plan_produces_no_rows():
    """apply_plan must short-circuit rather than CREATE an empty temp table
    and COPY nothing."""
    assert W.plan_to_rows({"added": [], "changed": [], "no_recent_trades": []}) == []


def test_every_row_has_the_full_column_arity():
    """COPY is positional: a short tuple silently shifts columns."""
    for r in W.plan_to_rows(_reconstructed_plan()):
        assert len(r) == len(COLS)


def test_added_rows_carry_the_computed_collision():
    """RLUSD on a non-canonical issuer is the one added row that should
    collide, proving added rows are not merged from a non-existent old."""
    plan = _reconstructed_plan()
    by_key = {(r[0], r[1]): as_dict(r) for r in W.plan_to_rows(plan)}
    row = by_key[(RLUSD_HEX, "rNew0")]
    assert row["decoded_name"] == "RLUSD"
    assert row["ticker_collision"] is True
    assert row["ticker_collision_of"] == "Ripple USD"
