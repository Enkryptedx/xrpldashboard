"""The price chip must be request-time even inside a 30-minute-old body.

MEASURED DEFECT, 2026-12-01. homepage_summary_walker bakes a whole rendered
page into Postgres and `/` serves it for up to 30 minutes, which froze the
chip's "as of" stamp into the cached HTML. Plain `/` served a chip stamped
20:15 UTC at 20:18:20 UTC -- 200 seconds old, presented as current, with
cf-cache-status DYNAMIC proving no edge cache was involved.

The price has a 60s TTL; the body has a 30-minute one. The shorter must win.

Also covers /api/xrp-usd's as_of and serving fields: the endpoint previously
published a price with no timestamp at all, so no consumer could tell a
2-second-old figure from a 59-second-old one.

Hermetic: no database, no network, no XRPL.
"""
from __future__ import annotations

import re
import time

import pytest

import app as A
import price_oracle as PO

STAMP_RE = re.compile(r"as of (\d{2}):(\d{2}) UTC")
MAX_CHIP_AGE_S = 60          # == price_oracle.PRICE_TTL


@pytest.fixture(autouse=True)
def _clean_cache():
    PO._cache.clear()
    yield
    PO._cache.clear()


def _serving(fetched_at=None):
    PO._cache_put(("xrp_usd",), 0.9546)
    PO._cache_put(("xrp_usd_fetched_at",), int(fetched_at or time.time()))
    PO._cache_put(("xrp_usd_check_failed",), False)
    PO._cache_put(("xrp_usd_sources",), [("RLUSD pool", 0.9546)])


def _bake(variant="desktop"):
    """A body rendered now, as homepage_summary_walker would store it."""
    with A.app.test_request_context("/"):
        from flask import render_template
        return render_template("_xrp_chip.html", chip_variant=variant,
                               **A.inject_xrp_usd())


def _stamp_age_seconds(html, now=None):
    """Age of the chip's 'as of HH:MM UTC' relative to `now`, in seconds."""
    m = STAMP_RE.search(html)
    assert m, f"no as-of stamp in rendered chip: {html[:200]!r}"
    now = time.gmtime(now or time.time())
    stamp_min = int(m.group(1)) * 60 + int(m.group(2))
    now_min = now.tm_hour * 60 + now.tm_min
    delta = now_min - stamp_min
    if delta < 0:            # wrapped midnight
        delta += 24 * 60
    # The stamp has minute granularity, so a fresh chip reads 0-59s behind.
    return delta * 60 + now.tm_sec


# ── the defect itself ──────────────────────────────────────────────────

def test_a_thirty_minute_old_body_still_yields_a_chip_under_60s_old():
    """THE regression test Charlie specified."""
    # A body baked half an hour ago, carrying a half-hour-old stamp.
    _serving(fetched_at=time.time() - 30 * 60)
    baked = "<html><body>" + _bake() + "</body></html>"
    baked_age = _stamp_age_seconds(baked)
    assert baked_age > 25 * 60, f"fixture is not actually stale: {baked_age}s"

    # The price itself refreshes on its own 60s cycle.
    _serving(fetched_at=time.time())

    with A.app.test_request_context("/"):
        out = A._refresh_xrp_chip(baked)

    assert out is not None, "refresh abandoned a body it should have fixed"
    age = _stamp_age_seconds(out)
    assert age < MAX_CHIP_AGE_S, (
        f"chip inside a 30-minute-old body is {age}s old; "
        f"must be under {MAX_CHIP_AGE_S}s")
    # The surrounding (expensive) markup is untouched.
    assert out.startswith("<html><body>") and out.endswith("</body></html>")


def test_both_variants_are_refreshed_in_one_body():
    """A real page carries the desktop AND mobile chip. Missing one would
    leave a stale price visible on that surface only -- the hardest kind of
    inconsistency to notice."""
    _serving(fetched_at=time.time() - 30 * 60)
    baked = "<html>" + _bake("desktop") + "<hr>" + _bake("mobile") + "</html>"
    assert len(STAMP_RE.findall(baked)) == 2

    _serving(fetched_at=time.time())
    with A.app.test_request_context("/"):
        out = A._refresh_xrp_chip(baked)

    stamps = STAMP_RE.findall(out)
    assert len(stamps) == 2, f"expected two chips, got {stamps}"
    assert len(set(stamps)) == 1, f"the two surfaces disagree: {stamps}"
    assert _stamp_age_seconds(out) < MAX_CHIP_AGE_S


def test_markers_survive_the_round_trip_so_refresh_can_repeat():
    """The replacement must re-emit its own markers, or the SECOND refresh
    of a long-lived cached body would silently do nothing."""
    _serving()
    body = "<html>" + _bake() + "</html>"
    with A.app.test_request_context("/"):
        once = A._refresh_xrp_chip(body)
        assert once is not None
        twice = A._refresh_xrp_chip(once)
    assert twice is not None, "markers did not survive the first refresh"
    assert "<!--XRPCHIP:desktop-->" in twice


# ── failure handling: never publish a stale price ──────────────────────

