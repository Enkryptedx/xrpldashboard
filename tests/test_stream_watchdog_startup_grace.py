"""
The xrpl_stream watchdog must not kill a session that has not started yet.

Incident this pins (measured 2026-12-09): `xrpld` acked `subscribe` at
06:44:51 UTC but was not yet publishing, and the in-process `ws-watchdog`
thread called `os._exit(1)` at 06:47:51 UTC -- exactly 3m00s later, having
processed ZERO stream messages. The same 3m00s shape appears on 2026-11-11 and
twice on 2026-11-14. There is no systemd watchdog involved (`WatchdogUSec=0` on
every unit, no timer, no cron); the kill is entirely in `xrpl_stream.py`.

The fix is a startup grace with the two bounds the owner asked for -- "no kill
before N messages or M minutes after connect" -- and these tests exist to stop
either half from rotting:

  (a) the 2026-12-09 case: 180s after connect with zero stream messages must
      NOT kill  <-- DISCRIMINATING CASE: the pre-change rule killed here
  (b) steady state: messages flowed, then 180s of silence, MUST still kill
  (c) the M bound: the grace cannot last forever -- after M minutes with still
      zero messages it DOES kill, and no env value can switch that off
  (d) the N bound: N stream messages release the grace early

Hermetic: imports the pure `stream_watchdog` module and reads `xrpl_stream.py`
as text/AST. No DB, no network, no socket, no `import xrpl_stream`.
"""

import ast
import os

import pytest

