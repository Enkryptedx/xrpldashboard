"""
Pure decision logic for the xrpl_stream websocket watchdog.

Why its own module: the watchdog that decides to `os._exit(1)` lives inside a
closure in `xrpl_stream.py`, which imports `xrpl-py`, `certifi` and `db`. This
module has no third-party imports and no I/O, so the kill decision is testable
without a websocket, a node, a DB, or xrpl-py installed. The live watchdog
thread calls `should_kill_for_idle()` directly -- there is deliberately no
second copy of the condition anywhere, so a test of this function is a test of
the real call site.

The defect this exists to fix (measured 2026-12-09 06:47:51 UTC, and the same
3m00s shape on 2026-11-11 and twice on 2026-11-14): `last_msg_at` is seeded at
connect and the watchdog thread starts immediately, so a node that has ACKED
`subscribe` but has not yet begun publishing looks identical to a silently dead
socket. The watchdog exited exactly 180s after the ack having processed ZERO
stream messages, and launchd/systemd restarted into the same race.

The fix is a startup grace period with two bounds, per the owner's wording --
"no kill before N messages or M minutes after connect":

  * N = min_messages. Once N stream messages have arrived the stream is proven
    established and the grace is released PERMANENTLY for that session; the
    180s idle kill then behaves exactly as it did before this module existed.
  * M = startup_grace_seconds. The grace is also bounded by wall time since
    connect, so a node that never publishes is still killed and restarted.

Both bounds are necessary. N alone would leave the watchdog disabled forever
against a node that never publishes; M alone would re-open the original race
for any stream that is quiet for 180s shortly after a slow start.
"""

from collections import namedtuple
import os

# --- Defaults ---------------------------------------------------------------
#
# Unchanged from the hard-coded value this module replaces. Raised 90s -> 180s
# on 2026-09-08 after two benign restarts traced to rippled consensus
# `establish` phases legitimately quieting the tx-subscribe channel for
# 100-150s.
DEFAULT_IDLE_KILL_SECONDS = 180

# The only measured pre-publish silence is a LOWER bound: the watchdog killed
# the process at 180s, so how much longer the node would have stayed quiet is
# unknown. 600s is 3.3x that known bound, which covers a slow `subscribe` ack
# plus a full consensus round with room to spare, while still restarting a
# genuinely dead startup inside 10 minutes.
DEFAULT_STARTUP_GRACE_SECONDS = 600

# One message could be a stray, a retried ack or a single late broadcast. On
# XRPL mainnet the transaction stream delivers tens of messages per ledger
# (~3-4s), so 5 messages arrive within a second or two of real publishing --
# the grace is released essentially as soon as the stream is genuinely up, but
# not by a single lucky frame.
DEFAULT_MIN_MESSAGES = 5

# --- Hard ceilings ----------------------------------------------------------
#
# A grace period that can be configured to never end is a worse bug than the
# one being fixed: it would silently disable the watchdog, which is the only
# thing that detects a dead socket (the iterator raises nothing). These caps
# are applied AFTER the env read, so no environment value can disable the
# watchdog -- only delay it.
MAX_STARTUP_GRACE_SECONDS = 3600
MAX_MIN_MESSAGES = 1000

# Floors/ceilings for the idle window itself, so an env typo cannot turn the
# watchdog into a hair-trigger or switch it off.
MIN_IDLE_KILL_SECONDS = 30
MAX_IDLE_KILL_SECONDS = 3600

ENV_IDLE_KILL = "STREAM_WATCHDOG_IDLE_KILL_SECONDS"
ENV_STARTUP_GRACE = "STREAM_WATCHDOG_STARTUP_GRACE_SECONDS"
ENV_MIN_MESSAGES = "STREAM_WATCHDOG_MIN_MESSAGES"

WatchdogSettings = namedtuple(
    "WatchdogSettings",
    ["idle_kill_seconds", "startup_grace_seconds", "min_messages"],
)


def _clamped_int(raw, default, low, high):
    """Parse `raw` as an int and clamp it to [low, high]; junk -> `default`.

    Never raises: this runs at import time inside an always-on service, and a
    typo'd unit file must not stop the stream from starting.
    """
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def watchdog_settings(env=None):
    """Resolve the three watchdog knobs from `env` (defaults to os.environ).

    Takes the mapping as an argument so tests read real env parsing without
    mutating the process environment.
    """
    env = os.environ if env is None else env
    return WatchdogSettings(
        idle_kill_seconds=_clamped_int(
            env.get(ENV_IDLE_KILL),
            DEFAULT_IDLE_KILL_SECONDS,
            MIN_IDLE_KILL_SECONDS,
            MAX_IDLE_KILL_SECONDS,
        ),
        startup_grace_seconds=_clamped_int(
            env.get(ENV_STARTUP_GRACE),
            DEFAULT_STARTUP_GRACE_SECONDS,
            0,
            MAX_STARTUP_GRACE_SECONDS,
        ),
        min_messages=_clamped_int(
            env.get(ENV_MIN_MESSAGES),
            DEFAULT_MIN_MESSAGES,
            1,
            MAX_MIN_MESSAGES,
        ),
    )


# Resolved once at import. The stream is a long-lived service, so a knob change
# takes effect on its next restart -- same as every other constant in
# xrpl_stream.py.
SETTINGS = watchdog_settings()


def in_startup_grace(now, connected_at, msgs_seen, settings=None):
    """True while this session is still in its startup grace window.

    Grace requires BOTH bounds to still hold: fewer than `min_messages` stream
    messages seen (so the stream is not yet proven established) AND less than
    `startup_grace_seconds` elapsed since connect. Once either releases, it
    stays released for the life of the session -- `msgs_seen` only grows and
    `now` only advances.
    """
    s = SETTINGS if settings is None else settings
    if msgs_seen >= s.min_messages:
        return False
    return (now - connected_at) < s.startup_grace_seconds


def should_kill_for_idle(now, connected_at, last_msg_at, msgs_seen, settings=None):
    """Should the watchdog force-close the socket and exit?

    `msgs_seen` counts STREAM messages only -- the `subscribe` ack is a
    'response' and is excluded by the caller, because the 2026-12-09 kill
    happened 180s after an ack that proved nothing about publishing.

    Steady state is unchanged: with `msgs_seen >= min_messages` this is exactly
    `(now - last_msg_at) > idle_kill_seconds`.
    """
    s = SETTINGS if settings is None else settings
    if (now - last_msg_at) <= s.idle_kill_seconds:
        return False
    return not in_startup_grace(now, connected_at, msgs_seen, settings=s)
