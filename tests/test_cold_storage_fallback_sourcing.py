"""/cold-storage must not flag itself stale on a fetch it never displays.

2026-12-31: the page showed "Showing cached data - walker refresh delayed"
on every request while rendering FRESH own-node data. Two outside AI audits
reported it as a live walker outage.

Cause: `templates/cold_storage.html` renders the hero from
`escrows.headline` (:323/:325) and only falls back to `locked.total_xrp` in
an `{% elif %}` (:338, :361). But the route folded `locked["sourcing"]` into
`page_sourcing` UNCONDITIONALLY. The singleton `escrow_supply_snapshot` row
has had no writer since `escrow_supply_walker` was retired 2026-09-25 (row
`fetched_at` 2026-09-24 21:21:58Z, ~98 days stale), so it returned
`stale-cache` forever and permanently tainted a page whose visible numbers
were current.

The fix mirrors the template's precedence: a fallback source may only taint
the disclosure when it is actually the rendered source. These tests assert
on the ROUTE's aggregation (the layer the fix lives in) by patching the
module-level fetchers the route imports function-locally -- an injected
context render would bypass the logic entirely and pass pre-fix.
"""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

BANNER = "walker refresh delayed"

_FRESH_HEADLINE = {
    "total_xrp": 30_800_000_000.0,
    "object_count": 97,
}


def _cold_storage_data(sourcing="sovereign"):
    return {
        "total_xrp": 1_000.0,
        "escrow_account_count": 20,
        "accounts": [],
        "sourcing": sourcing,
        "cached_age_seconds": 1.0,
    }


def _locked(sourcing):
    """Shape returned by escrow_supply.fetch_escrow_locked_from_db()."""
    return {
        "total_xrp": 31_700_000_000.0,
        "object_count": 20,
        "accounts_scanned": 20,
        "accounts_total": 20,
        "cached_age_seconds": 8_487_837.0,
        "is_fallback": True,
        "sourcing": sourcing,
    }


def _escrows(headline):
    return {
        "rows": [],
        "calendar": None,
        "row_count": 0,
        "tracked_owner_count": 0,
        "snapshot_fetched_at": None,
        "snapshot_age_seconds": 10,
        "snapshot_ledger_index": 109_375_032,
        "token_escrow_observed": False,
        "headline": headline,
    }


def _render(monkeypatch, *, data_sourcing, locked_sourcing, headline):
    import app as A
    import cold_storage
    import escrow_supply
    import escrow_snapshot
    import escrow_unlock_history

    monkeypatch.setattr(
        cold_storage, "fetch_cold_storage_from_db",
        lambda *a, **k: _cold_storage_data(data_sourcing), raising=False)
    monkeypatch.setattr(
        escrow_supply, "fetch_escrow_locked_from_db",
        lambda *a, **k: _locked(locked_sourcing), raising=False)
    monkeypatch.setattr(
        escrow_snapshot, "fetch_escrow_snapshot_cached",
        lambda *a, **k: _escrows(headline), raising=False)
    monkeypatch.setattr(
        escrow_unlock_history, "fetch_unlock_history_from_db",
        lambda *a, **k: None, raising=False)

    A.app.config["PROPAGATE_EXCEPTIONS"] = True
    A.app.testing = True
    resp = A.app.test_client().get("/cold-storage")
    assert resp.status_code == 200, f"/cold-storage returned {resp.status_code}"
    return resp.get_data(as_text=True)


def test_fresh_headline_suppresses_unused_fallback_staleness(monkeypatch):
    """The 2026-12-31 bug: stale fallback + fresh rendered source -> no banner."""
    html = _render(monkeypatch, data_sourcing="sovereign",
                   locked_sourcing="stale-cache", headline=_FRESH_HEADLINE)
    assert BANNER not in html, (
        "stale-cache banner shown while the hero rendered fresh escrows data; "
        "an unused fallback must not taint page_sourcing"
    )


def test_fallback_still_taints_when_it_is_the_rendered_source(monkeypatch):
    """Guard against over-suppression: no headline -> locked IS the source."""
    html = _render(monkeypatch, data_sourcing="sovereign",
                   locked_sourcing="stale-cache", headline=None)
    assert BANNER in html, (
        "fallback was the rendered source and was stale, but no disclosure "
        "banner was shown - suppression must not hide a true staleness"
    )


def test_primary_staleness_always_taints(monkeypatch):
    """A stale primary (`data`) must flag regardless of the fallback."""
    html = _render(monkeypatch, data_sourcing="stale-cache",
                   locked_sourcing="sovereign", headline=_FRESH_HEADLINE)
    assert BANNER in html, "stale primary cold-storage data must still disclose"


def test_all_fresh_is_clean(monkeypatch):
    html = _render(monkeypatch, data_sourcing="sovereign",
                   locked_sourcing="sovereign", headline=_FRESH_HEADLINE)
    assert BANNER not in html
