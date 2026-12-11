"""The owner's name must not be served except as a deliberate authorship marker.

WHY
---
On 2026-12-06 prod served the owner's name and internal rulings to every
visitor: /amendments x4, /contact x3, /registry/taxonomy x7 (one legitimate),
all from developer comments inside <style> blocks, <script> blocks, static
assets and a markdown doc rendered as a page. The pre-existing owner-name
tests passed the whole time, because they did not check everything we serve.

This test covers EVERY served surface: rendered routes, static assets,
markdown-rendered pages, /.well-known files and public JSON/API responses.

ALLOWLIST IS MARKER-BASED, NOT ROUTE-BASED (Charlie ruling 2026-12-06).
A route-level exemption for /about would have hidden 7 real leaks on that one
page, since it carries both the deliberate byline and internal notes. Only
the exact agreed authorship markers are permitted, anywhere they appear.
"""
from __future__ import annotations

import os
import re
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

# ONE SOURCE OF TRUTH (Charlie 2026-12-10). These constants moved to
# content_policy.py verbatim so the nightly Layer 1 audit and this CI guard
# cannot drift to different policies. Every assertion below is unchanged --
# only the storage location of the constants moved.
from content_policy import (  # noqa: E402
    AUTHORSHIP_MARKERS,
    OWNER_PATTERNS,
    PUBLIC_ROUTES,
    STATIC_TEXT_SUFFIXES,
    owner_name_leaks as _leaks,
)

__all__ = ["AUTHORSHIP_MARKERS", "OWNER_PATTERNS", "PUBLIC_ROUTES",
           "STATIC_TEXT_SUFFIXES"]


# ── hermetic route driving (Charlie 2026-12-10) ──────────────────────────
# This file used to run only by hand, because driving 24 routes reached the
# live XRPL node. It is now in CI with NO DB and NO network.
#
# PER-CALL-SITE STUBS, NOT A BLANKET MOCK. conftest.py's own header carries
# the standing rule: "introduce monkeypatch fixtures per call site rather
# than a blanket mock" -- a blanket transport mock would also hide a real
# regression. The two call sites below are the ONLY ones these 24 routes
# reach, measured at e8103b7 on 2026-12-10 with a socket-level probe:
#
#   sovereign_tunnel_client.SovereignFetcher._try_public / _try_tunnel
#        -> s1.ripple.com:51234                     26 of 32 attempts
#   xrpl_client._post_rpc  (also the body of _probe_local)
#        -> s1.ripple.com:51234                      4 of 32 attempts
#   price_oracle._amm_fetch_blocking  (via _pool_verdict x4 pools)
#        -> s1.ripple.com:51234                      4 of 32 attempts
#   network_state._fetch_unl
#        -> vl.ripple.com:443, unl.xrpl.foundation:443      2 attempts
#
# The xrpl_client path is the one worth knowing about: it runs inside an
# xrpl-py thread-pool worker (thread "asyncio_0"), so its traceback holds
# NO repo frames at all -- a stack-filtering probe reports the call site as
# "?" and a grep for fetchers in app.py never finds it. It was located only
# because the socket sentinel below failed the test and forced the question.
# Stub it at _post_rpc: that is the single transport chokepoint, so one
# patch covers both direct calls and _probe_local.
#
# `import app` itself makes ZERO network calls on this tree (same probe,
# with a positive control proving the probe was not vacuous), so nothing
# needs stubbing before the import. An older note claiming six import-time
# s1.ripple.com POSTs is stale -- those calls are route-time now.
#
# Both stubs return the TOTAL-FAILURE shape rather than canned ledger data,
# deliberately: these routes are wrapped to degrade instead of 500 when the
# node is unreachable, and that resilience is exactly what CI should hold.
# No fake fixture data can drift out of sync with the real node either.
#
# raising=True on every setattr (ci skill rule): if one of these targets is
# renamed, the patch FAILS LOUDLY instead of silently no-op'ing and letting
# a "hermetic" test reach the live node.

_NET_ATTEMPTS: list = []

# Routes that do not return 200 even on a healthy server. Pinned, not
# skipped: the previous `pytest.skip` on 301/302/404 meant a route that
# silently started 404ing stopped being checked at all, which is how
# /agents.json went unchecked (it was never a served path -- see
# content_policy.PUBLIC_ROUTES). An error page is still bytes we serve to
# the public, so its body is leak-checked too; only the status is pinned.
_EXPECTED_NON_200 = {
    "/check.json": 400,                          # needs ?q=; bare form is 400 by design
    "/.well-known/verified-tokens.json": 404,    # no signed manifest in a fresh checkout
}

