"""The production write guard: blocks writes under pytest, inert otherwise.

WHY
---
On 2026-12-05 a bare `pytest -q` wrote 79 rows into production. Auditing test
files cannot prevent that: one of the two culprits
(test_crawler_identity_secret_probe.py, 66 rows into crawler_forgery_shadow)
contains no write SQL of its own -- it reached the table through an app code
path. So the guard lives at the CONNECTION layer and is enforced by Postgres
via `default_transaction_read_only`.

THE OTHER HALF OF THE RISK, WHICH THIS FILE EXISTS FOR
------------------------------------------------------
A guard that can fire OUTSIDE pytest would silently break every walker, the
signer, and the live site -- a far worse outcome than the bug it prevents.
The trigger is therefore three AND-ed gates, checked before the guard touches
the connection at all:

    1. running_under_pytest()                  -- else return False
    2. PYTEST_ALLOW_PROD_WRITES != "1"         -- else return False
    3. NOT db_url_is_demonstrably_not_production(url)  -- else return False

Gate 1 is the one these tests hammer. Verified live outside pytest on
2026-12-05: `running_under_pytest()` False, `transaction_read_only` off, a
real walker (jj_ro_canary) updated walker_health 03:25:07 -> 03:29:04, and
`signed_snapshot.py --dry-run` ran with chain.json's mtime byte-identical
before and after.

A FIRST VERSION OF THIS GUARD DID NOT WORK
------------------------------------------
v1 ran `SET default_transaction_read_only = on`, and `SHOW` of that same
setting returned `on`, so it looked correct -- but the very next CREATE TABLE
succeeded. `default_transaction_read_only` only governs transactions that
START after it, and psycopg3 had already opened one. The guard now ends that
transaction and then asserts `transaction_read_only` (the CURRENT
transaction's real state) is `on`, raising ProductionWriteGuardFailed if not.
A guard that reports success without being effective is worse than none.

Hermetic: no database. One test spawns a short-lived python that imports db
and prints a boolean; it opens no connection.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import db  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_guard_verification():
    """Effectiveness is verified once per process, so each test starts from
    unverified or the verification branch is skipped and untested."""
    db._PYTEST_GUARD_VERIFIED = False
    yield
    db._PYTEST_GUARD_VERIFIED = False


class _Tripwire:
    """A connection that fails the test if the guard touches it."""

    autocommit = False

    def cursor(self, *a, **k):
        raise AssertionError(
            "the guard opened a cursor when it should have returned early")

    def commit(self):
        raise AssertionError(
            "the guard committed when it should have returned early")


# ── gate 1: not under pytest -> no guard, ever ───────────────────────────

def test_running_under_pytest_is_true_inside_pytest():
    """Sanity: the detector must see the run it is in, or nothing is guarded."""
    assert db.running_under_pytest() is True


def test_not_under_pytest_means_no_guard(monkeypatch):
    """THE NEGATIVE CASE. With pytest absent from sys.modules and
    PYTEST_CURRENT_TEST unset, the guard must return False without opening a
    cursor -- this is what keeps walkers, the signer and the live site able to
    write."""
    mods = {k: v for k, v in sys.modules.items() if k != "pytest"}
    monkeypatch.setattr(sys, "modules", mods)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    assert db.running_under_pytest() is False
    # A production URL plus a tripwire connection: still no guard applied.
    assert db.apply_pytest_write_guard(
        _Tripwire(), "postgresql://u:p@ep-x.neon.tech/neondb") is False


def test_a_real_non_pytest_process_reports_no_pytest():
    """The strongest form: a genuinely separate interpreter with no pytest.

    Imports db and prints the flag. Opens no connection, touches no DB.
    """
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, %r); import db; "
         "print(db.running_under_pytest())" % _REPO],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTEST_CURRENT_TEST": ""},
    )
    assert out.returncode == 0, out.stderr[-600:]
    assert out.stdout.strip() == "False", out.stdout


# ── gate 2: the explicit override ────────────────────────────────────────

def test_override_disables_the_guard(monkeypatch):
    monkeypatch.setenv("PYTEST_ALLOW_PROD_WRITES", "1")
    assert db.apply_pytest_write_guard(
        _Tripwire(), "postgresql://u:p@ep-x.neon.tech/neondb") is False


class _Recorder:
    """Records whether the guard engaged, without raising.

    A raising tripwire is the wrong probe here: the guard wraps failures from
    the SET in ProductionWriteGuardFailed, so an AssertionError from inside
    cursor() comes back as that instead and the test reads as a guard bug
    rather than what it is.
    """

    autocommit = True          # avoids the commit() path

    def __init__(self):
        self.cursor_opened = False

    class _Cur:
        def __init__(self, outer): self._outer = outer
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql): pass
        def fetchone(self): return ["on"]      # report effective

    def cursor(self):
        self.cursor_opened = True
        return self._Cur(self)


def test_override_must_be_exactly_1(monkeypatch):
    """A truthy-looking value must NOT disable the guard; only "1" does."""
    for val in ("0", "", "true", "yes", "no"):
        monkeypatch.setenv("PYTEST_ALLOW_PROD_WRITES", val)
        rec = _Recorder()
        applied = db.apply_pytest_write_guard(
            rec, "postgresql://u:p@ep-x.neon.tech/neondb")
        assert applied is True, f"{val!r} wrongly disabled the guard"
        assert rec.cursor_opened is True, f"{val!r} skipped the guard"


def test_override_exactly_1_skips_without_touching_the_connection(monkeypatch):
    monkeypatch.setenv("PYTEST_ALLOW_PROD_WRITES", "1")
    rec = _Recorder()
    assert db.apply_pytest_write_guard(
        rec, "postgresql://u:p@ep-x.neon.tech/neondb") is False
    assert rec.cursor_opened is False


# ── gate 3: default-deny URL classification ──────────────────────────────

@pytest.mark.parametrize("url,not_prod", [
    ("postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require", False),
    ("postgresql://u:p@unknown-host.example/mystery", False),
    ("postgresql://u:p@localhost/xrpl", True),
    ("postgresql://u:p@127.0.0.1:5432/anything", True),
    ("postgresql://u:p@host.example/xrpl_test", True),
    ("postgresql://u:p@host.example/test_xrpl", True),
    ("sqlite:///local.db", True),
    ("", True),
])
def test_url_classification_is_default_deny(url, not_prod):
    assert db.db_url_is_demonstrably_not_production(url) is not_prod


def test_an_unrecognised_host_is_treated_as_production():
    """Fail CLOSED. Getting this backwards is the entire bug class: an
    unknown host must be assumed production, not assumed safe."""
    assert db.db_url_is_demonstrably_not_production(
        "postgresql://u:p@brand-new-host.internal/xrpl") is False


# ── effectiveness is verified, not assumed ───────────────────────────────

class _LyingConn:
    """Accepts the guard, then reports the transaction is still writable --
    exactly how v1 failed on 2026-12-05."""

    autocommit = True           # take the SET branch
    read_only = False

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql):
            self._last = sql
        def fetchone(self):
            return ["off"]          # transaction_read_only -> off

    def cursor(self): return self._Cur()
    def commit(self): pass


# ── the autocommit trap ───────────────────────────────────────

class _FakeAutocommit:
    autocommit = True
    read_only = False

    def __init__(self): self.statements = []

    class _Cur:
        def __init__(self, outer): self._o = outer
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql): self._o.statements.append(sql)
        def fetchone(self): return ["on"]

    def cursor(self): return self._Cur(self)


class _FakeTransactional:
    autocommit = False
    read_only = False

    def __init__(self): self.statements = []

    class _Cur:
        def __init__(self, outer): self._o = outer
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql): self._o.statements.append(sql)
        def fetchone(self): return ["on"]

    def cursor(self): return self._Cur(self)


def test_autocommit_connections_must_use_the_server_side_set():
    """THE TRAP, measured against production 2026-12-05.

    psycopg3's conn.read_only emits BEGIN READ ONLY, and an autocommit
    connection never issues BEGIN -- so setting read_only there is SILENTLY
    INEFFECTIVE. Live check: autocommit + conn.read_only left
    transaction_read_only=off and a CREATE TABLE against production
    SUCCEEDED. Three of db.py's five connect sites are autocommit
    (_open_healthz_conn, rpc_loop_safe_pg_connect, _writer_conn, idx_conn),
    so getting this branch wrong would leave most of them unguarded.
    """
    conn = _FakeAutocommit()
    assert db.apply_pytest_write_guard(
        conn, "***ep-x.neon.tech/neondb") is True
    assert any("default_transaction_read_only" in s for s in conn.statements), \
        "an autocommit connection must get the server-side SET"


def test_transactional_connections_use_the_cheap_client_side_flag():
    """Non-autocommit uses conn.read_only: zero extra round-trips, measured
    +10 ms versus +143 ms for SET/commit/SHOW."""
    conn = _FakeTransactional()
    assert db.apply_pytest_write_guard(
        conn, "***ep-x.neon.tech/neondb") is True
    assert conn.read_only is True
    assert not any("default_transaction_read_only" in s
                   for s in conn.statements), \
        "transactional path must not pay for the server-side SET"


def test_effectiveness_is_verified_once_per_process():
    """The verification is a round-trip and the guard runs on every connect;
    paying it per connection cost +44% per connection, which on a 89-token
    manifest (one connection per token) added ~13 s."""
    first = _FakeTransactional()
    db.apply_pytest_write_guard(first, "***ep-x.neon.tech/neondb")
    assert any("transaction_read_only" in s for s in first.statements), \
        "the first connection must verify"
    second = _FakeTransactional()
    db.apply_pytest_write_guard(second, "***ep-x.neon.tech/neondb")
    assert not second.statements, "later connections must not re-verify"


def test_a_guard_that_did_not_take_effect_raises(monkeypatch):
    monkeypatch.delenv("PYTEST_ALLOW_PROD_WRITES", raising=False)
    with pytest.raises(db.ProductionWriteGuardFailed) as e:
        db.apply_pytest_write_guard(
            _LyingConn(), "postgresql://u:p@ep-x.neon.tech/neondb")
    assert "did not take effect" in str(e.value)


# ── every connect site is covered ────────────────────────────────────────

def test_all_db_connect_sites_apply_the_guard():
    """db.py opens five connections. A new one added without the guard is a
    hole, so count real call sites against guard calls.

    Counts ASSIGNMENTS (`x = psycopg.connect(`), not every occurrence of the
    string: db.py's own docstrings mention `psycopg.connect(hostaddr=...)`
    while explaining the hostaddr override, and a bare substring count reads
    that prose as a sixth connection -- the same count-your-own-matches trap
    that test_no_code_path_defaults_the_display_to_a_literal_bar warns about.
    """
    import re
    src = open(os.path.join(_REPO, "db.py"), encoding="utf-8").read()
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    connect_sites = re.findall(r"^\s*\w+\s*=\s*psycopg\.connect\(", code,
                               re.MULTILINE)
    guard_calls = re.findall(r"^\s*apply_pytest_write_guard\(", code,
                             re.MULTILINE)
    assert len(connect_sites) == 5, (
        f"connect sites changed: {len(connect_sites)} -- if a sixth was "
        f"added it needs apply_pytest_write_guard() too")
    assert len(guard_calls) == len(connect_sites), (
        f"{len(connect_sites)} connect sites but {len(guard_calls)} guard "
        f"calls -- an unguarded connection can write production under pytest")


def test_conftest_patches_psycopg_connect_for_raw_callers():
    """Eleven modules call psycopg.connect directly; the session fixture must
    cover them, since db.py's own sites cannot."""
    src = open(os.path.join(_REPO, "tests", "conftest.py"),
               encoding="utf-8").read()
    assert "_guard_production_writes" in src
    assert "psycopg.connect = _guarded_connect" in src
    assert 'scope="session", autouse=True' in src
