"""Roll-call trusted set read from our OWN node (2026-12-05).

The recorder's numerator was already first-hand -- amendment yes-votes off
our own node's `validations` stream -- but its DENOMINATOR was an httpx GET
of `https://vl.ripple.com/`. Our node publishes the trusted set it actually
uses, so the fetch is gone and the roll call is own-node end to end.

THE PIN THAT MATTERS: the `validators` RPC returns `signing_keys` as
MASTER -> SIGNING, while `UnlKeyMaps.signing_to_master` is the opposite
direction. Validations arrive carrying the SIGNING key, so an un-inverted
map matches nothing -- every validator unheard, every tally 0, and the
recorder still looks healthy because 0 is a legal tally. These shapes were
read off the live node, not guessed.

Fixture mirrors the real response observed 2026-12-05: 35 trusted keys,
35 signing keys, two available publisher lists (xrplf seq 2026102701,
ripple seq 86), validation_quorum 28, local_static_keys empty.
"""
from __future__ import annotations

import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, relpath):
    """Load a module by path, REGISTERED in sys.modules.

    The registration is load-bearing, not tidiness: `roll_call.py` decorates
    classes with `@dataclasses.dataclass`, and dataclasses resolves the
    annotations via `sys.modules[cls.__module__].__dict__`. An unregistered
    module makes that lookup return None and import dies with
    `AttributeError: 'NoneType' object has no attribute '__dict__'` -- which
    reads like a bug in the module under test rather than in the loader.
    """
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, relpath))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


roll_call = _load("roll_call_under_test", "roll_call.py")

# master nH... -> signing n9...  (the RPC's direction)
PAIRS = {f"nH{i:050d}": f"n9{i:050d}" for i in range(35)}


def rpc_result(**over):
    r = {
        "status": "success",
        "trusted_validator_keys": list(PAIRS),
        "signing_keys": dict(PAIRS),
        "local_static_keys": [],
        "validation_quorum": 28,
        "publisher_lists": [
            {"uri": "https://unl.xrplf.org", "available": True,
             "seq": 2026102701, "list": list(PAIRS)},
            {"uri": "https://vl.ripple.com", "available": True,
             "seq": 86, "list": list(PAIRS)},
        ],
    }
    r.update(over)
    return r


# ───────────────────────── the pure builder ─────────────────────────

def test_master_keys_come_from_trusted_validator_keys():
    m = roll_call.unl_key_maps_from_validators_rpc(rpc_result(), source="own")
    assert m.size == 35
    assert m.master_keys == set(PAIRS)


def test_signing_map_is_INVERTED_not_copied():
    """THE PIN. Un-inverted, every lookup by wire key misses."""
    m = roll_call.unl_key_maps_from_validators_rpc(rpc_result(), source="own")
    signing, master = next(iter(PAIRS.items()))[1], next(iter(PAIRS.items()))[0]
    assert m.signing_to_master[signing] == master, "map must be signing -> master"
    # and the RPC's own direction must NOT be present as keys
    assert master not in m.signing_to_master, "master keys must not key the map"
    assert set(m.signing_to_master) == set(PAIRS.values())


def test_every_wire_key_resolves_to_a_trusted_member():
    m = roll_call.unl_key_maps_from_validators_rpc(rpc_result(), source="own")
    for signing in PAIRS.values():
        assert m.signing_to_master[signing] in m.master_keys


def test_member_without_a_signing_key_counts_but_is_skipped():
    sk = dict(PAIRS)
    orphan = sorted(PAIRS)[0]
    del sk[orphan]
    m = roll_call.unl_key_maps_from_validators_rpc(
        rpc_result(signing_keys=sk), source="own")
    assert m.size == 35, "still a trusted member"
    assert orphan in m.master_keys
    assert orphan not in m.signing_to_master.values()
    assert m.skipped == 1


def test_no_skips_when_every_member_publishes_a_signing_key():
    m = roll_call.unl_key_maps_from_validators_rpc(rpc_result(), source="own")
    assert m.skipped == 0


