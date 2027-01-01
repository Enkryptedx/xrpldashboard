"""NUL bytes must not reach the COPY, whatever staged the row.

2027-01-01. PR #326 added a NUL strip to `_domain_from_hex()`, on the FETCH
path, and it works: the 09:01 run sanitised
rp2WpriCXbQ4M14AQpFtiuYUiLJFEcpzo3 (15 of 20 chars) and completed clean.

But CURSOR_PATH lets a killed run resume instead of restarting from issuer 0,
and rows staged by a PRE-FIX run never pass through that sanitiser at all.
That is how the 2027-01-01T01:27:46Z run died one second after starting --
`psycopg.DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes`,
raised inside `apply_plan`'s batched COPY. A full walk needs ~5,300s of RPC to
reach apply_plan, so a one-second failure there can only be replayed rows.

`_scrub_nuls()` closes that by sanitising at the write boundary, where every
row converges regardless of provenance. These tests pin the behaviour and the
call site. No DB, no network.
"""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from issuer_facts_writer import (  # noqa: E402
    _UPSERT_COLS, _scrub_nuls, apply_plan, plan_to_rows,
)

_CLEAN = ("rIssuer", "account", "example.com", None, 0, True,
          False, 0, False, False, None, 82, 109_000_000)


def test_row_fixture_matches_real_column_arity():
    """If _UPSERT_COLS changes, this fixture must change with it."""
    assert len(_CLEAN) == len(_UPSERT_COLS) == 13


# --------------------------------------------------------------------------
# The scrubber
# --------------------------------------------------------------------------

def test_scrub_nuls_cleans_any_string_column():
    row = list(_CLEAN)
    row[2] = "exa\x00mple.com"
    out = _scrub_nuls(tuple(row))
    assert out[2] == "example.com"
    assert not any(isinstance(v, str) and "\x00" in v for v in out)


def test_scrub_nuls_is_identity_when_clean():
    assert _scrub_nuls(_CLEAN) == _CLEAN


def test_scrub_nuls_preserves_non_string_types():
    """BIGINT/BOOLEAN/None must pass through untouched -- a str() here would
    corrupt account_flags and blackholed."""
    row = ("r", "account", None, None, 131072, False, True, 0,
           False, True, None, 82, 109_000_000)
    out = _scrub_nuls(row)
    assert out == row
    assert out[4] == 131072 and out[5] is False and out[2] is None


def test_scrub_nuls_handles_an_all_nul_domain():
    """rp2Wpri…'s domain was 15 NULs of 20 chars; an all-NUL one must become
    empty rather than raise."""
    row = list(_CLEAN)
    row[2] = "\x00" * 20
    assert _scrub_nuls(tuple(row))[2] == ""


def test_scrub_nuls_cleans_every_string_column_not_just_domain():
    row = list(_CLEAN)
    row[0] = "rIss\x00uer"
    row[3] = "pro\x00of"
    row[10] = "rKe\x00y"
    out = _scrub_nuls(tuple(row))
    assert out[0] == "rIssuer" and out[3] == "proof" and out[10] == "rKey"


# --------------------------------------------------------------------------
# Arity assertion (Charlie, 2027-01-01)
# --------------------------------------------------------------------------

def test_arity_mismatch_raises_rather_than_mislabelling():
    """The column pairing is only meaningful while plan_to_rows() emits values
    in _UPSERT_COLS order. A silent desync would blame the wrong field for a
    NUL, so it must fail loudly instead."""
    with pytest.raises(ValueError, match="desynced"):
        _scrub_nuls(_CLEAN[:-1])
    with pytest.raises(ValueError, match="desynced"):
        _scrub_nuls(_CLEAN + ("extra",))


def test_plan_to_rows_still_emits_upsert_cols_order():
    """Guards the assumption the pairing rests on."""
    plan = {"added": {"rAAA": {"issuer_kind": "account",
                               "domain": "example.com",
                               "facts_completeness": 82}},
            "changed": {}}
    rows = plan_to_rows(plan)
    assert len(rows) == 1
    assert len(rows[0]) == len(_UPSERT_COLS)
    assert rows[0][_UPSERT_COLS.index("issuer")] == "rAAA"
    assert rows[0][_UPSERT_COLS.index("domain")] == "example.com"


# --------------------------------------------------------------------------
# The 2027-01-01 regression, at the layer it failed
# --------------------------------------------------------------------------

class _FakeCopy:
    def __init__(self, sink):
        self.sink = sink

    def write_row(self, row):
        self.sink.append(row)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeCursor:
    """Minimal psycopg cursor stand-in: records what reaches COPY."""

    def __init__(self):
        self.written = []
        self.rowcount = 0

    def execute(self, *a, **k):
        return None

    def copy(self, *a, **k):
        return _FakeCopy(self.written)


def test_pre_fix_cursor_rows_do_not_reach_copy_with_nuls():
    """Simulates a resumed pre-fix cursor: rows that never passed through
    _domain_from_hex. Pre-fix this carried the raw NUL into psycopg and
    raised DataError one second into the run."""
    cur = _FakeCursor()
    plan = {"added": {"rPre": {"issuer_kind": "account",
                               "domain": "bad\x00\x00domain.example",
                               "facts_completeness": 82}},
            "changed": {}}
    apply_plan(cur, plan)
    assert cur.written, "nothing reached COPY"
    assert not any(isinstance(v, str) and "\x00" in v
                   for row in cur.written for v in row), \
        "a pre-fix cursor row carried a NUL into COPY"
    domain = cur.written[0][_UPSERT_COLS.index("domain")]
    assert domain == "baddomain.example"


def test_clean_plan_is_unchanged_through_apply_plan():
    cur = _FakeCursor()
    plan = {"added": {"rOK": {"issuer_kind": "account",
                              "domain": "good.example",
                              "facts_completeness": 82}},
            "changed": {}}
    apply_plan(cur, plan)
    assert cur.written[0][_UPSERT_COLS.index("domain")] == "good.example"


def test_empty_plan_writes_nothing():
    cur = _FakeCursor()
    assert apply_plan(cur, {"added": {}, "changed": {}}) == 0
    assert cur.written == []


# --------------------------------------------------------------------------
# Call site
# --------------------------------------------------------------------------

def test_write_site_actually_calls_the_scrubber():
    """Guard against the helper existing but the call site drifting back."""
    src = open(os.path.join(HERE, "issuer_facts_writer.py"),
               encoding="utf-8").read()
    assert "cp.write_row(_scrub_nuls(r))" in src
    assert "cp.write_row(r)" not in src, \
        "an unscrubbed write_row has reappeared"
