"""Startup ledger backfill for `xrpl_stream.py` — pure decision helpers.

Charlie's ruling 2026-12-09: make restarts HARMLESS rather than rarer. The
host keeps patching itself on the stock unattended-upgrade schedule and keeps
restarting services automatically; the code is what becomes restart-tolerant.
So on startup the stream replays the ledgers it missed while it was down,
from our own node, BEFORE subscribing to the live feed.

Two hard constraints, both measured, both easy to get wrong.

1. THE GAP COMES FROM A DURABLE MARK, NEVER FROM `events`.
   `events.ledger_index` is written only for whale-sized transfers and
   watchlisted accounts. Measured over 22,189 healthy ledgers
   (108843000-108865189): only 1,933 ledgers appear at all — 8.7% coverage,
   mean index gap 11.45, **max gap 139**. The real Dec 9 outage lost 80
   ledgers. So a quiet-but-healthy stretch leaves gaps in `events` LARGER
   than a genuine outage: unrecorded != missed. Inferring the gap from
   `events` would manufacture thousands of phantom missed ledgers and replay
   them. Hence `missed_range()` takes `last_processed` from
   `stream_ledger_progress` and nothing else. It never reads `events`, and
   `test_the_gap_is_never_inferred_from_events` pins that.

2. NO DOUBLE-COUNTING.
   Only `events` is replay-safe as written. Every other sink the handlers
   feed is additive or has no dedup key, so replaying through it would
   corrupt a published figure. The scope is therefore deliberately narrow and
   the exclusions are explicit — see REPLAY_SAFE / REPLAY_EXCLUDED below.

Also measured: process uptime != data flow. On Dec 9 `rippled` itself
restarted in the upgrade window and reached `STATE->full` only at 06:48:49,
while the stream had already subscribed at 06:44:24 and 06:44:51 and received
nothing. So the backfill must confirm the node is synced AND actually holds
the wanted range before trusting it.

Pure module: no I/O, no DB, no network, no third-party imports.
"""

from __future__ import annotations

import os
from collections import namedtuple

# Ledger cadence measured 2026-12-09: 3.86 s.
#
# Default cap 2000 ledgers ~= 2.1 h of outage. Rationale: it comfortably
# covers every outage actually measured in 30 days (the worst was Dec 9 at 80
# ledgers; next worst Nov 14 at 122-130), while bounding the work a boot can
# take on. Past the cap we refuse and say so loudly rather than stall startup
# replaying hours of history — a long outage is an operator event, not
# something to paper over silently at boot.
DEFAULT_REPLAY_CAP = 2000
CAP_ENV = "STREAM_BACKFILL_MAX_LEDGERS"

# Handlers safe to re-run over an already-processed ledger.
#   events: INSERT ... ON CONFLICT (tx_hash) DO NOTHING  (db.py:2933)
# Replay is a true no-op for rows already present, so the whale/watchlist
# series ends up complete across a restart.
REPLAY_SAFE = ("whale_handler",)

# Handlers deliberately NOT run during replay, with the measured reason.
# Every one of these was read before exclusion; none is excluded on a hunch.
REPLAY_EXCLUDED = {
    "token_event_handler": (
        "token_volume is ADDITIVE: ON CONFLICT (currency, issuer, "
        "hour_bucket, path_type) DO UPDATE SET trade_count = "
        "token_volume.trade_count + EXCLUDED.trade_count, volume_xrp = "
        "token_volume.volume_xrp + EXCLUDED.volume_xrp (db.py:2966). "
        "Replay would inflate published volume and trade counts."
    ),
    "pulse_handler": (
        "tx_pulse is a SQLite ring buffer in events.db with no dedup key "
        "(INSERT INTO tx_pulse (ts, amount_drops, currency) VALUES (?,?,?)) "
        "and is rolling-pruned. Replay would duplicate rows, and the series "
        "is ephemeral anyway."
    ),
    "amm_pool_event_handler": (
        "amm_pool_events is a plain INSERT ... VALUES with NO conflict "
        "clause at all (db.py:3794). Replay duplicates rows outright."
    ),
    "tx_type_bucket_handler": (
        "upsert_tx_type_counts(deltas) applies deltas (db.py:3001), so it is "
        "additive. Replay would inflate the type mix."
    ),
    "ledger_entry_type_witness_handler": (
        "Flushes counters, same additive problem as the type mix."
    ),
    "amm_create_handler": (
        "Writes amm_index_incremental.json and bumps in-memory counters. "
        "Keyed by account so the index itself would survive, but the "
        "counters are additive; excluded for the same reason and because an "
        "AMMCreate in a 2000-ledger window is picked up by the next full "
        "AMM scan regardless."
    ),
    "new_token_handler": (
        "Bumps new_tokens_seen and writes first-seen state. First-seen is "
        "set-like, but the counter is additive and a replayed first-seen "
        "would re-date a token. Excluded."
    ),
}

# What a reader of the dashboard should understand after a restart:
# the whale/event series is COMPLETE across the gap; the volume, pulse,
# AMM-event and tx-type series keep a visible hole for the outage window and
# are not retroactively filled. A visible hole beats a silently inflated
# figure.
NOT_BACKFILLED_SERIES = (
    "token_volume (per-token volume + trade counts)",
    "tx_pulse (payment pulse ring buffer)",
    "amm_pool_events (AMM deposit/withdraw events)",
    "tx_type_counts (transaction type mix)",
    "ledger_entry_type witness counters",
)

