"""escrow_walker._scan_account must return TWO values on every path.

Wound: 2026-12-26, during the Mac Wi-Fi outage (04:19:55-06:28:36 ET),
escrow_walker died with:

    objs, acct_led = _scan_account(client, addr)
    ^^^^^^^^^^^^^^
    TypeError: cannot unpack non-iterable NoneType object

The function's own docstring promised "(None, None) on RPC error (caller
decides whether to hard-fail or soft-skip)", but both error paths did a
bare `return None`. collect_snapshot() unpacks the result into two names
BEFORE it can test `if objs is None`, so the bare None raised TypeError
at the unpack and took down the entire run -- every remaining account in
the cohort included, not just the one that failed.

This is latent, not outage-specific: ANY single RPC exception or
rpc-error response re-triggers it. The outage only made every call fail
at once.

Locked here:
  1. Both error paths return a 2-tuple (the discriminating case: the old
     code raises TypeError at the unpack, the new code does not).
  2. collect_snapshot survives a wholly-failing client and reports the
     failures as `err`, rather than propagating TypeError.
  3. One failing account does not lose the accounts after it.
  4. The success path still returns (objects, ledger_index).
  5. Guard-the-guard: no bare `return None` survives in _scan_account.
"""
from __future__ import annotations

import ast
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import escrow_walker as ew  # noqa: E402


# ── fakes ───────────────────────────────────────────────────────────
class RaisingClient:
    """Every request raises -- the outage shape."""

    def __init__(self, exc=None):
        self.exc = exc or OSError(
            "[Errno 8] nodename nor servname provided, or not known"
        )
        self.calls = 0

    def request(self, req):
        self.calls += 1
        raise self.exc


class FakeResp:
    def __init__(self, result):
        self.result = result


class ErrorResultClient:
    """Responds, but the payload carries an `error` key."""

    def __init__(self):
        self.calls = 0

    def request(self, req):
        self.calls += 1
        return FakeResp({"error": "actNotFound"})


class OkClient:
    """One page of one escrow object, then no marker."""

    def __init__(self, objects=None, ledger_index=109247643):
        self.objects = objects if objects is not None else [{
            "index": "A" * 64,
            "Amount": "1000000",
            "Destination": "rDest",
            "PreviousTxnID": "B" * 64,
            "PreviousTxnLgrSeq": 109247000,
        }]
        self.ledger_index = ledger_index
        self.calls = 0

    def request(self, req):
        self.calls += 1
        return FakeResp({
            "account_objects": self.objects,
            "ledger_index": self.ledger_index,
        })


class FlakyClient:
    """Fails only for one named address; succeeds for the rest."""

    def __init__(self, bad_addr):
        self.bad_addr = bad_addr
        self.ok = OkClient()

    def request(self, req):
        addr = getattr(req, "account", None)
        if addr == self.bad_addr:
            raise OSError("transient")
        return self.ok.request(req)


# ── 1. both error paths return two values ───────────────────────────
def test_exception_path_returns_two_values():
    got = ew._scan_account(RaisingClient(), "rSomeAccount")
    assert isinstance(got, tuple), "a bare None cannot be unpacked"
    assert len(got) == 2
    objs, led = got                      # the exact unpack that crashed
    assert objs is None
    assert led is None


def test_rpc_error_path_returns_two_values():
    got = ew._scan_account(ErrorResultClient(), "rSomeAccount")
    assert isinstance(got, tuple)
    assert len(got) == 2
    objs, led = got
    assert objs is None
    assert led is None


# ── 2. the real call site survives a dead client ────────────────────
def test_collect_snapshot_survives_a_wholly_failing_client(monkeypatch):
    """The 2026-12-26 shape: every RPC fails, nothing unpackable crashes."""
    cohort = [("rA", {"name": "A"}), ("rB", {"name": "B"}),
              ("rC", {"name": "C"})]
    monkeypatch.setattr(ew, "_tracked_cohort", lambda: cohort, raising=True)
    monkeypatch.setattr(ew, "get_client", lambda _n: RaisingClient(),
                        raising=True)

    rows, snap_ledger, stats = ew.collect_snapshot()

    assert rows == []
    assert snap_ledger is None
    assert stats["err"] == 3, "every account should be counted as an error"
    assert stats["ok"] == 0
    assert stats["cohort_size"] == 3


# ── 3. one bad account must not lose the ones after it ──────────────
def test_one_failing_account_does_not_abort_the_cohort(monkeypatch):
    cohort = [("rA", {"name": "A"}), ("rBAD", {"name": "B"}),
              ("rC", {"name": "C"})]
    monkeypatch.setattr(ew, "_tracked_cohort", lambda: cohort, raising=True)
    monkeypatch.setattr(ew, "get_client", lambda _n: FlakyClient("rBAD"),
                        raising=True)

    rows, snap_ledger, stats = ew.collect_snapshot()

    assert stats["err"] == 1
    assert stats["ok"] == 2, "rC must still be scanned after rBAD failed"
    assert snap_ledger == 109247643
    assert {r["owner"] for r in rows} == {"rA", "rC"}


# ── 4. the success path is unchanged ────────────────────────────────
def test_success_path_returns_objects_and_ledger():
    objs, led = ew._scan_account(OkClient(), "rGood")
    assert isinstance(objs, list) and len(objs) == 1
    assert led == 109247643


# ── 5. guard the guard ──────────────────────────────────────────────
def test_no_bare_return_none_survives_in_scan_account():
    """A regression restoring `return None` would re-break the unpack.

    Parsed rather than grepped, so the docstring's own prose about
    "(None, None)" cannot satisfy or trip the check.
    """
    src = inspect.getsource(ew._scan_account)
    tree = ast.parse(src.lstrip())
    bare = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Return):
            v = node.value
            if v is None or (isinstance(v, ast.Constant) and v.value is None):
                bare.append(getattr(node, "lineno", "?"))
    assert bare == [], (
        f"bare `return None` at line(s) {bare} in _scan_account -- "
        "collect_snapshot unpacks this into two names"
    )


def test_every_return_in_scan_account_has_two_elements():
    src = inspect.getsource(ew._scan_account)
    tree = ast.parse(src.lstrip())
    widths = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Tuple):
                widths.append(len(node.value.elts))
            else:
                widths.append(1)
    assert widths, "expected to find return statements"
    assert set(widths) == {2}, (
        f"_scan_account returns arities {sorted(set(widths))}; "
        "collect_snapshot requires exactly 2 on every path"
    )
