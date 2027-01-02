"""pip_audit_walker: every --ignore-vuln carries a live expiry check.

An ignore is a standing claim that there is nothing to do about an advisory.
That claim stops being true the moment upstream ships a fix, and a suppression
that outlives its justification is indistinguishable from a vulnerability
nobody noticed. These tests lock the mechanism that prevents that:

  1. the ignore actually reaches the pip-audit argv (otherwise the walker is
     still red and the whole exercise did nothing);
  2. `fixed` and `last_affected` are NOT treated as equivalent -- reading the
     second as a fix is precisely how a still-vulnerable pin gets called
     patched;
  3. a released fix turns the ignore into a FINDING, which pages;
  4. an unreachable OSV reads as "unchecked", never as "nothing to do".

Filed 2026-12-22 alongside the GHSA-rr9w-vmjp-9cg9 (Pillow CVE-2026-137940)
ignore. That ignore was retired 2027-01-02 when Pillow 13.1.0 shipped the
fix, so IGNORED_VULNS is now empty and the mechanism tests drive synthetic
entries instead of the live registry -- a wiring test that only passes while
some real advisory happens to be suppressed is a test that disappears exactly
when the registry is clean.

No DB, no network: the OSV fetch and every subprocess boundary are stubbed.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WALKER_PATH = os.path.join(REPO_ROOT, "scripts", "pip_audit_walker.py")


def _load():
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    spec = importlib.util.spec_from_file_location("paw_ignore_under_test", WALKER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


paw = _load()

# Both must exist on disk: _audit_requirements_file() guards on
# os.path.exists(pip_audit_bin). sys.executable satisfies that without
# touching the filesystem guards.
FAKE_AUDIT_BIN = sys.executable


def _osv(events, package="pillow"):
    """A minimal OSV record carrying `events` in one affected range."""
    return {
        "id": "GHSA-test",
        "affected": [{
            "package": {"ecosystem": "PyPI", "name": package},
            "ranges": [{"type": "ECOSYSTEM", "events": events}],
        }],
    }


# ------------------------------------------------------------- registry

def test_registry_shape_is_a_list():
    """Empty is the healthy state; the type still has to be iterable.

    The old version of this test asserted the registry was NON-empty, to stop
    the mechanism tests passing vacuously. That guard is now carried by
    driving those tests with synthetic entries (see module docstring), which
    holds whether or not anything is currently suppressed.
    """
    assert isinstance(paw.IGNORED_VULNS, list)


def test_every_ignore_is_fully_justified():
    """No ignore without an id, a package, a date and a written reason."""
    for entry in paw.IGNORED_VULNS:
        assert entry.get("id"), f"ignore without an id: {entry}"
        assert entry.get("package"), f"{entry['id']}: no package named"
        assert entry.get("ignored_on"), f"{entry['id']}: no date"
        assert entry.get("valid_while") == "no_fixed_version", (
            f"{entry['id']}: unsupported expiry condition "
            f"{entry.get('valid_while')!r}"
        )
        reason = entry.get("reason") or ""
        assert len(reason) > 120, (
            f"{entry['id']}: reason too thin to audit later ({len(reason)} chars)"
        )


def test_pillow_ignore_is_retired_and_the_pin_carries_the_fix():
    """The retirement, locked both ways.

    Removing the suppression without bumping the pin would leave the walker
    correctly red; bumping the pin without removing the suppression would
    leave it blind. Neither half is useful alone, so assert both.
    """
    ids = {(e or {}).get("id") for e in paw.IGNORED_VULNS}
    assert "GHSA-rr9w-vmjp-9cg9" not in ids, (
        "Pillow ImageMath ignore is back: fixed in 13.1.0, so pip-audit should "
        "be allowed to report it"
    )
    assert "GHSA-rr9w-vmjp-9cg9" not in paw.ignore_flags()

    reqs = os.path.join(REPO_ROOT, "requirements.txt")
    with open(reqs, encoding="utf-8") as fh:
        pins = [ln.strip() for ln in fh if ln.strip().lower().startswith("pillow==")]
    assert len(pins) == 1, f"expected exactly one Pillow pin, got {pins}"
    version = pins[0].split("==", 1)[1]
    parts = tuple(int(p) for p in version.split(".")[:3])
    assert parts >= (13, 1, 0), (
        f"Pillow pinned at {version}, below the 13.1.0 that fixes "
        "CVE-2026-137940"
    )


# ---------------------------------------------------------------- flags

def test_ignore_flags_emits_a_pair_per_advisory():
    flags = paw.ignore_flags([{"id": "GHSA-aaa"}, {"id": "GHSA-bbb"}])
    assert flags == ["--ignore-vuln", "GHSA-aaa", "--ignore-vuln", "GHSA-bbb"]


def test_ignore_flags_skips_entries_without_an_id():
    assert paw.ignore_flags([{"package": "x"}, {"id": ""}]) == []


def test_ignore_reaches_the_pip_audit_argv(monkeypatch):
    """The point of the whole change: the flag must get to the binary.

    Driven off a synthetic registry, not the live one. _audit_requirements_file
    calls ignore_flags() with no argument, so patching IGNORED_VULNS exercises
    the real default-argument path.
    """
    monkeypatch.setattr(paw, "IGNORED_VULNS", [{
        "id": "GHSA-wiring-probe",
        "package": "pillow",
        "ignored_on": "2027-01-02",
        "valid_while": "no_fixed_version",
        "reason": "x" * 130,
    }])
    seen = {}

    class Audit:
        returncode = 0
        stdout = json.dumps({"dependencies": [
            {"name": "pillow", "version": "13.1.0", "vulns": []},
        ]})
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = list(cmd)
        return Audit()

    monkeypatch.setattr(paw.subprocess, "run", fake_run)

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write("Pillow==13.1.0\n")
        reqs = fh.name
    try:
        ok, n, _msg = paw.run_pip_audit(reqs, FAKE_AUDIT_BIN, 60)
    finally:
        os.unlink(reqs)

    assert ok is True and n == 0
    cmd = seen["cmd"]
    assert "--ignore-vuln" in cmd, "the ignore never reached pip-audit"
    assert "GHSA-wiring-probe" in cmd
    # The sibling freeze test locates the audited file with
    # cmd[cmd.index("-r") + 1]; keep -r adjacent to its path.
    assert cmd[cmd.index("-r") + 1] == reqs


# ------------------------------------------------------- OSV semantics

def test_last_affected_is_not_read_as_a_fix():
    """The exact shape of GHSA-rr9w-vmjp-9cg9 on the day it was filed."""
    record = _osv([{"introduced": "0"}, {"last_affected": "13.0.0"}])
    assert paw.osv_fixed_versions(record) == []


def test_fixed_event_is_read_as_a_fix():
    record = _osv([{"introduced": "0"}, {"fixed": "13.0.1"}])
    assert paw.osv_fixed_versions(record) == ["13.0.1"]


def test_fixed_versions_collected_across_ranges():
    record = {"affected": [
        {"ranges": [{"events": [{"introduced": "0"}, {"fixed": "12.3.1"}]}]},
        {"ranges": [{"events": [{"introduced": "13.0.0"}, {"fixed": "13.0.1"}]}]},
    ]}
    assert sorted(paw.osv_fixed_versions(record)) == ["12.3.1", "13.0.1"]


def test_malformed_record_yields_no_fix():
    assert paw.osv_fixed_versions({}) == []
    assert paw.osv_fixed_versions({"affected": [{"ranges": [{"events": []}]}]}) == []


# --------------------------------------------------------- expiry check

def test_green_while_no_fixed_release_exists():
    entries = [{"id": "GHSA-x", "package": "pillow", "valid_while": "no_fixed_version"}]
    ok, n, msg = paw.check_ignore_expiry(
        entries, 5, fetch=lambda vid, t: _osv([{"introduced": "0"},
                                               {"last_affected": "13.0.0"}]))
    assert ok is True
    assert n == 0
    assert "no fixed release yet" in msg


def test_released_fix_becomes_a_finding():
    """The re-alert: this is what pages when upstream ships."""
    entries = [{"id": "GHSA-x", "package": "pillow", "valid_while": "no_fixed_version"}]
    ok, n, msg = paw.check_ignore_expiry(
        entries, 5, fetch=lambda vid, t: _osv([{"introduced": "0"},
                                               {"fixed": "13.0.1"}]))
    assert ok is True, "a stale ignore is a FINDING, not a broken run"
    assert n == 1
    assert "EXPIRED" in msg
    assert "13.0.1" in msg
    # The advisory id must survive into the message so WALKER_MESSAGE_MUTES
    # and the pager fingerprint keep working.
    assert "GHSA-x" in msg


def test_unreachable_osv_is_unchecked_not_all_clear():
    def boom(vuln_id, timeout_sec):
        raise OSError("network down")

    entries = [{"id": "GHSA-x", "package": "pillow", "valid_while": "no_fixed_version"}]
    ok, n, msg = paw.check_ignore_expiry(entries, 5, fetch=boom)
    assert ok is False, "could-not-ask must not render as nothing-to-do"
    assert n == 0
    assert "unchecked" in msg
    assert "OSError" in msg


def test_empty_record_is_unchecked():
    entries = [{"id": "GHSA-x", "package": "pillow", "valid_while": "no_fixed_version"}]
    ok, n, msg = paw.check_ignore_expiry(entries, 5, fetch=lambda v, t: {})
    assert ok is False
    assert "empty_record" in msg


def test_no_ignores_registered_is_green_and_says_so():
    ok, n, msg = paw.check_ignore_expiry([], 5, fetch=lambda v, t: {})
    assert (ok, n) == (True, 0)
    assert "no ignores registered" in msg


def test_stale_ignore_reported_even_when_a_sibling_is_unchecked():
    """A partial outage must not hide a real expiry."""
    def fetch(vuln_id, timeout_sec):
        if vuln_id == "GHSA-dead":
            raise TimeoutError("osv slow")
        return _osv([{"introduced": "0"}, {"fixed": "9.9.9"}])

    entries = [
        {"id": "GHSA-live", "package": "pillow", "valid_while": "no_fixed_version"},
        {"id": "GHSA-dead", "package": "other", "valid_while": "no_fixed_version"},
    ]
    ok, n, msg = paw.check_ignore_expiry(entries, 5, fetch=fetch)
    assert ok is True and n == 1
    assert "EXPIRED" in msg and "GHSA-live" in msg
    assert "GHSA-dead=unchecked" in msg


# ------------------------------------------------------ summary wiring

def test_expiry_finding_counts_in_the_walker_summary():
    """It has to reach findings_count, or nothing pages."""
    ok, total, msg = paw.build_summary([
        ("reqs", True, 0, "0 findings", True),
        ("ignore_expiry", True, 1, "ignore EXPIRED - fixed_in=13.0.1", False),
    ])
    assert ok is True
    assert total == 1
    assert "ignore_expiry=1" in msg


def test_unchecked_expiry_does_not_flip_walker_ok():
    """OSV flakiness is reported, never paged as a walker failure."""
    ok, total, msg = paw.build_summary([
        ("reqs", True, 0, "0 findings", True),
        ("ignore_expiry", False, 0, "ignore expiry unchecked: GHSA-x=unchecked(OSError)", False),
    ])
    assert ok is True, "a non-required scope must not flip overall ok"
    assert total == 0
    assert "ignore_expiry=ERROR" in msg