# How often the durable mark is actually written to Postgres (2026-12-09,
# Charlie's follow-up to #271).
#
# The mark advances in memory on every ledger, but ledgers close every ~3.86 s
# (measured), so writing on each one is ~15.5 UPDATEs a minute, every minute,
# forever — for a value whose only consumer is the next process start.
# Throttling to once a minute cuts that by ~94% (15.5/min -> 1/min).
#
# Why the staleness it introduces is safe, and not merely tolerable: on an
# unclean exit the mark can trail reality by up to one interval, i.e. ~15
# ledgers. The next startup therefore replays those ~15 ledgers. The ONLY
# sink the replay feeds is `events`, which is
# INSERT ... ON CONFLICT (tx_hash) DO NOTHING — so re-replaying an already
# recorded ledger inserts nothing. Trailing slightly is strictly better than
# the alternative error: a mark written AHEAD of what was processed would
# skip ledgers permanently, and no later run could tell.
MARK_FLUSH_SECONDS = 60
MARK_FLUSH_ENV = "STREAM_MARK_FLUSH_SECONDS"

Plan = namedtuple("Plan", "start end count reason")

# reason values
OK = "ok"
NO_MARK = "no_mark"
NO_GAP = "no_gap"
NOT_SYNCED = "node_not_synced"
MISSING_RANGE = "node_missing_range"
OVER_CAP = "gap_exceeds_cap"


def replay_cap(env=None) -> int:
    """Cap from the environment, clamped. Junk falls back to the default."""
    env = os.environ if env is None else env
    try:
        v = int(str(env.get(CAP_ENV, DEFAULT_REPLAY_CAP)).strip())
    except Exception:
        return DEFAULT_REPLAY_CAP
    if v < 0:
        return 0
    return min(v, 50000)


def parse_complete_ledgers(s):
    """Parse rippled's `complete_ledgers`, e.g. '108820006-108877023'.

    Accepts comma-separated ranges and bare single indexes. Returns a list of
    inclusive (lo, hi) tuples. 'empty' and junk yield [] — which makes
    `node_holds` False, so an unreadable value fails CLOSED rather than
    assuming the node has the data.
    """
    out = []
    if not s:
        return out
    for part in str(s).split(","):
        part = part.strip()
        if not part or part.lower() == "empty":
            continue
        try:
            if "-" in part:
                lo_s, hi_s = part.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
            else:
                lo = hi = int(part)
        except Exception:
            continue
        if lo <= hi:
            out.append((lo, hi))
    return out


def node_holds(ranges, lo, hi) -> bool:
    """True only if a SINGLE advertised range covers [lo, hi] entirely.

    Deliberately not a union: a gap between two advertised ranges inside
    [lo, hi] would mean the node cannot serve part of the replay, and we want
    that to read as 'cannot' rather than 'can'.
    """
    return any(r_lo <= lo and hi <= r_hi for r_lo, r_hi in ranges)


def missed_range(last_processed, current_validated, complete_ledgers,
                 cap=None, node_synced=True) -> Plan:
    """Decide what to replay. The ONLY source of the lower bound is
    `last_processed`, the durable high-water mark.

    Returns a Plan whose `reason` always explains a refusal, so the caller
    can log a specific cause instead of "no backfill".
    """
    cap = replay_cap() if cap is None else cap

    # No mark yet (fresh DB, or the migration has not been applied). We must
    # NOT guess a starting point — guessing is exactly the events-inference
    # trap. Skip and let the mark establish itself from this session on.
    if last_processed is None:
        return Plan(None, None, 0, NO_MARK)
    try:
        last_processed = int(last_processed)
        current_validated = int(current_validated)
    except Exception:
        return Plan(None, None, 0, NO_MARK)

    start = last_processed + 1
    end = current_validated - 1          # the live feed delivers current_validated onward
    if end < start:
        return Plan(None, None, 0, NO_GAP)

    count = end - start + 1
    if count > cap:
        return Plan(None, None, count, OVER_CAP)

    # Node readiness is checked AFTER the gap is known, so the log line can
    # say how much would have been replayed had the node been ready.
    if not node_synced:
        return Plan(None, None, count, NOT_SYNCED)
    if not node_holds(parse_complete_ledgers(complete_ledgers), start, end):
        return Plan(None, None, count, MISSING_RANGE)

    return Plan(start, end, count, OK)


def mark_flush_interval(env=None) -> int:
    """Flush interval in seconds, from the environment, clamped.

    0 means "write every time" (the pre-throttle behaviour), kept available
    so the throttle can be turned off without a deploy. Junk falls back to
    the default rather than disabling the write.
    """
    env = os.environ if env is None else env
    try:
        v = int(str(env.get(MARK_FLUSH_ENV, MARK_FLUSH_SECONDS)).strip())
    except Exception:
        return MARK_FLUSH_SECONDS
    if v < 0:
        return 0
    return min(v, 3600)


def should_flush_mark(now, last_flush_at, interval=None) -> bool:
    """True when the durable mark is due to be written.

    The FIRST flush of a session always goes through (`last_flush_at` None).
    That matters: a session that dies young would otherwise leave no mark at
    all, and no mark means the next startup skips the backfill entirely
    rather than replaying the gap.
    """
    interval = mark_flush_interval() if interval is None else interval
    if last_flush_at is None:
        return True
    try:
        return (float(now) - float(last_flush_at)) >= float(interval)
    except Exception:
        return True


def advance_mark(current_mark, ledger) -> int:
    """Monotonic advance, mirroring the SQL's GREATEST().

    A replay or a late message must never rewind the mark: rewinding would
    make the next startup replay a range it already replayed, which is the
    double-count this design exists to prevent.
    """
    try:
        ledger = int(ledger)
    except Exception:
        return current_mark
    if current_mark is None:
        return ledger
    return max(int(current_mark), ledger)