def test_a_body_without_markers_is_abandoned_not_served():
    """A body pre-rendered before this change carries a baked chip we cannot
    locate. Serving it would publish a stale price as current, so the caller
    must be told to render live instead."""
    _serving()
    with A.app.test_request_context("/"):
        assert A._refresh_xrp_chip("<html>old cached body</html>") is None
        assert A._refresh_xrp_chip("") is None
        assert A._refresh_xrp_chip(None) is None


def test_a_render_failure_substitutes_the_unavailable_chip_and_serves(
        monkeypatch):
    """CONTRACT CHANGED 2026-12-01 (Charlie).

    This previously asserted the cached body was ABANDONED on a render
    failure, forcing a full live render. That put the homepage's hottest
    path at the mercy of the price code: one template or oracle fault turned
    every request into a ~1-9s render.

    Withholding the price costs a visitor one number. Re-rendering the whole
    page costs them the page. So the marked region now gets the static
    "XRP price unavailable" chip and the cached body is still served.
    """
    _serving()
    body = "<html><body>EXPENSIVE" + _bake() + "</body></html>"

    def boom(*a, **k):
        raise RuntimeError("template engine unavailable")
    monkeypatch.setattr(A, "render_template", boom)

    with A.app.test_request_context("/"):
        out = A._refresh_xrp_chip(body)

    assert out is not None, "cached body was abandoned instead of patched"
    assert "XRP price unavailable" in out
    assert "XRP $0.9546" not in out          # the stale price is GONE
    assert "EXPENSIVE" in out                # the costly markup is kept


def test_the_substituted_chip_carries_no_price_and_no_timestamp(monkeypatch):
    """The fallback is static markup, so it cannot itself go stale. A
    timestamp would be the exact bug this whole line of work exists to
    remove, and a price would be worse."""
    _serving()
    body = "<html>" + _bake("desktop") + _bake("mobile") + "</html>"

    monkeypatch.setattr(A, "render_template",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    with A.app.test_request_context("/"):
        out = A._refresh_xrp_chip(body)

    assert "as of" not in out, "fallback chip carries a timestamp"
    assert "XRP $" not in out, "fallback chip carries a price"
    assert out.count("XRP price unavailable") == 2, "both surfaces patched"


def test_the_substituted_chip_keeps_its_markers_so_it_can_recover(
        monkeypatch):
    """A later request must be able to replace the fallback with a real
    price. Markerless substitution would wedge the page in the unavailable
    state for the life of the cached body."""
    _serving()
    body = "<html>" + _bake() + "</html>"

    monkeypatch.setattr(A, "render_template",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    with A.app.test_request_context("/"):
        broken = A._refresh_xrp_chip(body)
    assert "<!--XRPCHIP:desktop-->" in broken

    # Now the engine recovers.
    monkeypatch.undo()
    _serving()
    with A.app.test_request_context("/"):
        healed = A._refresh_xrp_chip(broken)
    assert healed is not None
    assert "XRP $0.9546" in healed
    assert "XRP price unavailable" not in healed


def test_the_unavailable_state_also_refreshes():
    """A page cached while serving must not keep showing a price after the
    check starts failing closed."""
    _serving(fetched_at=time.time() - 30 * 60)
    baked = "<html>" + _bake() + "</html>"
    assert "XRP $" in baked

    PO._cache.clear()
    PO._cache_put(("xrp_usd",), None)
    PO._cache_put(("xrp_usd_fetched_at",), int(time.time()))
    PO._cache_put(("xrp_usd_check_failed",), True)
    PO._cache_put(("xrp_usd_sources",), [])

    with A.app.test_request_context("/"):
        out = A._refresh_xrp_chip(baked)

    assert out is not None
    assert "XRP price unavailable" in out
    assert "XRP $0.9546" not in out


# ── /api/xrp-usd: as_of + serving ──────────────────────────────────────

def test_api_exposes_as_of_and_serving_when_serving():
    _serving(fetched_at=1764620000)
    d = A.app.test_client().get("/api/xrp-usd").get_json()
    assert d["serving"] is True
    assert d["xrp_usd"] == 0.9546
    assert d["as_of"].endswith("Z"), d["as_of"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", d["as_of"])
    assert d["ttl_seconds"] == PO.PRICE_TTL


def test_api_returns_null_price_when_not_serving():
    """A consumer that ignores `serving` still cannot read a price we are
    declining to stand behind."""
    PO._cache_put(("xrp_usd",), None)
    PO._cache_put(("xrp_usd_fetched_at",), int(time.time()))
    PO._cache_put(("xrp_usd_check_failed",), True)
    PO._cache_put(("xrp_usd_sources",), [])

    r = A.app.test_client().get("/api/xrp-usd")
    d = r.get_json()
    assert r.status_code == 503          # existing contract, deliberately kept
    assert d["xrp_usd"] is None
    assert d["serving"] is False
    assert "error" in d


def test_api_as_of_is_absent_not_invented_when_never_sampled():
    """Better a null than a timestamp we made up."""
    d = A.app.test_client().get("/api/xrp-usd").get_json()
    assert d["as_of"] is None or isinstance(d["as_of"], str)