import stream_watchdog
from stream_watchdog import (
    DEFAULT_IDLE_KILL_SECONDS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_STARTUP_GRACE_SECONDS,
    MAX_MIN_MESSAGES,
    MAX_STARTUP_GRACE_SECONDS,
    WatchdogSettings,
    should_kill_for_idle,
    watchdog_settings,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STREAM_PATH = os.path.join(REPO_ROOT, "xrpl_stream.py")

# A fixed, fake connect time. Nothing here reads the clock, so these tests can
# never become time bombs.
CONNECT = 1_000_000.0

DEFAULTS = WatchdogSettings(
    idle_kill_seconds=DEFAULT_IDLE_KILL_SECONDS,
    startup_grace_seconds=DEFAULT_STARTUP_GRACE_SECONDS,
    min_messages=DEFAULT_MIN_MESSAGES,
)


def pre_change_would_kill(now, last_msg_at, settings=DEFAULTS):
    """The rule as it stood at 8b633fb, verbatim in behaviour.

        idle = time.time() - last_msg_at[0]
        if idle > IDLE_KILL_SECONDS:
            ... os._exit(1)

    Kept here so the discriminating case is visible in the test rather than
    asserted from memory. It is a reference for comparison only; the code
    under test is the real helper the live thread calls.
    """
    return (now - last_msg_at) > settings.idle_kill_seconds


# --------------------------------------------------------------------------
# Knobs: named constants, env-overridable, and clamped
# --------------------------------------------------------------------------

def test_defaults_are_the_documented_values():
    s = watchdog_settings(env={})
    assert s.idle_kill_seconds == 180, "steady-state idle kill must not move"
    assert s.startup_grace_seconds == 600
    assert s.min_messages == 5
    # The grace must exceed the measured failure shape, or it fixes nothing.
    assert s.startup_grace_seconds > 180


def test_env_overrides_are_read():
    s = watchdog_settings(env={
        "STREAM_WATCHDOG_IDLE_KILL_SECONDS": "240",
        "STREAM_WATCHDOG_STARTUP_GRACE_SECONDS": "900",
        "STREAM_WATCHDOG_MIN_MESSAGES": "12",
    })
    assert s == WatchdogSettings(240, 900, 12)


@pytest.mark.parametrize("junk", ["", "abc", None, "   ", "1,000"])
def test_junk_env_falls_back_to_defaults(junk):
    s = watchdog_settings(env={
        "STREAM_WATCHDOG_IDLE_KILL_SECONDS": junk,
        "STREAM_WATCHDOG_STARTUP_GRACE_SECONDS": junk,
        "STREAM_WATCHDOG_MIN_MESSAGES": junk,
    })
    assert s == DEFAULTS, "a typo'd unit file must not change the watchdog"


def test_env_cannot_configure_an_unbounded_grace():
    """No environment value may disable the watchdog -- only delay it."""
    for raw in ["99999999", "1e12", str(10 ** 9)]:
        s = watchdog_settings(env={"STREAM_WATCHDOG_STARTUP_GRACE_SECONDS": raw})
        assert s.startup_grace_seconds == MAX_STARTUP_GRACE_SECONDS
    s = watchdog_settings(env={"STREAM_WATCHDOG_MIN_MESSAGES": "99999999"})
    assert s.min_messages == MAX_MIN_MESSAGES
    # And a hair-trigger is clamped from the other side.
    s = watchdog_settings(env={"STREAM_WATCHDOG_IDLE_KILL_SECONDS": "0"})
    assert s.idle_kill_seconds >= 30


# --------------------------------------------------------------------------
# (a) the 2026-12-09 case -- THE DISCRIMINATING CASE
# --------------------------------------------------------------------------

def test_a_no_kill_180s_after_connect_with_zero_messages():
    """06:44:51 subscribe ack, 06:47:51 kill, zero stream messages.

    The ack is a 'response': it refreshed `last_msg_at` and proved the socket
    was open, but said nothing about the node publishing.
    """
    ack_at = CONNECT + 0.4           # the subscribe ack, 400ms after connect
    now = CONNECT + 181.0            # 3m00s later, as measured

    assert should_kill_for_idle(
        now, CONNECT, ack_at, 0, settings=DEFAULTS
    ) is False, "a node that has not started publishing must not be killed"

    # This is what makes it the discriminating case: the old rule killed here.
    assert pre_change_would_kill(now, ack_at) is True


def test_a_holds_for_the_whole_grace_window():
    for offset in (181, 240, 300, 420, 599):
        assert should_kill_for_idle(
            CONNECT + offset, CONNECT, CONNECT + 0.4, 0, settings=DEFAULTS
        ) is False, f"killed at +{offset}s with zero stream messages"


# --------------------------------------------------------------------------
# (b) steady state must be byte-for-byte the old behaviour
# --------------------------------------------------------------------------

def test_b_steady_state_still_kills_after_180s_of_silence():
    """Messages flowed, then the socket went quiet. Unchanged from before."""
    connected = CONNECT
    last_msg = CONNECT + 3600.0      # an hour of healthy traffic
    now = last_msg + 181.0

    assert should_kill_for_idle(now, connected, last_msg, 50_000, settings=DEFAULTS) is True
    # Old and new agree once the stream is established -- that is the point.
    assert pre_change_would_kill(now, last_msg) is True


def test_b_steady_state_does_not_kill_below_the_idle_window():
    last_msg = CONNECT + 3600.0
    for idle in (0, 1, 100, 150, 179, 180):
        now = last_msg + idle
        assert should_kill_for_idle(
            now, CONNECT, last_msg, 50_000, settings=DEFAULTS
        ) is False, f"killed at only {idle}s idle"


def test_b_a_quiet_patch_inside_the_grace_window_still_kills_once_established():
    """The grace is about the stream never starting, not about being young.

    A session that reached N messages 10s after connect and then went silent
    for 181s is killed even though it is still inside the M-minute window.
    """
    last_msg = CONNECT + 10.0
    now = last_msg + 181.0           # +191s since connect, well inside 600s
    assert should_kill_for_idle(now, CONNECT, last_msg, DEFAULT_MIN_MESSAGES,
                               settings=DEFAULTS) is True


# --------------------------------------------------------------------------
# (c) the M bound -- grace cannot last forever
# --------------------------------------------------------------------------

def test_c_grace_expires_after_m_seconds_with_still_zero_messages():
    s = DEFAULTS
    # One tick before the window closes: still holding.
    assert should_kill_for_idle(
        CONNECT + s.startup_grace_seconds - 1, CONNECT, CONNECT + 0.4, 0, settings=s
    ) is False
    # At and past the window: the watchdog does its job again.
    assert should_kill_for_idle(
        CONNECT + s.startup_grace_seconds, CONNECT, CONNECT + 0.4, 0, settings=s
    ) is True
    assert should_kill_for_idle(
        CONNECT + s.startup_grace_seconds + 60, CONNECT, CONNECT + 0.4, 0, settings=s
    ) is True


def test_c_no_env_value_can_make_the_grace_permanent():
    """The failure mode worse than the bug: a silently disabled watchdog.

    For every configurable setting, a session with zero messages is killed by
    the time MAX_STARTUP_GRACE_SECONDS has elapsed.
    """
    for raw in ["0", "600", "3600", "99999999", "abc", "1e12"]:
        s = watchdog_settings(env={
            "STREAM_WATCHDOG_STARTUP_GRACE_SECONDS": raw,
            "STREAM_WATCHDOG_MIN_MESSAGES": "99999999",
        })
        now = CONNECT + MAX_STARTUP_GRACE_SECONDS + s.idle_kill_seconds + 1
        assert should_kill_for_idle(now, CONNECT, CONNECT + 0.4, 0, settings=s) is True, (
            f"grace never expired with STREAM_WATCHDOG_STARTUP_GRACE_SECONDS={raw!r}"
        )


def test_c_grace_of_zero_restores_the_exact_pre_change_behaviour():
    s = watchdog_settings(env={"STREAM_WATCHDOG_STARTUP_GRACE_SECONDS": "0"})
    for offset in (181, 300, 1000):
        now = CONNECT + offset
        assert should_kill_for_idle(now, CONNECT, CONNECT + 0.4, 0, settings=s) \
            == pre_change_would_kill(now, CONNECT + 0.4, s)


# --------------------------------------------------------------------------
# (d) the N bound -- N messages release the grace early
# --------------------------------------------------------------------------

def test_d_n_messages_release_the_grace_early():
    s = DEFAULTS
    last_msg = CONNECT + 30.0
    now = last_msg + 181.0           # +211s since connect: inside the M window

    # One message short of N: still protected.
    assert should_kill_for_idle(
        now, CONNECT, last_msg, s.min_messages - 1, settings=s
    ) is False
    # At N: established, so the idle kill is live again.
    assert should_kill_for_idle(
        now, CONNECT, last_msg, s.min_messages, settings=s
    ) is True


def test_d_min_messages_is_tunable_and_respected():
    s = watchdog_settings(env={"STREAM_WATCHDOG_MIN_MESSAGES": "50"})
    last_msg = CONNECT + 30.0
    now = last_msg + 181.0
    assert should_kill_for_idle(now, CONNECT, last_msg, 49, settings=s) is False
    assert should_kill_for_idle(now, CONNECT, last_msg, 50, settings=s) is True


def test_grace_release_is_monotonic_within_a_session():
    """Once released, the grace never comes back.

    `msgs_seen` only grows and `now` only advances, so a released grace cannot
    re-arm and shield a socket that dies later in the same session.
    """
    s = DEFAULTS
    released = stream_watchdog.in_startup_grace(
        CONNECT + 5, CONNECT, s.min_messages, settings=s
    )
    assert released is False
    for now in (CONNECT + 6, CONNECT + 100, CONNECT + 10_000):
        for seen in (s.min_messages, s.min_messages + 1, 10 ** 6):
            assert stream_watchdog.in_startup_grace(now, CONNECT, seen, settings=s) is False


def test_grace_never_makes_the_watchdog_more_aggressive():
    """The grace may only ever SUPPRESS a kill, never cause one."""
    s = DEFAULTS
    for idle in (0, 1, 60, 179.9, 180):
        for seen in (0, 1, s.min_messages, 10 ** 6):
            for since_connect in (0, 10, 600, 100_000):
                now = CONNECT + since_connect
                assert should_kill_for_idle(
                    now, CONNECT, now - idle, seen, settings=s
                ) is False


# --------------------------------------------------------------------------
# The live call site: the thread must use the helper, not a copy of it
# --------------------------------------------------------------------------

def _stream_tree():
    with open(STREAM_PATH, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def _watchdog_fn(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "watchdog":
            return node
    raise AssertionError("no `watchdog` function in xrpl_stream.py")


def test_the_watchdog_thread_calls_the_pure_helper():
    """Locks the real call site, so these tests cannot pass a dead copy."""
    wd = _watchdog_fn(_stream_tree())
    calls = [
        n for n in ast.walk(wd)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Attribute) and n.func.attr == "should_kill_for_idle")
            or (isinstance(n.func, ast.Name) and n.func.id == "should_kill_for_idle")
        )
    ]
    assert len(calls) == 1, f"expected one should_kill_for_idle call, found {len(calls)}"


