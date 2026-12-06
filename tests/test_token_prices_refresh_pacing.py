"""The live reserve re-read must be paced at <=1 request/second.

Why (2026-12-06): the first cut of `refresh_reserves_from_node` had NO pacing
and issued every `amm_info` back-to-back. Measured in production: ~11 calls in
0.09s (>100 req/s) for 97 pools. It completed and the node served all of them,
but a burst is not a pacing policy, and the full set is ~231 pools.

Charlie ruling: <=1 req/s. These tests pin the rate, that the first request is
not needlessly delayed, and -- the one that actually matters under failure --
that a raising request is still paced, so a sick node is not hammered.

Hermetic: a virtual clock advances only when the code sleeps, so the suite
asserts real pacing arithmetic without ever sleeping.
"""

from __future__ import annotations

import token_prices as tp

TOK = "524C555344000000000000000000000000000000"
ISS = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"

# xrpl-py validates currency codes: a 1- or 2-char code raises
# "Invalid currency X" when IssuedCurrency is constructed, which would make
# the client never be called and these pacing assertions vacuous. Use real
# 3-char codes.
CODES = ["AAA", "BBB", "CCC", "DDD", "EEE",
         "FFF", "GGG", "HHH", "III", "JJJ"]


def pool(cur, xrp=5000.0, tok=1000.0):
    return {"kind": "xrp_first", "amm_account": "rAMM",
            "asset_a": {"currency": "XRP"},
            "asset_b": {"currency": cur, "issuer": ISS},
            "amount_a": xrp, "amount_b": tok}


def amm_result(cur):
    return {"amm": {"amount": "2083513874373",
                    "amount2": {"currency": cur, "issuer": ISS,
                                "value": "1610494.215447"}}}


class VirtualClock:
    """Time advances ONLY when the code under test sleeps."""

    def __init__(self, drift=0.0):
        self.t = 0.0
        self.sleeps = []
        self.drift = drift          # seconds each read_at advances on its own

    def now(self):
        self.t += self.drift
        return self.t

    def sleep(self, seconds):
        assert seconds > 0, f"sleep called with non-positive {seconds}"
        self.sleeps.append(seconds)
        self.t += seconds


class Resp:
    def __init__(self, result):
        self.result = result


class Client:
    def __init__(self, by_currency):
        self.by_currency = by_currency
        self.asked = []

    def request(self, req):
        cur = req.asset2.currency
        self.asked.append(cur)
        r = self.by_currency.get(cur)
        if isinstance(r, BaseException):
            raise r
        return Resp(r)


def run(pools, by_currency, rps=None, drift=0.0):
    clk = VirtualClock(drift=drift)
    c = Client(by_currency)
    fresh, stats = tp.refresh_reserves_from_node(
        pools, client=c, rps=rps, sleep=clk.sleep, clock=clk.now,
    )
    return fresh, stats, clk, c


# ------------------------------------------------------------------ rate

def test_default_rate_is_at_most_one_per_second():
    assert tp.DEFAULT_REFRESH_RPS <= 1.0


def test_ten_requests_take_at_least_nine_seconds_of_virtual_time():
    curs = list(CODES)
    pools = [pool(c) for c in curs]
    _, _, clk, client = run(pools, {c: amm_result(c) for c in curs})
    assert len(client.asked) == 10
    # 10 requests at <=1/s means >= 9 intervals of 1s between starts.
    assert clk.t >= 9.0, clk.t
    # Rate is INTERVALS over elapsed time, not requests over elapsed time:
    # N requests span N-1 gaps, so requests/elapsed overstates it (10/9 =
    # 1.11) and would fail against a correctly-paced loop.
    effective_rps = (len(client.asked) - 1) / clk.t
    assert effective_rps <= 1.0 + 1e-9, effective_rps


def test_no_sleep_before_the_first_request():
    """An opening sleep would just add an idle second to every run."""
    _, _, clk, client = run([pool("AAA")], {"AAA": amm_result("AAA")})
    assert client.asked == ["AAA"]
    assert clk.sleeps == []


def test_sleep_count_is_one_fewer_than_requests():
    curs = CODES[:4]
    _, _, clk, client = run([pool(c) for c in curs],
                            {c: amm_result(c) for c in curs})
    assert len(client.asked) == 4
    assert len(clk.sleeps) == 3


def test_each_sleep_is_the_full_interval_when_requests_are_instant():
    curs = CODES[:3]
    _, _, clk, client = run([pool(c) for c in curs],
                            {c: amm_result(c) for c in curs})
    # Non-emptiness first: `all()` over an empty list is True, so without
    # this the assertion below would pass on a loop that never paced.
    assert len(client.asked) == 3
    assert len(clk.sleeps) == 2, clk.sleeps
    assert all(abs(s - 1.0) < 1e-9 for s in clk.sleeps), clk.sleeps


def test_rps_override_is_honoured():
    curs = CODES[:5]
    _, _, clk, _ = run([pool(c) for c in curs],
                       {c: amm_result(c) for c in curs}, rps=5.0)
    # 5 req/s -> 0.2s interval, 4 intervals
    assert all(abs(s - 0.2) < 1e-9 for s in clk.sleeps), clk.sleeps
    assert abs(clk.t - 0.8) < 1e-9


def test_absurd_rps_is_clamped_not_divided_by_zero():
    curs = CODES[:2]
    _, _, clk, _ = run([pool(c) for c in curs],
                       {c: amm_result(c) for c in curs}, rps=0.0)
    # max(rps, 0.1) -> 10s interval; the point is it does not raise.
    assert clk.sleeps and clk.sleeps[0] == 10.0


# --------------------------------------------------------- slow requests

def test_no_sleep_when_the_request_itself_took_longer_than_the_interval():
    """If the node is already slower than the pacing floor, do not add delay
    on top -- the interval is a minimum between starts, not a per-call tax."""
    curs = CODES[:3]
    _, _, clk, client = run([pool(c) for c in curs],
                            {c: amm_result(c) for c in curs}, drift=2.0)
    assert len(client.asked) == 3
    assert clk.sleeps == [], clk.sleeps


# ------------------------------------------------------- failure pacing

def test_a_failing_request_is_still_paced():
    """The case that matters most: a node returning errors must not be
    retried at full speed."""
    curs = CODES[:3]
    _, stats, clk, client = run(
        [pool(c) for c in curs],
        {c: RuntimeError("node down") for c in curs},
    )
    assert stats["failed"] == 3
    assert len(client.asked) == 3
    assert len(clk.sleeps) == 2, clk.sleeps
    assert clk.t >= 2.0


def test_mixed_success_and_failure_is_paced_uniformly():
    _, stats, clk, client = run(
        [pool("AAA"), pool("BBB"), pool("CCC")],
        {"AAA": amm_result("AAA"), "BBB": RuntimeError("boom"),
         "CCC": amm_result("CCC")},
    )
    assert stats["refreshed"] == 2 and stats["failed"] == 1
    assert len(clk.sleeps) == 2


def test_pools_below_floor_cost_no_requests_and_no_sleep():
    _, _, clk, client = run([pool("AAA", xrp=10.0), pool("BBB", xrp=10.0)], {})
    assert client.asked == [] and clk.sleeps == []


def test_full_set_projection_stays_under_the_hourly_budget():
    """231 priced pools at <=1/s must fit inside the hourly cadence with
    room to spare, or the pacing floor would starve the walker."""
    interval = 1.0 / max(tp.DEFAULT_REFRESH_RPS, 0.1)
    projected = 231 * interval
    assert projected < 1800, projected   # < half an hour
