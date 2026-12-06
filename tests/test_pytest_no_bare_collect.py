"""`pytest` with no path named must FAIL, not collect the whole suite.

WHY
---
These tests write through the real DATABASE_URL. There is no test database
and no blanket network mock -- that is a deliberate design decision recorded
in tests/conftest.py, so the suite catches real upstream contract drift. The
cost of that decision is that a full collection with the production env
loaded writes production rows.

On 2026-12-05 a shell command built its target list with
`$(ls tests/*methodolog* 2>/dev/null)`. The glob matched nothing, the
invocation collapsed from "run one file" to a bare `pytest -q`, and it ran
against production for about eight minutes before it was killed. It wrote 79
rows:

  * 13 into `walker_runs` with walker='mcp_connect_redirect', from
    test_walker_staleness_rule.py -- every row that walker has ever had;
  * 66 into `crawler_forgery_shadow`, from
    test_crawler_identity_secret_probe.py, carrying fixture values such as
    ip_hash='lightpanda_hash'. Every other minute in that table's history
    holds exactly one row.

An empty glob must fail loudly rather than silently widen scope. Every CI
step names its files, so nothing legitimate is affected, and a deliberate
full run is still available with PYTEST_ALLOW_FULL_SUITE=1.

Hermetic: pure function, no DB, no network, no subprocess.
"""
from __future__ import annotations

import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TESTS = os.path.join(_REPO, "tests")
for _p in (_REPO, _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from conftest import _named_test_targets  # noqa: E402


# ── invocations that DID name something ──────────────────────────────────

def test_a_named_file_is_a_target():
    assert _named_test_targets(["tests/test_foo.py", "-q"]) == [
        "tests/test_foo.py"]


def test_a_node_id_is_a_target():
    assert _named_test_targets(
        ["tests/test_foo.py::test_bar", "-q"]) == ["tests/test_foo.py::test_bar"]


def test_the_tests_directory_is_a_target():
    assert _named_test_targets(["tests/", "-q"]) == ["tests/"]
    assert _named_test_targets(["tests"]) == ["tests"]


def test_several_files_are_all_targets():
    args = ["tests/a.py", "tests/b.py", "-q", "--tb=short"]
    assert _named_test_targets(args) == ["tests/a.py", "tests/b.py"]


def test_every_ci_style_invocation_in_this_repo_is_recognised():
    """The real shapes ci.yml uses -- none may be mistaken for a bare run."""
    for args in (
        ["tests/test_amendment_needed_count.py", "-q"],
        ["tests/test_signed_snapshot_v7_roll_call.py", "-q"],
        ["tests/test_routes.py", "-k", "trust_critical or amendment",
         "tests/test_amendments_no_uncatalogued_in_flight.py", "-q"],
        ["tests/test_roll_call_card.py",
         "tests/test_amendments_rollcall_enabled_name.py", "-q"],
    ):
        assert _named_test_targets(args), f"would have been blocked: {args}"


# ── invocations that named NOTHING (the defect) ──────────────────────────

def test_bare_invocation_has_no_targets():
    assert _named_test_targets([]) == []
    assert _named_test_targets(["-q"]) == []


def test_an_empty_glob_leaves_no_target():
    """`pytest $(ls tests/*nomatch*) -q` -- the 2026-12-05 case exactly."""
    assert _named_test_targets(["-q"]) == []


def test_a_bare_dot_or_rootdir_is_not_a_target():
    """`pytest .` still means collect everything, so it must not pass."""
    assert _named_test_targets([".", "-q"]) == []
    assert _named_test_targets(["/Users/charliebruce/xrpl_test"]) == []


def test_a_k_expression_is_not_mistaken_for_a_path():
    """THE SUBTLE ONE. `-k` takes a separate value; reading that value as a
    named path would let `pytest -k amendment` collect the whole suite while
    looking guarded."""
    assert _named_test_targets(["-k", "amendment", "-q"]) == []
    assert _named_test_targets(["-m", "slow"]) == []
    assert _named_test_targets(["-p", "no:cacheprovider"]) == []


def test_inline_option_values_do_not_swallow_the_next_arg():
    """`--maxfail=1` carries its value inline, so the following path is a
    real target and must not be skipped."""
    assert _named_test_targets(
        ["--maxfail=1", "tests/test_foo.py"]) == ["tests/test_foo.py"]
    assert _named_test_targets(
        ["--tb=short", "tests/test_foo.py"]) == ["tests/test_foo.py"]


def test_value_taking_option_then_a_real_file_still_finds_the_file():
    assert _named_test_targets(
        ["-k", "foo", "tests/test_bar.py", "-q"]) == ["tests/test_bar.py"]


# ── the guard itself is wired in, with an escape hatch ───────────────────

def test_the_guard_hook_and_escape_hatch_exist():
    src = open(os.path.join(_TESTS, "conftest.py"), encoding="utf-8").read()
    assert "def pytest_configure(config):" in src
    assert "PYTEST_ALLOW_FULL_SUITE" in src
    assert "raise pytest.UsageError(" in src
    # It must read the real invocation, not config.args (which pytest has
    # already rewritten to the rootdir by the time the hook runs).
    assert "config.invocation_params.args" in src


def test_the_guard_explains_the_database_risk_not_just_the_rule():
    """A refusal a human cannot act on gets worked around. The message must
    name the cause and the two ways forward."""
    src = open(os.path.join(_TESTS, "conftest.py"), encoding="utf-8").read()
    assert "DATABASE_URL" in src
    assert "PYTEST_ALLOW_FULL_SUITE=1 pytest -q" in src
    assert "fix the glob" in src
