"""Shared pytest fixtures, plus the no-bare-collect guard.

The Flask test client is the workhorse of the route tests — it dispatches
requests through the WSGI app without needing a live server. Network
calls (fetch_pulse_cached, etc.) hit the real XRPL nodes during tests;
that's intentional for now since cache TTLs are short and we want to
catch real upstream contract drift. If test runs become flaky or slow,
introduce monkeypatch fixtures per call site rather than a blanket mock.

THE TESTS WRITE TO WHATEVER DATABASE_URL POINTS AT. There is no test
database and no blanket mock, by the design decision above, so a run that
collects everything with the production env loaded writes production rows.
See the guard at the bottom of this file.
"""

import os

import pytest

import app as app_module
import db as db_module


@pytest.fixture
def client():
    """Flask test client. Each test gets a fresh client; app state is
    process-global so don't mutate config inside a test."""
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


# A real XRPL address that's well-known and stable: Bitstamp cold wallet.
# Used as a fixture for /wallet/<address> and as the issuer side of
# /token/<currency>/<issuer> tests so we exercise the live data paths
# rather than the validation-failure short-circuits.
@pytest.fixture
def known_wallet():
    return "rEhxGqkqPPSxQ3P25J66ft5TwpzV14k2de"


@pytest.fixture
def known_token():
    # USD issued by Bitstamp — historically the largest stablecoin on XRPL.
    return ("USD", "rvYAfWj5gh67oV6fW32ZzP3Aw4Eubs59B")


# ── production-write guard (Charlie, 2026-12-05) ─────────────────────
# db.py applies the guard at its own five connect sites. This fixture covers
# the OTHER eleven modules that call psycopg.connect directly (l1_pager,
# live_stream_relay, nft_summary_telemetry, seed_walker_scope_declarations,
# daily_twitter_post, several scripts/...), which a test can import and drive
# without ever touching db.pg_connect.
#
# session-scoped + autouse: it must be in place before any test imports a
# module that connects at import time.
@pytest.fixture(scope="session", autouse=True)
def _guard_production_writes():
    """Patch psycopg.connect so EVERY connection opened during the test
    session is read-only when it points at production.

    Reads stay allowed. Writes raise psycopg.errors.ReadOnlySqlTransaction.
    """
    try:
        import psycopg
    except Exception:  # noqa: BLE001 — no psycopg installed, nothing to guard
        yield
        return

    real_connect = psycopg.connect

    def _guarded_connect(conninfo="", **kwargs):
        conn = real_connect(conninfo, **kwargs)
        try:
            db_module.apply_pytest_write_guard(conn, conninfo or "")
        except Exception:  # noqa: BLE001 — never break connection setup
            pass
        return conn

    psycopg.connect = _guarded_connect
    try:
        yield
    finally:
        psycopg.connect = real_connect


# ── no-bare-collect guard (Charlie, 2026-12-05) ────────────────────────
# `pytest -q` with no path collects the WHOLE suite. Because these tests
# write through the real DATABASE_URL (see module docstring), that run
# mutates production.
#
# This is not hypothetical. On 2026-12-05 a shell command built its target
# list with $(ls tests/*methodolog* 2>/dev/null); the glob matched nothing,
# so the invocation collapsed from "run one file" to a bare `pytest -q` and
# ran against prod for ~8 minutes before it was killed. It wrote 79 rows:
# 13 into walker_runs (walker='mcp_connect_redirect', from
# test_walker_staleness_rule.py) and 66 into crawler_forgery_shadow (from
# test_crawler_identity_secret_probe.py, with fixture values like
# ip_hash='lightpanda_hash'). A table whose every historical minute holds
# exactly one row received a 66-row burst.
#
# An empty glob must fail loudly, not silently widen scope. Every CI step
# names its files, so nothing legitimate is affected; a deliberate full run
# is still available via PYTEST_ALLOW_FULL_SUITE=1.

# Options that consume a SEPARATE following value, which must therefore not
# be mistaken for a named test path (`-k expr` would otherwise read as one).
_OPTS_TAKING_A_VALUE = {
    "-k", "-m", "-p", "-n", "-o", "-c", "-W", "-r",
    "--deselect", "--ignore", "--ignore-glob", "--rootdir", "--junitxml",
    "--maxfail", "--tb", "--durations", "--log-level", "--log-cli-level",
    "--confcutdir", "--import-mode", "--basetemp", "-W",
}


def _named_test_targets(args) -> list:
    """The test paths/node-ids explicitly named in an invocation.

    Returns [] when the caller named nothing, i.e. pytest would fall back to
    collecting everything. Pure function so it can be tested directly.
    """
    targets, skip_next = [], False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg.startswith("-"):
            # `--opt=value` carries its value inline; `--opt value` does not.
            if arg in _OPTS_TAKING_A_VALUE and "=" not in arg:
                skip_next = True
            continue
        targets.append(arg)
    # A bare directory such as `.` or the rootdir is NOT a named target: it
    # still means "collect everything".
    return [
        t for t in targets
        if t.endswith(".py") or "::" in t or t.rstrip("/").startswith("tests")
    ]


def pytest_configure(config):
    if os.environ.get("PYTEST_ALLOW_FULL_SUITE") == "1":
        return
    if _named_test_targets(list(config.invocation_params.args)):
        return
    db_url = os.environ.get("DATABASE_URL") or ""
    raise pytest.UsageError(
        "refusing to collect the whole suite: no test file, directory or "
        "node-id was named.\n"
        "These tests write through the real DATABASE_URL -- there is no test "
        "database -- so a full collection mutates production. On 2026-12-05 "
        "an empty shell glob turned one file into a bare `pytest -q` and "
        "wrote 79 production rows before it was killed.\n"
        f"DATABASE_URL is currently {'SET' if db_url else 'unset'}.\n"
        "Name what you want to run, e.g. `pytest tests/test_foo.py -q`. If an "
        "empty glob produced this, fix the glob -- do not widen the scope. "
        "To run everything deliberately: PYTEST_ALLOW_FULL_SUITE=1 pytest -q"
    )
