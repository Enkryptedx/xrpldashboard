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


# ── the split-brain gate: Mac renders, Render serves ───────────────────

def test_walker_refuses_to_render_when_the_mac_lags_render(monkeypatch):
    """THE SPLIT-BRAIN. The walker renders on the Mac; Render serves the
    pages. If the Mac checkout lags, the walker persists OLD-CODE HTML
    stamped with the Mac's SHA, Render sees a mismatch on EVERY row,
    invalidates all of them, and renders inline on every visit -- a sub-ms
    cache becomes an 8s cold render for every visitor. Refusing is strictly
    better: the cache goes stale and says why."""
    monkeypatch.setattr(W, "_local_sha", lambda: "aaaaaaaaaaaa")
    monkeypatch.setattr(W, "_served_sha", lambda: "bbbbbbbbbbbb")
    msg, sha = W._verify_build_match()
    assert sha is None, "must not hand back a SHA to stamp"
    assert "build_mismatch" in msg
    assert "aaaaaaaaaaaa" in msg and "bbbbbbbbbbbb" in msg, \
        "the report must name BOTH sides so the lag is actionable"


@pytest.mark.parametrize("local,served", [
    (None, "bbbbbbbbbbbb"),   # git unavailable
    ("aaaaaaaaaaaa", None),   # healthz unreachable
    (None, None),
])
def test_walker_refuses_when_the_build_cannot_be_verified(monkeypatch, local, served):
    """Unverifiable is a refusal, not a pass. Rendering blind is how old-code
    HTML gets into the cache in the first place."""
    monkeypatch.setattr(W, "_local_sha", lambda: local)
    monkeypatch.setattr(W, "_served_sha", lambda: served)
    msg, sha = W._verify_build_match()
    assert sha is None
    assert "build_unverifiable" in msg


def test_walker_proceeds_when_both_sides_agree(monkeypatch):
    monkeypatch.setattr(W, "_local_sha", lambda: "abc123abc123")
    monkeypatch.setattr(W, "_served_sha", lambda: "abc123abc123")
    msg, sha = W._verify_build_match()
    assert msg is None
    assert sha == "abc123abc123", "the verified SHA is what gets stamped"


def test_the_stamp_never_comes_from_render_git_commit():
    """RENDER_GIT_COMMIT is a Render PLATFORM variable and is UNSET on the
    Mac. The first version of this stamp read it there, so _DEPLOY_SHA was
    always None, every row got deploy_sha NULL, and the build-keyed
    invalidation silently never fired."""
    src = open(os.path.join(_REPO, "wallet_summary_walker.py"),
               encoding="utf-8").read()
    # Assert on USAGE, not the bare name: this module's own comment explains
    # why RENDER_GIT_COMMIT must not be read here, and a bare substring check
    # flags the very prose documenting the fix -- the count-your-own-matches
    # trap that already bit test_units_collector_reads_our_own_node.
    for usage in ('environ.get("RENDER_GIT_COMMIT")',
                  "environ.get('RENDER_GIT_COMMIT')"):
        assert usage not in src, (
            "the walker must derive its SHA from the local checkout and "
            "verify it against /healthz, never read a Render-only env var")
    assert "_verify_build_match" in src


def test_the_gate_runs_before_any_render():
    src = open(os.path.join(_REPO, "wallet_summary_walker.py"),
               encoding="utf-8").read()
    i_gate = src.index("_verify_build_match()")
    i_select = src.index("addrs = _select_addresses()")
    assert i_gate < i_select, "the build gate must precede address selection"


# ── the healthz fetch must trust certifi, and must never swallow why ─────

def test_healthz_fetch_uses_certifis_ca_bundle():
    """THE LIVE FAILURE (2026-12-06). The walker reported
    `build_unverifiable render=None` on every 5-minute tick. Cause:

        URLError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
        unable to get local issuer certificate (_ssl.c:1081)

    This interpreter is the python.org framework build whose "Install
    Certificates.command" was never run, so ssl.create_default_context()
    loads ZERO CAs and every in-process HTTPS call fails -- while curl, using
    the system trust store, succeeds against the same URL. Same defect and
    same fix as #235 (tunnel canary sig probe).
    """
    import ssl as _ssl
    ctx = W._tls_context()
    assert isinstance(ctx, _ssl.SSLContext), (
        "the probe must build an explicit context; the interpreter default "
        "loads no CAs on this host")
    # A context from certifi's bundle has real CAs loaded; the broken default
    # has none. That count is the difference between working and not.
    assert len(ctx.get_ca_certs()) > 0, "context loaded zero CA certificates"