def test_the_only_hard_exit_is_gated_by_that_call():
    tree = _stream_tree()
    wd = _watchdog_fn(tree)

    def hard_exits(node):
        return [
            n for n in ast.walk(node)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "_exit"
        ]

    in_wd = hard_exits(wd)
    assert len(in_wd) == 1, f"expected one os._exit in watchdog, found {len(in_wd)}"
    # No other os._exit anywhere in the module could bypass the decision.
    assert len(hard_exits(tree)) == 1

    helper_call = [
        n for n in ast.walk(wd)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute) and n.func.attr == "should_kill_for_idle"
    ][0]
    assert helper_call.lineno < in_wd[0].lineno, \
        "the hard exit must come after the decision, not beside it"


def test_the_watchdog_no_longer_decides_on_idle_alone():
    """The pre-change condition must not survive next to the helper call."""
    wd = _watchdog_fn(_stream_tree())
    bare = [
        n for n in ast.walk(wd)
        if isinstance(n, ast.Compare)
        and any(isinstance(c, ast.Name) and c.id == "IDLE_KILL_SECONDS"
                for c in n.comparators)
        and isinstance(n.left, ast.Name) and n.left.id == "idle"
    ]
    # `idle > IDLE_KILL_SECONDS` may only survive as a log throttle, i.e.
    # inside the not-killing branch. Assert it never reaches the exit.
    for cmp_node in bare:
        assert cmp_node.lineno > [
            n.lineno for n in ast.walk(wd)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "should_kill_for_idle"
        ][0], "an idle-only comparison precedes the watchdog decision"


