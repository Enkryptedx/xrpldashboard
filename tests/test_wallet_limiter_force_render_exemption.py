"""The /wallet 4-per-minute limiter exempts the WALKER, never a visitor.

WHAT THIS CLOSES
----------------
#249 made `wallet_summary_walker` set `app.WALLET_FORCE_RENDER` so its own
render can never be served from the `wallet_summary` row it is about to
overwrite (the 74-day read-back loop). That worked, and it moved every warm
request off the cache fast path onto the LIVE path -- which sits BELOW
`@limiter.limit("4 per minute")`. So the walker spent its per-IP budget on
four wallets per tick and 18 of 22 rows stayed stale. It failed safely (the
walker refuses to persist a 429 body rather than caching an error page), but
nothing regenerated.

THE DESIGN DECISION THIS FILE DEFENDS (Charlie, 2026-12-06)
-----------------------------------------------------------
The exemption is keyed on the in-process `WALLET_FORCE_RENDER` flag, **NOT**
on the client IP. An IP-based exemption (`127.0.0.1` / `localhost`) is the
obvious-looking version and it is WRONG: relay and tunnel traffic can arrive
at this app AS localhost, so exempting that IP would unthrottle real
visitors and hand the 2026-11-23 scraper back the render tail that made
/healthz miss two probes. `WALLET_FORCE_RENDER` is a module global the
walker sets in its own process; no header, query param or body can reach it.

So: this must not be "simplified" later into an IP check. The
localhost-is-still-limited test below is the one that would catch that.

THE NEGATIVE ARMS ARE THE POINT
-------------------------------
An exemption is only as good as the proof it does not leak. Four arms:
  * an external IP is still cut off at 4/min                (test 1, 2)
  * a request ARRIVING AS 127.0.0.1 is still cut off        (test 3) <- not IP-keyed
  * a request cannot flip the flag itself                   (test 6, 7)
  * exempt requests deduct NOTHING, and the limit is back the instant the
    walker clears the flag                                  (test 5)

Hermetic: no database, no network. Two mechanisms, both of which reach the
limiter (it deducts before the view runs, so neither needs a real render):
  * an invalid address -> the route's branded 404 short-circuit;
  * a valid address with `_wallet_live_render` / `read_wallet_summary`
    stubbed -> the real code path the walker drives, without the fan-out.

Bucket hygiene: `storage_uri="memory://"` persists for the whole process and
the window is a full minute, so every test below uses its OWN client IP.
"""
from __future__ import annotations

import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import app as app_module  # noqa: E402

# A real, well-formed XRPL address (Bitstamp cold wallet) -- the shape a
# scraper actually requests, so the limited arms are not proven only on the
# validation short-circuit.
VALID_ADDR = "rEhxGqkqPPSxQ3P25J66ft5TwpzV14k2de"
INVALID_ADDR = "zzz-not-an-xrpl-address"

LIMIT_PER_MINUTE = 4


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


@pytest.fixture
def stub_render(monkeypatch):
    """Make a valid-address render cheap: no RPC fan-out, no DB.

    raising=True (the default) on purpose -- if either name is renamed, this
    must fail loudly rather than silently reaching the live node.
    """
    monkeypatch.setattr(app_module, "_wallet_live_render",
                        lambda a: "<html>stub render</html>")
    monkeypatch.setattr(app_module.db, "read_wallet_summary",
                        lambda a: (None, None, None))


def _get(client, ip, addr=INVALID_ADDR):
    """One request from `ip`. CF-Connecting-IP is what _client_ip_key reads
    first, so it is how we pin a bucket per test."""
    return client.get(f"/wallet/{addr}", headers={"CF-Connecting-IP": ip})


def _codes(client, ip, n, addr=INVALID_ADDR):
    return [_get(client, ip, addr).status_code for _ in range(n)]


# ── 1-2. NEGATIVE: an external request is STILL limited at 4/min ─────────