def test_the_fetch_passes_the_context_to_urlopen():
    src = open(os.path.join(_REPO, "wallet_summary_walker.py"),
               encoding="utf-8").read()
    assert "context=_tls_context()" in src, (
        "building a context is useless unless urlopen is given it")
    assert "import certifi" in src


def test_a_transport_failure_is_reported_not_swallowed(monkeypatch):
    """SILENCE NOTHING. The first version had a bare `except Exception:
    return None`, so the alert said `render=None` and named no cause -- which
    is why this took a live investigation rather than reading the message."""
    def _boom(*_a, **_k):
        raise OSError("[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer")
    monkeypatch.setattr(W, "urlopen", _boom)
    W._LAST_SHA_ERROR["served"] = None
    assert W._served_sha() is None
    err = W._LAST_SHA_ERROR["served"]
    assert err and "OSError" in err and "CERTIFICATE_VERIFY_FAILED" in err


def test_the_refusal_message_carries_the_cause(monkeypatch):
    monkeypatch.setattr(W, "_local_sha", lambda: "abc123abc123")
    def _no_sha():
        W._LAST_SHA_ERROR["served"] = "OSError: CERTIFICATE_VERIFY_FAILED"
        return None
    monkeypatch.setattr(W, "_served_sha", _no_sha)
    msg, sha = W._verify_build_match()
    assert sha is None
    assert "build_unverifiable" in msg
    assert "CERTIFICATE_VERIFY_FAILED" in msg, (
        "the operator must be able to act on the alert without reproducing it")


def test_a_200_without_a_commit_key_is_distinguished_from_a_transport_error(monkeypatch):
    """'healthz answered but had no commit' and 'could not reach healthz' are
    different faults and must not read the same."""
    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"status":"ok"}'
    monkeypatch.setattr(W, "urlopen", lambda *_a, **_k: _R())
    W._LAST_SHA_ERROR["served"] = None
    assert W._served_sha() is None
    err = W._LAST_SHA_ERROR["served"]
    assert "no usable 'commit' key" in err
    assert "CERTIFICATE" not in err


def test_the_gate_still_refuses_so_the_alert_persists(monkeypatch):
    """The fix must not quieten the gate: an unverifiable build is still a
    refusal, so the walker keeps alarming until the fetch genuinely works."""
    monkeypatch.setattr(W, "_local_sha", lambda: "abc123abc123")
    monkeypatch.setattr(W, "_served_sha", lambda: None)
    msg, sha = W._verify_build_match()
    assert sha is None and "refusing to render" in msg


# ── no runtime ALTER (migrate-before-deploy) ─────────────────────────

def test_no_runtime_alter_anywhere():
    """init_schema/ALTER at runtime is barred against prod: migrate first,
    then deploy. An ALTER on a hot request path is the worst case."""
    for fn in ("db.py", "wallet_summary_walker.py"):
        src = open(os.path.join(_REPO, fn), encoding="utf-8").read()
        assert "ensure_wallet_summary_deploy_sha" not in src, fn
        assert "ADD COLUMN IF NOT EXISTS deploy_sha" not in src, fn


def test_the_migration_file_exists_and_adds_the_column():
    p = os.path.join(_REPO, "migrations",
                     "2026_12_06_wallet_summary_deploy_sha.sql")
    assert os.path.exists(p), "deploy_sha must ship as a migration file"
    sql = open(p, encoding="utf-8").read()
    assert "ALTER TABLE wallet_summary" in sql
    assert "ADD COLUMN IF NOT EXISTS deploy_sha" in sql


def test_both_sides_tolerate_the_column_being_absent():
    """The code may deploy before the migration is applied, so it must work
    (inert) without the column rather than erroring on every wallet page."""
    dbsrc = open(os.path.join(_REPO, "db.py"), encoding="utf-8").read()
    assert "_WALLET_SUMMARY_HAS_DEPLOY_SHA" in dbsrc
    wsrc = open(os.path.join(_REPO, "wallet_summary_walker.py"),
                encoding="utf-8").read()
    assert "information_schema.columns" in wsrc
    assert "has_sha" in wsrc, "persist must branch on column presence"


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
    # The column arrives via a migration, NOT a runtime ALTER, so the helper
    # that used to create it on the fly must be gone -- asserting it exists
    # was left over from the first version of this PR.
    assert "ensure_wallet_summary_deploy_sha" not in src
