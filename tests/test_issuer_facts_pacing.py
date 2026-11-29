"""Pacing and overload backoff — the guards that exist because I broke the node.

2026-11-29 07:07-07:18 ET. The first dry run of issuer_facts_writer issued
~2 RPC per issuer with NO sleep and retried every failure three times at a
0.4s step. It sustained:

    500 issuers / 27s = 18.5 issuers/s = ~37 RPC/s

At 7,500 of 14,368 our own rippled began answering HTTP 503 "Server is
overloaded", and a second process could not reach it at all. The site stayed
up (it serves from Postgres), no walker failed, no ingest gap, nothing paged
-- but the node behind every sovereign data path was refusing requests, and
a daily job would have done it again every morning.

The retry logic made it worse: three retries per call meant the loop retried
STRAIGHT INTO the 503. Retrying into an overload is indistinguishable from
attacking it.

These tests assert the guards are EXERCISED, not merely present. A constant
nobody reads is not a rate limit, which is exactly how the first version
passed review in my own head: I wrote "paced" into the phase-2 Clio proposal
and then shipped phase 1 with no sleep at all.
"""

import time

import pytest

import issuer_facts_writer as W


# ── the constants exist and are actually slow ───────────────────────

def test_pacing_floor_is_set_and_meaningful():
    assert W.SLEEP_BETWEEN_ISSUERS >= 0.1, (
        "at 2 RPC/issuer, anything under 0.1s exceeds 20 RPC/s; the "
        "unpaced version ran at ~37 RPC/s and drove the node to 503"
    )


def test_backoff_is_increasing_and_starts_seconds_not_milliseconds():
    b = W.OVERLOAD_BACKOFF_SECONDS
    assert b[0] >= 5, "a 0.4s step is what retried into the 503"
    assert list(b) == sorted(b), "backoff must increase"
    assert b[-1] >= 60, "the last step must be long enough to let a node recover"


def test_overload_markers_catch_the_real_message():
    assert W._looks_overloaded("Server is overloaded")
    assert W._looks_overloaded("server is OVERLOADED\n")
    assert not W._looks_overloaded('{"result":{"info":{}}}')


def test_a_run_gives_up_rather_than_pushing_forever():
    assert 0 < W.MAX_OVERLOAD_EVENTS <= 100, (
        "a daily job has nothing to gain from finishing today at the cost "
        "of the node every other reader depends on"
    )


# ── pacing is EXERCISED by the walk ─────────────────────────────────

def test_the_walk_sleeps_once_per_issuer(monkeypatch):
    """The guard that matters. A SLEEP_BETWEEN_ISSUERS nobody calls is not a
    rate limit."""
    slept = []
    monkeypatch.setattr(W.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(W, "assert_node_full", lambda: "full")
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "info": {"validated_ledger": {"seq": 100}}})
    # third arg is the errors dict fetch_issuer now records reasons into
    monkeypatch.setattr(W, "fetch_issuer", lambda i, l, e=None: {"issuer": i})
    monkeypatch.setattr(W, "read_issuer_set", lambda cur: ["rA", "rB", "rC"])
    monkeypatch.setattr(W, "read_existing", lambda cur: {})
    monkeypatch.setattr(W, "save_cursor", lambda *a: None)
    monkeypatch.setitem(__import__("sys").modules, "db", _FakeDb())

    res = W.run(dry_run=True)
    paced = [s for s in slept if s == W.SLEEP_BETWEEN_ISSUERS]
    assert len(paced) == 3, f"expected one pacing sleep per issuer, got {slept}"
    # pytest.approx, not >=: sleep_seconds is rounded to 1dp for reporting
    # while 3 * 0.2 == 0.6000000000000001 in binary float, so a bare >=
    # fails on arithmetic rather than on behaviour.
    assert res["sleep_seconds"] == pytest.approx(
        3 * W.SLEEP_BETWEEN_ISSUERS, abs=0.05)


