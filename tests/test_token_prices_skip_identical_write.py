"""(a3) `db.write_token_prices` must SKIP a row identical to the token's
latest stored row.

Why (2026-12-06): `snapshot_ts` is stamped at WRITE time and the insert is
`ON CONFLICT DO NOTHING` keyed on it, so a fresh timestamp always won and an
unchanged payload was appended anyway. RLUSD sat at one price across 20
consecutive hourly rows (19h) while its pool moved on-ledger — a manufactured
freshness signal. Skipping turns that into a visible GAP instead.

The skip rule is a pure function so it is testable with no DB: these tests
exercise `db.rows_needing_write` / `db.token_price_identity` directly.
"""

from __future__ import annotations

import db


def row(cur="ABC", iss="rIss", price=2.0, xrp=5000.0, tok=2500.0,
        acct="rAMM", method="direct_xrp_pool", ts=1000):
    return {
        "currency": cur, "issuer": iss, "snapshot_ts": ts,
        "xrp_price": price, "pool_amm_account": acct,
        "pool_xrp_reserve": xrp, "pool_token_reserve": tok,
        "derivation_method": method,
    }


def latest_of(*rows):
    return {(r["currency"], r["issuer"]): r for r in rows}


def test_identical_row_is_skipped():
    prev = row()
    to_write, skipped = db.rows_needing_write([row(ts=9999)], latest_of(prev))
    assert to_write == []
    assert skipped == 1


def test_first_observation_is_always_written():
    to_write, skipped = db.rows_needing_write([row()], {})
    assert len(to_write) == 1
    assert skipped == 0


def test_changed_price_is_written():
    prev = row(price=2.0)
    to_write, skipped = db.rows_needing_write([row(price=2.5)], latest_of(prev))
    assert len(to_write) == 1 and skipped == 0


def test_changed_xrp_reserve_is_written():
    prev = row(xrp=5000.0)
    to_write, _ = db.rows_needing_write([row(xrp=5100.0)], latest_of(prev))
    assert len(to_write) == 1


def test_changed_token_reserve_is_written():
    prev = row(tok=2500.0)
    to_write, _ = db.rows_needing_write([row(tok=2400.0)], latest_of(prev))
    assert len(to_write) == 1


def test_changed_amm_account_is_written():
    prev = row(acct="rOld")
    to_write, _ = db.rows_needing_write([row(acct="rNew")], latest_of(prev))
    assert len(to_write) == 1


def test_changed_derivation_method_is_written():
    prev = row(method="direct_xrp_pool")
    to_write, _ = db.rows_needing_write([row(method="other")], latest_of(prev))
    assert len(to_write) == 1


def test_float_noise_below_tolerance_is_still_skipped():
    """Re-deriving the SAME ledger state in float must not read as a change,
    or the skip never fires and the freeze stays hidden."""
    prev = row(price=1.376348817966453, xrp=2151573.248033, tok=1563247.063496546)
    nearly = row(price=1.376348817966453 + 1e-15,
                 xrp=2151573.248033 + 1e-9,
                 tok=1563247.063496546 + 1e-9)
    to_write, skipped = db.rows_needing_write([nearly], latest_of(prev))
    assert to_write == [] and skipped == 1


def test_real_movement_above_tolerance_is_written():
    """The actual RLUSD move we measured must NOT be swallowed."""
    prev = row(price=1.376349, xrp=2151573.248, tok=1563247.063)
    moved = row(price=1.293711, xrp=2083513.874, tok=1610494.215)
    to_write, skipped = db.rows_needing_write([moved], latest_of(prev))
    assert len(to_write) == 1 and skipped == 0


def test_mixed_batch_splits_correctly():
    prev_a = row(cur="AAA", price=1.0)
    prev_b = row(cur="BBB", price=2.0)
    incoming = [row(cur="AAA", price=1.0), row(cur="BBB", price=2.5),
                row(cur="CCC", price=3.0)]
    to_write, skipped = db.rows_needing_write(incoming, latest_of(prev_a, prev_b))
    assert skipped == 1
    assert sorted(r["currency"] for r in to_write) == ["BBB", "CCC"]


def test_same_currency_different_issuer_is_not_confused():
    prev = row(cur="ABC", iss="rOne", price=1.0)
    to_write, skipped = db.rows_needing_write(
        [row(cur="ABC", iss="rTwo", price=1.0)], latest_of(prev))
    assert len(to_write) == 1 and skipped == 0


def test_empty_input_is_noop():
    assert db.rows_needing_write([], {}) == ([], 0)


def test_identity_ignores_snapshot_ts():
    """snapshot_ts is the write time -- it must never make a row look new."""
    assert db.token_price_identity(row(ts=1)) == db.token_price_identity(row(ts=2))


def test_identity_tolerates_none_and_bad_numbers():
    bad = row()
    bad["xrp_price"] = None
    bad["pool_token_reserve"] = "not-a-number"
    ident = db.token_price_identity(bad)
    assert ident[0] is None and ident[2] is None