def test_external_request_is_still_limited_at_four_per_minute(client, stub_render):
    """THE NEGATIVE PROOF, on the path a scraper actually uses: a valid
    address, the live render reached, the flag at its serving default."""
    assert app_module.WALLET_FORCE_RENDER is False, \
        "the serving default must be False; a True default would exempt the world"

    codes = _codes(client, "198.51.100.11", LIMIT_PER_MINUTE + 2, addr=VALID_ADDR)
    allowed = codes[:LIMIT_PER_MINUTE]
    blocked = codes[LIMIT_PER_MINUTE:]

    assert all(c != 429 for c in allowed), \
        f"the first {LIMIT_PER_MINUTE} must be served, got {codes}"
    assert all(c == 429 for c in blocked), \
        f"request {LIMIT_PER_MINUTE + 1} onward must be 429, got {codes}"


def test_external_request_is_limited_on_the_404_path_too(client):
    """Same cap, no stubs at all -- the limiter deducts before the view, so
    even a malformed address cannot be used to pump the live path."""
    codes = _codes(client, "198.51.100.12", LIMIT_PER_MINUTE + 1)
    assert codes[:LIMIT_PER_MINUTE] == [404] * LIMIT_PER_MINUTE, codes
    assert codes[-1] == 429, codes


# ── 3. NEGATIVE: the exemption is NOT keyed on the IP ────────────────────

def test_a_request_arriving_as_localhost_is_still_limited(client, stub_render):
    """THE DISCRIMINATING TEST vs the rejected design.

    Relay/tunnel traffic can arrive at this app with remote_addr 127.0.0.1.
    Had the exemption been keyed on that IP -- the obvious-looking version --
    this would pass 6 requests instead of cutting off at 4, and real
    visitors behind the relay would be unthrottled.

    No CF-Connecting-IP header, so _client_ip_key falls back to remote_addr,
    which the test client sets to 127.0.0.1.
    """
    codes = [client.get(f"/wallet/{VALID_ADDR}").status_code
             for _ in range(LIMIT_PER_MINUTE + 2)]
    assert codes[-1] == 429, \
        f"localhost must NOT be exempt -- an IP-keyed exemption got in: {codes}"
    assert 429 not in codes[:LIMIT_PER_MINUTE], codes


# ── 4. POSITIVE: the walker's own render is exempt ───────────────────────

def test_the_walker_is_exempt_while_the_flag_is_set(client, stub_render, monkeypatch):
    """THE DISCRIMINATING CASE AGAINST PRE-CHANGE CODE. Without exempt_when
    the 5th of these is a 429 and the walker stalls at 4 wallets a tick.

    The flag is set the way the walker sets it: on the module, in-process.
    """
    monkeypatch.setattr(app_module, "WALLET_FORCE_RENDER", True)
    codes = _codes(client, "198.51.100.13", 10, addr=VALID_ADDR)
    assert 429 not in codes, \
        f"the walker must be able to warm more than {LIMIT_PER_MINUTE} wallets: {codes}"
    assert len(codes) == 10


def test_the_exemption_is_evaluated_per_request_not_captured_at_import(
        client, stub_render, monkeypatch):
    """A captured value (`exempt_when=lambda f=FLAG: f`) would freeze the
    answer at import time, when the flag is always False -- the exemption
    would then never fire and the walker would still stall."""
    assert app_module._wallet_warm_exempt() is False
    monkeypatch.setattr(app_module, "WALLET_FORCE_RENDER", True)
    assert app_module._wallet_warm_exempt() is True, \
        "the callable must read the module global at call time"


# ── 5. NEGATIVE: exempt requests deduct nothing, and the cap comes back ──