# Routes whose real response is legitimately shorter than the vacuity floor.
# Each must still prove it is a REAL response by carrying a known marker, so
# "tiny" never degenerates into "empty".
_SMALL_BODY_MARKER = {
    "/check.json": "no query provided",
}


@pytest.fixture(scope="module")
def client():
    """Flask test client with the 24 routes' only two network call sites
    stubbed, plus a fail-closed socket sentinel behind them."""
    import app as app_module                      # proven network-free at import
    import network_state
    import price_oracle
    import socket
    import sovereign_tunnel_client as stc
    import xrpl_client as xc

    mp = pytest.MonkeyPatch()

    # ---- call site 1: every route-level XRPL RPC funnels through these ----
    mp.setattr(stc.SovereignFetcher, "_try_tunnel",
               lambda self, payload: (None, "stubbed_no_network_in_ci"),
               raising=True)
    mp.setattr(stc.SovereignFetcher, "_try_public",
               lambda self, payload: None, raising=True)

    # ---- call site 2: xrpl-py client, reached from a thread-pool worker ----
    # ConnectionError is the shape the cascade already handles (it reports
    # "unreachable:ConnectionError"), so the degrade path is the real one.
    def _no_rpc(url, req):
        raise ConnectionError("stubbed_no_network_in_ci")
    mp.setattr(xc, "_post_rpc", _no_rpc, raising=True)
    mp.setattr(xc, "_probe_local",
               lambda: (False, "stubbed_no_network_in_ci"), raising=True)
    # a cached "ok" from an earlier import would skip the probe entirely
    mp.setitem(xc._health, "checked_at", 0.0)
    mp.setitem(xc._health, "ok", False)
    mp.setitem(xc._health, "reason", "stubbed_no_network_in_ci")

    # ---- call site 3: AMM pool health, reached on EVERY page ----
    # price_oracle._pool_verdict runs for 4 pools from the inject_xrp_usd
    # CONTEXT PROCESSOR (app.py:1929), so it fires on every rendered route,
    # not just the homepage. It resolves DNS inside an xrpl-py thread-pool
    # worker, which is why its traceback carries no repo frames; it was
    # located by dumping the MAIN thread's stack while the executor thread
    # was in getaddrinfo. Raising here lands in _pool_verdict's own
    # "pool request failed" verdict, which is the real degrade path.
    def _no_amm(currency, issuer):
        raise ConnectionError("stubbed_no_network_in_ci")
    mp.setattr(price_oracle, "_amm_fetch_blocking", _no_amm, raising=True)

    # ---- call site 4: the two published UNL blobs ----
    mp.setattr(network_state, "_fetch_unl",
               lambda url: (None, "stubbed_no_network_in_ci"), raising=True)

    # ---- fail-closed sentinel: catches any NEW call site a future change
    # introduces, instead of letting it quietly reach the internet. It only
    # ever raises and records; it silences nothing.
    def _blocked(kind):
        def _raise(*args, **kwargs):
            _NET_ATTEMPTS.append((kind, args[:1]))
            raise OSError(f"hermetic CI guard: {kind} attempted {args[:1]!r}")
        return _raise

    mp.setattr(socket, "create_connection", _blocked("create_connection"),
               raising=True)
    mp.setattr(socket, "getaddrinfo", _blocked("getaddrinfo"), raising=True)
    mp.setattr(socket.socket, "connect", _blocked("socket.connect"),
               raising=True)

    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c
    mp.undo()


def test_the_hermetic_guard_is_not_vacuous(client):
    """Positive control. "Zero network attempts" is worthless evidence unless
    the sentinel demonstrably catches one, so make it catch one on purpose.
    This is the same control that validated the probe behind the stubs."""
    import socket
    before = len(_NET_ATTEMPTS)
    with pytest.raises(OSError):
        socket.create_connection(("s1.ripple.com", 51234), timeout=1)
    assert len(_NET_ATTEMPTS) == before + 1, (
        "the socket sentinel did not record a deliberate connection attempt, "
        "so every 'no network' assertion in this file is vacuous")
    del _NET_ATTEMPTS[before:]       # don't leave the control in the ledger