def test_the_run_reports_its_own_request_rate(monkeypatch):
    """So a future reader can SEE the rate instead of trusting a constant."""
    monkeypatch.setattr(W.time, "sleep", lambda s: None)
    monkeypatch.setattr(W, "assert_node_full", lambda: "full")
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "info": {"validated_ledger": {"seq": 1}}})
    monkeypatch.setattr(W, "fetch_issuer", lambda i, l, e=None: {"issuer": i})
    monkeypatch.setattr(W, "read_issuer_set", lambda cur: ["rA"])
    monkeypatch.setattr(W, "read_existing", lambda cur: {})
    monkeypatch.setattr(W, "save_cursor", lambda *a: None)
    monkeypatch.setitem(__import__("sys").modules, "db", _FakeDb())
    res = W.run(dry_run=True)
    for k in ("rpc_per_sec_wall", "rpc_per_sec_busy", "overload_events",
              "rpc_errors", "node_states_seen"):
        assert k in res, k


# ── backoff is EXERCISED, and never retries into the wall ───────────

def test_a_503_backs_off_instead_of_retrying_at_speed(monkeypatch):
    waits = []
    monkeypatch.setattr(W.time, "sleep", lambda s: waits.append(s))
    monkeypatch.setattr(W, "OVERLOAD_EVENTS", 0, raising=False)

    class P:
        returncode = 0
        stdout = "Server is overloaded\n503"

    monkeypatch.setattr(W.subprocess, "run", lambda *a, **k: P())
    W.rpc("server_info", {}, tries=2)
    assert waits, "a 503 must cause a wait"
    assert min(waits) >= W.OVERLOAD_BACKOFF_SECONDS[0], (
        f"waited {waits}; a sub-second retry into a 503 is the original bug"
    )


def test_repeated_overload_aborts_the_whole_run(monkeypatch):
    monkeypatch.setattr(W.time, "sleep", lambda s: None)
    monkeypatch.setattr(W, "OVERLOAD_EVENTS", W.MAX_OVERLOAD_EVENTS,
                        raising=False)

    class P:
        returncode = 0
        stdout = "Server is overloaded\n503"

    monkeypatch.setattr(W.subprocess, "run", lambda *a, **k: P())
    with pytest.raises(W.NodeOverloaded):
        W.rpc("account_info", {"account": "rX"})


def test_a_non_full_node_refuses_to_start(monkeypatch):
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "info": {"server_state": "syncing"}})
    with pytest.raises(W.NodeOverloaded):
        W.assert_node_full()


def test_a_full_node_is_accepted(monkeypatch):
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "info": {"server_state": "full"}})
    assert W.assert_node_full() == "full"


# ── cursor + limit ─────────────────────────────────────────────────

def test_limit_bounds_the_walk(monkeypatch):
    seen = []
    monkeypatch.setattr(W.time, "sleep", lambda s: None)
    monkeypatch.setattr(W, "assert_node_full", lambda: "full")
    monkeypatch.setattr(W, "rpc", lambda m, p, tries=3: {
        "info": {"validated_ledger": {"seq": 1}}})
    monkeypatch.setattr(W, "fetch_issuer",
                        lambda i, l, e=None: seen.append(i) or {"issuer": i})
    monkeypatch.setattr(W, "read_issuer_set",
                        lambda cur: [f"r{i}" for i in range(50)])
    monkeypatch.setattr(W, "read_existing", lambda cur: {})
    monkeypatch.setattr(W, "save_cursor", lambda *a: None)
    monkeypatch.setitem(__import__("sys").modules, "db", _FakeDb())
    res = W.run(dry_run=True, limit=5)
    assert len(seen) == 5
    assert res["issuers_walked"] == 5 and res["issuers_in_set"] == 50


def test_cursor_roundtrips(tmp_path, monkeypatch):
    """A killed run must resume. The 2026-11-29 run was SIGTERMed at 7,500 of
    14,368 and every bit of that work was discarded because nothing was
    written down."""
    p = tmp_path / "cur.json"
    monkeypatch.setattr(W, "CURSOR_PATH", str(p))
    W.save_cursor("rLAST", 7500, 14368)
    got = W.load_cursor()
    assert got["last_issuer"] == "rLAST"
    assert got["done"] == 7500 and got["total"] == 14368


def test_missing_cursor_is_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(W, "CURSOR_PATH", str(tmp_path / "nope.json"))
    assert W.load_cursor() == {}


class _FakeDb:
    @staticmethod
    def pg_connect():
        return _FakeConn()


class _FakeConn:
    def cursor(self):
        return _FakeCur()

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeCur:
    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return []

    def fetchone(self):
        return (0,)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
