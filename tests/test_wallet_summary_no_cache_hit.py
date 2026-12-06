"""wallet_summary_walker must never persist a cache hit.

THE LOOP THIS CLOSES
--------------------
`/wallet/<addr>` returns the stored `wallet_summary.body_html` whenever it is
under 30 minutes old (app.py ~9953). `wallet_summary_walker` drives that same
route through `test_client()` and writes the response back to the same row,
every 5 minutes — so the row was never older than 30 minutes and the walker
was reading its own output and re-saving it.

Measured on 2026-12-06: HTML first rendered 2026-09-23 had been copying
itself forward for 74 days. A row written at 13:09:42Z — 45 minutes AFTER the
#247 deploy, by a fresh process — still carried the owner-name leak and still
differed from a true render by 5,701 bytes. #227's `.cp-stat` work was
measurably absent (cached 13 and 11 occurrences vs 15 fresh).

Two reasons it stayed invisible:

  1. `_render_wallet` already claimed "cache bypass", but it only cleared
     `wallet_data._cache` — the DATA cache, not the `wallet_summary` row the
     route actually serves. A bypass that bypassed the wrong layer.
  2. Invalidation was keyed on AGE. Age can never detect a code change: the
     walker refreshes every 5 minutes, so a 30-minute window is always
     "fresh" and a deploy's template fixes never land.

So the fix is both halves — force a true render, and key staleness to the
build via `deploy_sha`. These tests fail if either half regresses.

Hermetic: no database, no network, no live app. The render guard is exercised
with a fake app whose client returns a cache-hit response.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import wallet_summary_walker as W  # noqa: E402


class _Resp:
    def __init__(self, status=200, headers=None, data=b"<html>fresh</html>"):
        self.status_code = status
        self.headers = headers or {}
        self.data = data


class _Client:
    def __init__(self, resp): self._resp = resp
    def get(self, _path): return self._resp


class _App:
    """Stands in for the app module the walker drives."""
    def __init__(self, resp):
        self.app = type("A", (), {"test_client": lambda _s: _Client(resp)})()
        self.WALLET_FORCE_RENDER = False


# ── the guard: a cache hit must never be persisted ───────────────────────

def test_walker_refuses_to_persist_a_cache_hit():
    """THE REGRESSION GUARD. X-Wallet-Cache is the route's own marker that it
    served the stored copy. If the walker ever accepts that response, the
    read-back loop is back and 74 days of drift start accumulating again."""
    app = _App(_Resp(headers={"X-Wallet-Cache": "wallet_summary age=12s gen_ms=3"}))
    with pytest.raises(RuntimeError) as e:
        W._render_wallet(app, "rUzWJkXyEtT8ekSS")
    msg = str(e.value)
    assert "CACHE HIT" in msg
    assert "refusing to persist" in msg


def test_walker_accepts_a_genuine_render():
    """The guard must not block the normal path."""
    app = _App(_Resp(data=b"<html>real</html>"))
    body, gen_ms = W._render_wallet(app, "rUzWJkXyEtT8ekSS")
    assert body == b"<html>real</html>"
    assert isinstance(gen_ms, int)


def test_walker_sets_the_force_render_flag_before_rendering():
    """Clearing wallet_data._cache is not enough -- that is the data cache,
    not the wallet_summary row the route serves."""
    writes = []

    class _Probe(_App):
        @property
        def WALLET_FORCE_RENDER(self): return writes[-1] if writes else False
        @WALLET_FORCE_RENDER.setter
        def WALLET_FORCE_RENDER(self, v): writes.append(v)

    app = _Probe(_Resp())
    W._render_wallet(app, "rAddr")
    # Record EVERY write: __init__ sets False first, so latching only the
    # first value hides the walker's True (my own first version of this test
    # failed for exactly that reason).
    assert True in writes, f"walker never forced a true render; writes={writes}"
    assert writes[-1] is False, "flag must be cleared again afterwards"


def test_walker_clears_the_flag_after_rendering():
    """Leaving it set would make every later request in the process skip the
    fast path, which is the opposite failure."""
    app = _App(_Resp())
    W._render_wallet(app, "rAddr")
    assert app.WALLET_FORCE_RENDER is False


# ── the wiring, asserted at source ───────────────────────────────────────

def test_route_consults_the_flag_before_reading_the_cache():
    src = open(os.path.join(_REPO, "app.py"), encoding="utf-8").read()
    assert "WALLET_FORCE_RENDER" in src
    i_flag = src.index("if WALLET_FORCE_RENDER")
    i_read = src.index("else db.read_wallet_summary(address)")
    assert i_flag < i_read, "the flag must be consulted before the cache read"
    # Module-level flag, never a request-controlled input: an external caller
    # must not be able to force an uncapped live render.
    assert "request.headers.get(\"X-Walker" not in src
    assert "WALLET_FORCE_RENDER = False" in src


def test_persisted_rows_record_the_deploy_sha():
    src = open(os.path.join(_REPO, "wallet_summary_walker.py"),
               encoding="utf-8").read()
    assert "deploy_sha" in src
    assert "_DEPLOY_SHA" in src
    assert "deploy_sha = EXCLUDED.deploy_sha" in src


def test_a_row_from_another_build_is_treated_as_stale():
    src = open(os.path.join(_REPO, "db.py"), encoding="utf-8").read()
    assert "row_sha != _cur_sha" in src, (
        "read_wallet_summary must treat a row rendered by a different build "
        "as stale; AGE alone cannot detect a code change"
    )
    assert "ensure_wallet_summary_deploy_sha" in src
