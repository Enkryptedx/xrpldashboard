"""The stream's startup backfill: gap from the durable mark only, and no
double-counting.

Charlie's ruling 2026-12-09: the Lenovo keeps patching itself and keeps
restarting services automatically, so restarts must become HARMLESS rather
than rarer. The stream therefore replays missed ledgers from our own node
before subscribing.

Two properties carry the whole design, and each has a measured failure behind
it:

1. THE GAP COMES FROM THE MARK, NEVER FROM `events`. Measured over 22,189
   healthy ledgers (108843000-108865189): only 1,933 appear in `events` --
   8.7% coverage, max healthy index gap **139**, against a real Dec 9 outage
   of **80**. So healthy sparsity looks worse than a genuine outage, and a
   gap detector built on `events` would replay thousands of phantom ledgers.

2. NO DOUBLE-COUNTING. Only `events` is replay-safe
   (`ON CONFLICT (tx_hash) DO NOTHING`). `token_volume` is additive,
   `amm_pool_events` has no conflict clause at all, `tx_type_counts` applies
   deltas, `tx_pulse` is an unkeyed SQLite ring buffer. Replaying through any
   of those corrupts a published figure.

Fixture of record: the Dec 9 window. Last deliverable ledger 108865189
(closed 06:43:31), first delivered after recovery 108865270 (closed
06:48:41), so the missed range is 108865190-108865269 = 80 ledgers.

Pure: imports the helper directly. No DB, no network, no `import app`.
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from stream_backfill import (  # noqa: E402
    DEFAULT_REPLAY_CAP,
    MISSING_RANGE,
    NO_GAP,
    NO_MARK,
    NOT_SYNCED,
    OK,
    OVER_CAP,
    REPLAY_EXCLUDED,
    REPLAY_SAFE,
    advance_mark,
    missed_range,
    node_holds,
    parse_complete_ledgers,
    replay_cap,
)

# The real node's advertised history during the Dec 9 event.
COMPLETE = "108820006-108877023"
LAST_DELIVERABLE = 108865189
FIRST_AFTER = 108865270


# ---------------------------------------------- the Dec 9 case, exactly

def test_the_dec_9_outage_resolves_to_exactly_80_ledgers():
    """The discriminating case. Pre-change there is no mark and no replay at
    all, so the stream loses these 80 ledgers silently; after the change this
    is an exact, bounded range."""
    plan = missed_range(LAST_DELIVERABLE, FIRST_AFTER, COMPLETE)
    assert plan.reason == OK
    assert (plan.start, plan.end) == (108865190, 108865269)
    assert plan.count == 80


def test_the_live_feed_boundary_is_not_replayed_twice():
    """`current_validated` arrives on the live subscription, so replaying it
    would hand the same ledger to the handlers twice -- once from replay and
    once from the feed."""
    plan = missed_range(LAST_DELIVERABLE, FIRST_AFTER, COMPLETE)
    assert plan.end < FIRST_AFTER


# ---------------------------------------------- property 1: never infer from events

def test_the_gap_is_never_inferred_from_events():
    """A 113-ledger hole in `events` during HEALTHY operation (the measured
    108864995 -> 108865108 case at 06:31-06:38, stream fully up) must produce
    NO replay, because the mark says nothing was missed.

    This is the test that would have caught the naive design: an
    events-driven detector sees a 113-gap here and replays it.
    """
    mark = 108865108          # the mark advanced through the quiet stretch
    plan = missed_range(mark, mark + 1, COMPLETE)
    assert plan.reason == NO_GAP
    assert plan.start is None and plan.count == 0


def test_no_mark_means_skip_rather_than_guess():
    """Pre-migration, or a fresh database. Guessing a lower bound is the
    events trap wearing a different hat, so we refuse to replay at all."""
    plan = missed_range(None, FIRST_AFTER, COMPLETE)
    assert plan.reason == NO_MARK
    assert plan.start is None


def test_a_mark_ahead_of_the_node_is_not_a_negative_range():
    plan = missed_range(FIRST_AFTER + 50, FIRST_AFTER, COMPLETE)
    assert plan.reason == NO_GAP


# ---------------------------------------------- node readiness

def test_a_syncing_node_is_not_trusted_for_history():
    """Dec 9: rippled reached STATE->full only at 06:48:49 while the stream
    had already connected at 06:44:24. Process uptime != data flow."""
    plan = missed_range(LAST_DELIVERABLE, FIRST_AFTER, COMPLETE,
                        node_synced=False)
    assert plan.reason == NOT_SYNCED
    assert plan.start is None
    assert plan.count == 80, "the gap size is still reported, for the log line"


def test_a_node_that_lacks_the_range_refuses():
    plan = missed_range(LAST_DELIVERABLE, FIRST_AFTER, "108870000-108877023")
    assert plan.reason == MISSING_RANGE


def test_unreadable_complete_ledgers_fails_closed():
    for bad in ("", "empty", None, "garbage"):
        plan = missed_range(LAST_DELIVERABLE, FIRST_AFTER, bad)
        assert plan.reason == MISSING_RANGE, f"{bad!r} should fail closed"


def test_a_hole_between_two_advertised_ranges_is_not_covered():
    """Union-style coverage would call this holdable and then fail mid-replay."""
    ranges = parse_complete_ledgers("108865190-108865200,108865250-108865269")
    assert node_holds(ranges, 108865190, 108865200) is True
    assert node_holds(ranges, 108865190, 108865269) is False


def test_parse_complete_ledgers_shapes():
    assert parse_complete_ledgers(COMPLETE) == [(108820006, 108877023)]
    assert parse_complete_ledgers("5") == [(5, 5)]
    assert parse_complete_ledgers("3-4,9-11") == [(3, 4), (9, 11)]
    assert parse_complete_ledgers("empty") == []


# ---------------------------------------------- the cap

def test_a_long_outage_is_refused_not_replayed_at_boot():
    plan = missed_range(1000, 1000 + DEFAULT_REPLAY_CAP + 2, "1-99999999")
    assert plan.reason == OVER_CAP
    assert plan.start is None
    assert plan.count == DEFAULT_REPLAY_CAP + 1


def test_the_cap_boundary_still_replays():
    plan = missed_range(1000, 1000 + DEFAULT_REPLAY_CAP + 1, "1-99999999")
    assert plan.reason == OK
    assert plan.count == DEFAULT_REPLAY_CAP


def test_cap_env_override_and_junk_fallback():
    assert replay_cap({"STREAM_BACKFILL_MAX_LEDGERS": "50"}) == 50
    assert replay_cap({"STREAM_BACKFILL_MAX_LEDGERS": "not-a-number"}) == \
        DEFAULT_REPLAY_CAP
    assert replay_cap({}) == DEFAULT_REPLAY_CAP
    assert replay_cap({"STREAM_BACKFILL_MAX_LEDGERS": "999999999"}) <= 50000


# ---------------------------------------------- property 2: monotonic mark

def test_the_mark_never_rewinds():
    """Load-bearing: a rewound mark makes the NEXT startup replay a range it
    already replayed, which is the double-count this design prevents."""
    assert advance_mark(108865269, 108865100) == 108865269
    assert advance_mark(108865269, 108865300) == 108865300
    assert advance_mark(None, 500) == 500
    assert advance_mark(500, "junk") == 500


# ---------------------------------------------- property 2: replay scope

def test_only_idempotent_handlers_are_replayed():
    assert REPLAY_SAFE == ("whale_handler",)


def test_every_additive_sink_is_explicitly_excluded_with_a_reason():
    """An unlisted handler is the dangerous case: it would silently be
    neither replayed nor documented."""
    for name in (
        "token_event_handler",
        "pulse_handler",
        "amm_pool_event_handler",
        "tx_type_bucket_handler",
    ):
        assert name in REPLAY_EXCLUDED, f"{name} must be explicitly excluded"
        assert len(REPLAY_EXCLUDED[name]) > 40, (
            f"{name}'s exclusion needs a real stated reason"
        )


def test_safe_and_excluded_sets_do_not_overlap():
    assert not (set(REPLAY_SAFE) & set(REPLAY_EXCLUDED))


def test_the_stream_replays_exactly_the_declared_safe_set():
    """Locks the REAL call site: xrpl_stream._replay_handlers() resolves from
    REPLAY_SAFE by name, so the declared list and the executed list cannot
    drift apart. Text-level assertion to avoid importing the stream module
    (which opens sqlite and reads a large state file at import time).
    """
    with open(os.path.join(REPO, "xrpl_stream.py"), encoding="utf-8") as fh:
        src = fh.read()
    assert "stream_backfill.REPLAY_SAFE" in src, (
        "the replay handler set must be resolved from REPLAY_SAFE, not "
        "hardcoded in the stream"
    )
    # The backfill must run before the subscription, or the gap is lost.
    assert src.index("run_startup_backfill(client, state)") < \
        src.index("Subscribe(streams=[StreamParameter.TRANSACTIONS])"), (
        "the backfill must be invoked BEFORE Subscribe"
    )


def test_every_declared_handler_name_exists_in_the_stream():
    """Guards against a typo'd name silently resolving to no handler."""
    with open(os.path.join(REPO, "xrpl_stream.py"), encoding="utf-8") as fh:
        src = fh.read()
    for name in tuple(REPLAY_SAFE) + tuple(REPLAY_EXCLUDED):
        assert f"def {name}(" in src, f"{name} is declared but not defined"