def test_exempt_requests_deduct_nothing_and_the_cap_returns(
        client, stub_render, monkeypatch):
    """The walker clears the flag when it is done (#249). The very next
    external request on the SAME bucket must get the full 4 again -- if
    exempt hits had been deducted, fewer than 4 would be served -- and the
    5th must still be cut off.
    """
    ip = "198.51.100.14"

    monkeypatch.setattr(app_module, "WALLET_FORCE_RENDER", True)
    warm = _codes(client, ip, 8, addr=VALID_ADDR)
    assert 429 not in warm, warm

    # The walker finishes and restores the flag.
    monkeypatch.setattr(app_module, "WALLET_FORCE_RENDER", False)
    after = _codes(client, ip, LIMIT_PER_MINUTE + 1, addr=VALID_ADDR)
    assert 429 not in after[:LIMIT_PER_MINUTE], \
        f"exempt hits were deducted from the visitor's bucket: {after}"
    assert after[-1] == 429, f"the cap must return with the flag: {after}"


# ── 6-7. NEGATIVE: a request cannot reach the flag ───────────────────────

def test_no_request_input_can_force_the_exemption(client, stub_render):
    """The flag is in-process only. Try the shapes an attacker would reach
    for; every one of them must still be cut off at 4/min."""
    attempts = [
        {"headers": {"CF-Connecting-IP": "198.51.100.15",
                     "X-Wallet-Force-Render": "1"}},
        {"headers": {"CF-Connecting-IP": "198.51.100.15",
                     "X-Walker": "wallet_summary_walker"}},
        {"headers": {"CF-Connecting-IP": "198.51.100.15",
                     "X-Forwarded-For": "127.0.0.1"}},
        {"headers": {"CF-Connecting-IP": "198.51.100.15"},
         "query_string": {"force_render": "1"}},
        {"headers": {"CF-Connecting-IP": "198.51.100.15"},
         "query_string": {"WALLET_FORCE_RENDER": "true"}},
    ]
    codes = [client.get(f"/wallet/{VALID_ADDR}", **kw).status_code
             for kw in attempts]
    assert codes[-1] == 429, \
        f"a request-supplied input bought extra budget: {codes}"


def test_the_flag_is_never_assigned_from_request_data():
    """Source-level: the only writer is the walker. A `request.`-derived
    assignment would turn the exemption into a public switch."""
    src = open(os.path.join(_REPO, "app.py"), encoding="utf-8").read()
    assert "WALLET_FORCE_RENDER = False" in src, "the serving default must be False"
    for forbidden in (
        "WALLET_FORCE_RENDER = request",
        "WALLET_FORCE_RENDER = bool(request",
        'WALLET_FORCE_RENDER = request.args',
    ):
        assert forbidden not in src, forbidden
    # Exactly one assignment in app.py: the module default.
    assert src.count("WALLET_FORCE_RENDER = ") == 1, \
        "app.py must assign the flag once, as the default"


# ── the wiring, pinned at source ─────────────────────────────────────────

def test_the_decorator_declares_the_rate_and_the_exemption():
    """Pinned together on purpose: this decorator is the only thing between
    one IP and a worker's whole thread pool, so neither a loosened rate nor
    a widened exemption may land silently.

    (Also pinned in tests/test_wallet_concurrency_cap.py, which predates the
    exemption; both were updated in this commit.)
    """
    import inspect
    src = inspect.getsource(app_module)
    assert ('@limiter.limit("4 per minute", exempt_when=_wallet_warm_exempt)\n'
            'def wallet(address):') in src


def test_the_exemption_is_not_keyed_on_an_ip():
    """The regression this file exists for: do not 'simplify' the flag into
    a localhost check."""
    import inspect
    body = inspect.getsource(app_module._wallet_warm_exempt)
    code = "\n".join(ln for ln in body.splitlines()
                     if not ln.strip().startswith("#"))
    code = code.split('"""')[0] + code.split('"""')[-1]
    for ip_ish in ("127.0.0.1", "remote_addr", "localhost", "CF-Connecting-IP"):
        assert ip_ish not in code, \
            f"the exemption must not consult {ip_ish}; relay traffic arrives as localhost"
    assert "WALLET_FORCE_RENDER" in code