def test_sequence_is_passed_in_not_derived():
    m = roll_call.unl_key_maps_from_validators_rpc(
        rpc_result(), source="own", sequence=86)
    assert m.sequence == 86


# ───────────────────────── the recorder's cache ─────────────────────────

@pytest.fixture
def cache():
    rec = _load("recorder_under_test", "scripts/roll_call_recorder.py")
    return rec.UnlCache("http://127.0.0.1:5005/", ttl=600)


def test_source_label_names_our_own_node(cache):
    lbl = cache.source_label()
    assert "own-node" in lbl
    assert "vl.ripple.com" not in lbl, "the publisher is no longer the source"


def test_sequence_prefers_the_named_publisher(cache):
    assert cache._sequence_for(rpc_result()) == 86, "default publisher is ripple"


def test_sequence_falls_back_to_max_available(cache):
    r = rpc_result(publisher_lists=[
        {"uri": "https://unl.xrplf.org", "available": True, "seq": 2026102701},
    ])
    assert cache._sequence_for(r) == 2026102701


def test_unavailable_publisher_is_not_counted(cache):
    r = rpc_result(publisher_lists=[
        {"uri": "https://vl.ripple.com", "available": False, "seq": 86},
        {"uri": "https://unl.xrplf.org", "available": True, "seq": 7},
    ])
    assert cache._sequence_for(r) == 7


# ───────────────────── failure modes: never invent a UNL ─────────────────────

def test_empty_trusted_set_is_a_failed_read_not_a_unl_of_zero(cache, monkeypatch):
    """A size-0 UNL would make every amendment threshold trivially passable."""
    class _R:
        status_code = 200
        @staticmethod
        def json(): return {"result": rpc_result(trusted_validator_keys=[])}
    monkeypatch.setattr(cache, "rpc_url", "http://x/")
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _R())
    result, err = cache._rpc_validators()
    assert result is None
    assert "empty" in err


def test_rpc_error_status_is_a_failed_read(cache, monkeypatch):
    class _R:
        status_code = 200
        @staticmethod
        def json(): return {"result": {"status": "error", "error": "noPermission"}}
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _R())
    result, err = cache._rpc_validators()
    assert result is None
    assert "noPermission" in err


def test_transport_failure_keeps_the_previous_list(cache, monkeypatch):
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(
        httpx.ConnectError("refused")))
    prior = roll_call.unl_key_maps_from_validators_rpc(
        rpc_result(), source="own", sequence=86)
    cache.maps = prior
    cache.fetched_at = 0.0           # force a refresh attempt
    got = cache.refresh_if_stale()
    assert got is prior, "must keep the last good list, never a public substitute"


def test_there_is_no_public_fallback_in_the_recorder():
    """Sovereignty: no silent s1/publisher substitute on the own-node path."""
    src = open(os.path.join(REPO, "scripts/roll_call_recorder.py"),
               encoding="utf-8").read()
    import ast
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "UnlCache":
            body = [n for n in node.body
                    if not (isinstance(n, ast.Expr)
                            and isinstance(n.value, ast.Constant))]
            code = "\n".join(ast.unparse(n) for n in body)
            break
    else:
        pytest.fail("UnlCache not found")
    # No fetch PRIMITIVE and no publisher-blob reader may remain. Asserting
    # on the call, not on hostname substrings: ast.unparse normalises quotes,
    # so a substring scan for a double-quoted host silently stops matching.
    assert "_fetch_unl" not in code, "the publisher blob fetch must be gone"
    assert "httpx.get" not in code, "no GET of a publisher list"
    assert "s1.ripple.com" not in code
    assert "data.xrpl.org" not in code
    # vl.ripple.com may survive ONLY as the recorded seq label, never as a
    # fetch target. Confine it to lines that name the publisher field.
    stray = [ln.strip() for ln in code.splitlines()
             if "vl.ripple.com" in ln and "publisher" not in ln]
    assert not stray, f"vl.ripple.com outside the seq label: {stray}"
    # and the only outbound call in the class is the loopback validators RPC
    assert "httpx.post" in code and "'validators'" in code.replace('"', "'")