@pytest.mark.parametrize("route", PUBLIC_ROUTES)
def test_no_owner_name_on_public_route(client, route):
    """Rendered routes, markdown pages, /.well-known and public JSON."""
    before = len(_NET_ATTEMPTS)
    resp = client.get(route)

    # Hermetic: this route must not have touched the network at all.
    assert len(_NET_ATTEMPTS) == before, (
        f"{route} attempted {len(_NET_ATTEMPTS) - before} network call(s) "
        f"despite the stubs: {_NET_ATTEMPTS[before:]!r}. A new call site "
        f"needs its own per-call-site stub in the client fixture.")

    expected = _EXPECTED_NON_200.get(route, 200)
    assert resp.status_code == expected, (
        f"{route} -> HTTP {resp.status_code}, expected {expected}. If this "
        f"route legitimately changed status, pin it in _EXPECTED_NON_200 -- "
        f"do NOT let it skip, or it stops being leak-checked.")

    body = resp.get_data(as_text=True)
    # Vacuity guard: an empty or near-empty body would satisfy the leak
    # assertion while proving nothing about the page.
    marker = _SMALL_BODY_MARKER.get(route)
    if marker is not None:
        assert marker in body, (
            f"{route} is allowed a short body, but it must still carry "
            f"{marker!r} to prove it is a real response; got {body[:120]!r}")
    else:
        assert len(body) > 300, (
            f"{route} served only {len(body)} bytes; too small to be a real "
            f"response, so the leak check below would be vacuous.")

    found = _leaks(body)
    assert not found, (
        f"{route} serves {len(found)} non-authorship owner reference(s). "
        f"Internal notes must be Jinja {{# #}} comments, never served. "
        f"First: {found[0]!r}"
    )


def test_no_owner_name_in_served_static_assets():
    """Static files are served verbatim, so a rendered-HTML crawl misses them.
    This is how static/js/live_stream.js leaked 5 notes undetected."""
    offenders = {}
    static_dir = os.path.join(_REPO, "static")
    for root, _dirs, files in os.walk(static_dir):
        for fn in files:
            if not fn.endswith(STATIC_TEXT_SUFFIXES):
                continue
            path = os.path.join(root, fn)
            try:
                body = open(path, encoding="utf-8", errors="strict").read()
            except (UnicodeDecodeError, OSError):
                continue        # binary asset: cannot carry readable notes
            found = _leaks(body)
            if found:
                offenders[os.path.relpath(path, _REPO)] = found
    assert not offenders, f"static assets leak owner references: {offenders}"


def test_templates_keep_internal_notes_in_jinja_comments():
    """A served CSS or JS comment is public. Internal notes belong in {# #},
    which Jinja strips before the response is built."""
    offenders = {}
    tpl_dir = os.path.join(_REPO, "templates")
    for root, _dirs, files in os.walk(tpl_dir):
        for fn in files:
            if not fn.endswith(".html"):
                continue
            path = os.path.join(root, fn)
            for i, line in enumerate(open(path, encoding="utf-8"), 1):
                s = line.strip()
                if not (s.startswith("/*") or s.startswith("//")
                        or s.startswith("*") or s.startswith("<!--")):
                    continue
                if OWNER_PATTERNS.search(line) and not any(
                        a in line for a in AUTHORSHIP_MARKERS):
                    offenders.setdefault(
                        os.path.relpath(path, _REPO), []).append(i)
    assert not offenders, (
        f"templates hold owner references in SERVED comments "
        f"(convert to {{# #}}): {offenders}")


def test_the_authorship_markers_are_still_present():
    """The allowlist must not become a licence to delete the signature."""
    about = open(os.path.join(_REPO, "templates", "about.html"),
                 encoding="utf-8").read()
    assert "person-charlie" in about
    assert '"name": "Charlie Bruce"' in about
    assert "Charlie Bruce is the developer" in about
    terms = open(os.path.join(_REPO, "templates", "terms.html"),
                 encoding="utf-8").read()
    assert "operated by Charlie Bruce" in terms
    lic = open(os.path.join(_REPO, "LICENSE"), encoding="utf-8").read()
    assert "Charlie Bruce" in lic
    tax = open(os.path.join(_REPO, "docs", "registry", "taxonomy_v1.md"),
               encoding="utf-8").read()
    assert "**Primary curator:** Charlie Bruce" in tax