def test_the_subscribe_ack_is_not_counted_as_a_stream_message():
    """The 2026-12-09 ack refreshed last_msg_at; it must not release grace.

    Structural: the `stream_msgs_seen` increment sits after the
    `type == "response": continue` guard in the message loop.
    """
    tree = _stream_tree()
    loop = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.For) and isinstance(node.iter, ast.Name)
                and node.iter.id == "client"):
            loop = node
    assert loop is not None, "no `for msg in client:` loop found"

    ack_guard = [
        n for n in loop.body
        if isinstance(n, ast.If)
        and any(isinstance(c, ast.Constant) and c.value == "response"
                for c in ast.walk(n))
        and any(isinstance(c, ast.Continue) for c in ast.walk(n))
    ]
    assert len(ack_guard) == 1, "the subscribe-ack guard moved or vanished"

    increments = [
        n for n in loop.body
        if isinstance(n, ast.AugAssign)
        and isinstance(n.target, ast.Subscript)
        and isinstance(n.target.value, ast.Name)
        and n.target.value.id == "stream_msgs_seen"
    ]
    assert len(increments) == 1, "stream_msgs_seen is not incremented exactly once"
    assert increments[0].lineno > ack_guard[0].lineno, \
        "stream_msgs_seen is counted before the subscribe-ack guard"
