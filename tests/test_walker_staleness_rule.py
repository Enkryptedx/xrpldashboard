"""A job that stops succeeding must be noticed within two of its own cycles.

The meta-watch JOBS list is hand-written, so it cannot see the problem it
has: a walker absent from the list is unwatched forever and nothing notices
the absence. The 2026-11-28 silence audit measured it -- seven walkers in
walker_health declare NO cadence, and six had not succeeded in 43-65 days,
none of them in JOBS. Because they declared no cadence, no staleness rule
could fire on them however long they stayed quiet. Same shape as the MPT
holders walk sitting dead for 88 days while the trusted signal measured
something else.

So the rule under test reads walker_health directly and judges each row by
its OWN declaration. Two findings: UNDECLARED-CADENCE (the omission is the
defect, because it makes the job permanently unwatchable) and STALE beyond
STALENESS_MULTIPLE x cadence.

Charlie's rulings of 2026-11-28, both pinned here:
  * demand-driven counters are exempt from staleness but MUST still declare
    themselves as demand-driven -- membership of DEMAND_DRIVEN is that
    declaration.
  * the five silent jobs must NOT be pre-exempted; they show as findings
    until each one is decided. test_the_five_silent_jobs_are_not_exempt
    is the guard on that instruction.

Pure: evaluate_walker_declarations() takes rows as an argument, so none of
this needs a database.
"""

import pytest

import dockvault_mirror_freshness_canary as c


HOUR = 3600


def row(name, cadence=HOUR, age=0.0, **kw):
    d = {"walker_name": name, "cadence_seconds": cadence,
         "last_success_age_seconds": age}
    d.update(kw)
    return d


def base():
    """One row for every exempt walker, derived from EXEMPTION_TABLES.

    Guard-the-guard 2 reports an exemption naming a walker absent from
    walker_health, which is right in production but means any test passing
    a small subset of rows would otherwise trip it. Deriving this from the
    tables rather than hardcoding names means adding a sixth category does
    not silently break every test in this file -- which is exactly what
    happened when RETIRED, RESEARCH_ONLY and ON_DEMAND were populated.
    """
    return [row(name, cadence=None, age=100.0)
            for _kind, table in c.EXEMPTION_TABLES for name in table]


def evaluate(rows):
    """Evaluate `rows` on top of base(), overriding by walker_name.

    A test that supplies its own mcp_connect_redirect row must REPLACE the
    base one, not sit alongside it -- two rows for one name would produce
    two results and make assertions ambiguous. Malformed entries pass
    through untouched so the skip-don't-crash case stays testable.
    """
    merged = {r["walker_name"]: r for r in base()}
    passthrough = []
    for r in rows:
        if isinstance(r, dict) and r.get("walker_name"):
            merged[r["walker_name"]] = r
        else:
            passthrough.append(r)
    return c.evaluate_walker_declarations(list(merged.values()) + passthrough)


def findings(rows):
    return [r for r in evaluate(rows) if not r["ok"]]


def reasons_for(rows, label):
    return [r["reason"] for r in evaluate(rows)
            if r["label"] == f"declare:{label}"]


# ── the two findings ─────────────────────────────────────────────────

def test_a_fresh_job_is_not_a_finding():
    assert findings([row("w", cadence=HOUR, age=1800)]) == []


def test_undeclared_cadence_is_itself_a_finding():
    """Not merely a missing input -- a job that declares no cadence can
    never be judged stale, so the omission IS the defect."""
    assert reasons_for([row("w", cadence=None, age=10)], "w") == \
        ["UNDECLARED-CADENCE"]


@pytest.mark.parametrize("cadence", [0, None, ""])
def test_falsy_cadences_all_count_as_undeclared(cadence):
    assert reasons_for([row("w", cadence=cadence)], "w") == \
        ["UNDECLARED-CADENCE"]


def test_undeclared_is_a_finding_even_when_the_job_is_healthy():
    """nft_activity_backfill's real shape: succeeded minutes ago, but
    declares nothing, so it is still unwatchable."""
    assert reasons_for([row("w", cadence=None, age=60)], "w") == \
        ["UNDECLARED-CADENCE"]


def test_stale_beyond_two_cycles_is_a_finding():
    r = reasons_for([row("w", cadence=HOUR, age=2.5 * HOUR)], "w")
    assert r and r[0].startswith("STALE ")
    assert "2.0h" in r[0]  # the limit is shown, not just the age


def test_exactly_two_cycles_is_not_yet_stale():
    """Boundary: the rule fires BEYOND two cycles, so a job landing exactly
    on 2x has not missed a second cycle yet."""
    assert findings([row("w", cadence=HOUR, age=2 * HOUR)]) == []


def test_a_hair_over_two_cycles_is_stale():
    assert len(findings([row("w", cadence=HOUR, age=2 * HOUR + 1)])) == 1


def test_never_succeeded_is_the_loudest_case():
    """A declared job with no success ever must not read as fresh."""
    assert reasons_for([row("w", cadence=HOUR, age=None)], "w") == \
        ["STALE never_succeeded"]


# ── in-flight vs never-succeeded (2026-11-28) ────────────────────────
#
# token_facts_writer's first production run took 16m07s (22:44:18 start,
# 23:00:25 commit). The canary sampled INSIDE that window: start had written
# its row, end had not, so last_success_at was NULL and this rule reported
# "STALE never_succeeded" for a job working correctly at that moment.
#
# The row already distinguished them -- last_run_started set with
# last_run_completed NULL -- and the rule was not reading it.

def _started(minutes_ago, completed=None):
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)


def test_a_first_run_in_flight_is_not_a_finding():
    """The exact false page: started 16 minutes ago, not yet completed, on a
    6-hour cadence."""
    r = row("token_facts_writer", cadence=21600, age=None,
            last_run_started=_started(16), last_run_completed=None)
    assert findings([r]) == []
    assert reasons_for([r], "token_facts_writer")[0].startswith(
        "first_run_in_flight")


def test_the_in_flight_reason_reports_how_long():
    r = row("w", cadence=21600, age=None,
            last_run_started=_started(45), last_run_completed=None)
    assert "45m" in reasons_for([r], "w")[0]


def test_a_run_unfinished_beyond_one_cadence_is_wedged_not_in_flight():
    """Preserves the 17.5h supply_escrow_walker catch: in-flight is only
    credible inside one cadence. Past that it is genuinely stuck."""
    r = row("w", cadence=HOUR, age=None,
            last_run_started=_started(17.5 * 60), last_run_completed=None)
    reason = reasons_for([r], "w")[0]
    assert reason.startswith("STALE run_wedged")
    assert "17.5h" in reason
    assert len(findings([r])) == 1


def test_a_completed_run_with_no_success_is_still_never_succeeded():
    """Started AND completed but never succeeded means it ran and failed --
    not in flight, and the loudest case stays loud."""
    r = row("w", cadence=HOUR, age=None,
            last_run_started=_started(10), last_run_completed=_started(5))
    assert reasons_for([r], "w") == ["STALE never_succeeded"]


def test_a_job_that_never_started_is_never_succeeded():
    r = row("w", cadence=HOUR, age=None,
            last_run_started=None, last_run_completed=None)
    assert reasons_for([r], "w") == ["STALE never_succeeded"]


def test_a_naive_started_timestamp_does_not_crash_the_canary():
    """psycopg can return naive datetimes; a tz-compare crash here would
    take out every other check in the run."""
    import datetime as dt
    r = row("w", cadence=21600, age=None,
            last_run_started=dt.datetime.utcnow() - dt.timedelta(minutes=5),
            last_run_completed=None)
    assert findings([r]) == []


def test_an_unparseable_started_timestamp_falls_back_to_never_succeeded():
    r = row("w", cadence=HOUR, age=None,
            last_run_started="not-a-timestamp", last_run_completed=None)
    assert reasons_for([r], "w") == ["STALE never_succeeded"]


def test_two_cycles_is_derived_from_each_jobs_own_cadence():
    """A daily job and a 5-min job get different limits from one rule."""
    daily, fast = row("d", cadence=86400, age=90000), row("f", cadence=300, age=900)
    got = {r["label"]: r["ok"] for r in c.evaluate_walker_declarations([daily, fast])}
    assert got["declare:d"] is True    # 25h < 48h limit
    assert got["declare:f"] is False   # 15min > 10min limit


def test_the_multiple_is_two():
    assert c.STALENESS_MULTIPLE == 2


# ── Charlie ruling: demand-driven ────────────────────────────────────

def test_demand_driven_counters_are_exempt_from_staleness():
    """mcp_connect_redirect really sits at ~2.05x its 30-day cadence; it is
    a request-time stamp, not a schedule, so 2x-cadence asks the wrong
    question and would be a standing false finding."""
    rows = [row("mcp_connect_redirect", cadence=2592000, age=5317000)]
    assert findings(rows) == []
    assert reasons_for(rows, "mcp_connect_redirect") == ["exempt:demand-driven"]


def test_both_mcp_counters_declare_themselves_demand_driven():
    """Membership IS the declaration -- the other half of the ruling."""
    assert set(c.DEMAND_DRIVEN) == {"mcp_connect_redirect", "mcp_session_start"}


def test_a_demand_driven_counter_is_still_exempt_with_no_cadence():
    """Being demand-driven answers the cadence question outright."""
    rows = [row("mcp_session_start", cadence=None, age=None)]
    assert findings(rows) == []


# ── Charlie ruling: do NOT pre-exempt the five silent jobs ───────────

# Charlie's 2026-11-28 resolution of the seven findings, after the
# read-only investigation established that NONE of them had ever failed --
# every one had last_run_ok=true and last_failure_at=NULL. They stopped
# RUNNING because they were switched off on purpose.
RESOLVED = {
    "escrow_supply_walker": "retired",
    "supply_block_walker": "retired",
    "escrow_seed_walk": "retired",
    "openclaw_cli_backend_drift": "retired",
    "rwa_nav_transparency_walker": "research-only",
    "nft_activity_reconcile-type-rollup": "on-demand",
}


@pytest.mark.parametrize("name,kind", sorted(RESOLVED.items()))
def test_each_resolved_job_is_exempt_in_its_decided_category(name, kind):
    """The categories are not interchangeable: 'retired' asserts the job is
    gone for good, 'research-only' that a human runs it when there is
    something to run it for, 'on-demand' that it is not a job at all but an
    audit mode of another walker. Filing one under the wrong heading would
    make a future reader draw the wrong conclusion about whether to revive
    it.
    """
    assert reasons_for([row(name, cadence=None, age=1_500_000)], name) == \
        [f"exempt:{kind}"]


def test_retired_holds_exactly_the_four_decided_jobs():
    assert set(c.RETIRED) == {
        "escrow_supply_walker", "supply_block_walker",
        "escrow_seed_walk", "openclaw_cli_backend_drift",
    }


def test_each_retired_reason_quotes_the_jobs_own_record():
    """The reasons are the jobs' OWN recorded words, not my summary of
    them, so a future reader can audit the decision against the source."""
    assert "RETIRED 2026-09-25" in c.RETIRED["escrow_supply_walker"]
    assert "private_infra 5101578" in c.RETIRED["escrow_supply_walker"]
    assert "superseded 2026-09-24" in c.RETIRED["supply_block_walker"]
    assert "paused_walkers.py" in c.RETIRED["escrow_seed_walk"]
    assert ".retired-2026-09-25" in c.RETIRED["openclaw_cli_backend_drift"]


def test_the_retired_escrow_reason_disambiguates_the_three_similar_names():
    """escrow_supply_walker / supply_escrow_walker / supply_block_walker are
    three DIFFERENT jobs. The retirement note has to say so, or someone
    reviving one will revive the wrong one."""
    r = c.RETIRED["escrow_supply_walker"]
    assert "supply_escrow_walker" in r and "supply_block_walker" in r


def test_research_only_records_that_it_is_blocked_on_curator_input():
    r = c.RESEARCH_ONLY["rwa_nav_transparency_walker"]
    assert "curator" in r
    assert "no auto-updating live field" in r or "auto-updating" in r


def test_on_demand_records_that_its_last_audit_passed():
    r = c.ON_DEMAND["nft_activity_reconcile-type-rollup"]
    assert "MATCH" in r


def test_paused_is_empty_now_that_nothing_is_paused():
    """supply_escrow_walker resumed 2026-11-28 on a daily schedule, so it is
    no longer exempt -- it is judged by its declared cadence like anything
    else. The map stays in place: an empty register is a true statement,
    and no register would make the next pause undeclarable."""
    assert c.PAUSED == {}


def test_the_resumed_walker_is_not_exempt_anywhere():
    for _kind, table in c.EXEMPTION_TABLES:
        assert "supply_escrow_walker" not in table


def test_all_categories_are_guarded():
    """EXEMPTION_TABLES is what every guard iterates; a category missing
    from it would be exempt but unguarded.

    Was test_all_five_categories_are_guarded. "one-shot" was added
    2027-01-01 for amm_tvl_reprice_oneshot; the count is no longer in the
    name, because the name needing an edit every time a category is added
    is what makes people edit the assertion instead of thinking about it.
    """
    kinds = {k for k, _t in c.EXEMPTION_TABLES}
    assert kinds == {"demand-driven", "paused", "retired",
                     "research-only", "on-demand", "one-shot"}


# ── one-shot: ran once by design, row kept for provenance ───────────

def test_reprice_oneshot_is_exempt_as_one_shot():
    """A one-time remediation has no cadence because the work is finished.

    It is NOT retired (that map is for jobs that once had a schedule) and
    NOT on-demand/research-only (those can be invoked again).
    """
    assert reasons_for(
        [row("amm_tvl_reprice_oneshot", cadence=None, age=None)],
        "amm_tvl_reprice_oneshot",
    ) == ["exempt:one-shot"]


def test_reprice_oneshot_stays_exempt_however_old_it_gets():
    """The whole point: it will never run again, so age means nothing."""
    assert reasons_for(
        [row("amm_tvl_reprice_oneshot", cadence=None, age=99 * 86400)],
        "amm_tvl_reprice_oneshot",
    ) == ["exempt:one-shot"]


def test_one_shot_reason_records_the_price_it_applied():
    """The reason is the row's own message, so the provenance survives in
    source even if the walker_health row is ever lost."""
    reason = c.ONE_SHOT["amm_tvl_reprice_oneshot"]
    assert "0.737831" in reason
    assert "36835032.61" in reason and "18876567.77" in reason
    assert "no plist" in reason.lower()


def test_one_shot_row_is_declared_not_deleted():
    """Charlie offered declare-or-delete; declare was chosen because the
    RETIRED map's own reasoning applies -- deleting a walker_health row
    destroys the history proving when the job last worked, and for a
    remediation that rewrote public money figures that record IS the point.
    """
    assert "amm_tvl_reprice_oneshot" in c.ONE_SHOT
    other = [k for kind, t in c.EXEMPTION_TABLES if kind != "one-shot"
             for k in t]
    assert "amm_tvl_reprice_oneshot" not in other


# ── nft_activity_backfill: a declared cadence, not an exemption ──────

def test_backfill_is_not_exempted_it_is_given_a_cadence():
    """It is genuinely scheduled every 900s and loaded, so exempting it
    would be wrong -- it SHOULD be watched. The fix is a declaration."""
    for _kind, table in c.EXEMPTION_TABLES:
        assert "nft_activity_backfill" not in table
    assert c.CADENCE_FALLBACK["nft_activity_backfill"] == 900


def test_the_fallback_clears_the_undeclared_finding():
    """The row still says NULL until the job next stamps; the fallback is
    the bridge so a job that is already fixed does not report a finding."""
    assert reasons_for([row("nft_activity_backfill", cadence=None, age=60)],
                       "nft_activity_backfill") == ["fresh"]


def test_the_fallback_is_still_subject_to_staleness():
    """A bridge must not become a blanket exemption: a backfill that really
    stopped must still be caught, at 2 x 900s."""
    r = reasons_for([row("nft_activity_backfill", cadence=None, age=2000)],
                    "nft_activity_backfill")
    assert r and r[0].startswith("STALE ")


def test_a_row_that_declares_its_own_cadence_wins_over_the_fallback():
    """Once the job stamps the real value, the row is authoritative."""
    assert reasons_for([row("nft_activity_backfill", cadence=7200, age=3600)],
                       "nft_activity_backfill") == ["fresh"]


def test_the_fallback_matches_what_the_writer_now_declares():
    """The duplication is deliberate but must not drift: this is the whole
    reason the fallback is safe to have. Both numbers come from the mode's
    own plist StartInterval, read on 2026-11-28."""
    import nft_activity_walker as naw
    assert naw.MODE_CADENCE_SECONDS["backfill"] == \
        c.CADENCE_FALLBACK["nft_activity_backfill"]


def test_the_writer_declares_a_cadence_per_mode_from_its_own_plist():
    """summary declared 300 while its plist runs it every 600 -- an
    understated cadence halves every staleness window derived from it."""
    import nft_activity_walker as naw
    assert naw.MODE_CADENCE_SECONDS == {
        "activity": 300, "summary": 600, "backfill": 900}


def test_an_undeclared_mode_still_declares_nothing():
    """reconcile-type-rollup has no schedule, so None is correct there."""
    import nft_activity_walker as naw
    assert naw.MODE_CADENCE_SECONDS.get("reconcile-type-rollup") is None


def test_the_paused_mechanism_still_works_for_a_future_pause(monkeypatch):
    """The register is empty, but the EXEMPTION must still function -- or the
    next pause silently reports as a failure, which is the 15-night
    alert-fatigue incident this whole mechanism exists to prevent."""
    monkeypatch.setitem(c.PAUSED, "some_future_walker", "paused for a reason " * 3)
    rows = [row("some_future_walker", cadence=None, age=4_000_000)]
    assert findings(rows) == []
    assert reasons_for(rows, "some_future_walker") == ["exempt:paused"]


def test_the_cadence_override_is_gone():
    """The bridge is removed (2026-11-29). It existed for one night because
    supply_escrow_walker's row declared cadence_seconds=3600 from the
    2026-11-28 catch-up run while the code said 86400, and a walker_health
    row only gains a new cadence when the job next runs. The 06:30 ET run
    re-stamped 86400, so the canary must go back to trusting the walker's own
    declaration instead of its own opinion."""
    assert not hasattr(c, "CADENCE_OVERRIDE"), (
        "the override was a dated bridge, not a permanent tier; leaving it in "
        "would mean the canary permanently preferred its own cadence to the "
        "walker's"
    )


def test_the_walkers_own_declaration_is_what_is_judged():
    """86400 declared, 40,000s old -> fresh at 2 x 86400."""
    rows = [row("supply_escrow_walker", cadence=86400, age=40_000)]
    assert findings(rows) == []
    assert reasons_for(rows, "supply_escrow_walker") == ["fresh"]


def test_a_census_that_really_stops_is_still_caught():
    """Removing the bridge must not remove the staleness check itself:
    86400 declared, 200,000s old -> STALE at 2 x 86400."""
    rows = [row("supply_escrow_walker", cadence=86400, age=200_000)]
    r = reasons_for(rows, "supply_escrow_walker")
    assert r and r[0].startswith("STALE ")


def test_a_stale_declared_cadence_is_now_taken_at_face_value():
    """The behaviour CHANGE this removal ships, stated explicitly rather than
    left implicit: a row still declaring the old 3600 is now judged at
    2 x 3600, not silently corrected to 86400. That is correct going forward
    -- the walker re-stamps its real cadence on every run, so a 3600 here
    would mean the walker genuinely claims hourly -- but it is the reason the
    override could not be deleted before the re-stamp landed.
    """
    rows = [row("supply_escrow_walker", cadence=3600, age=40_000)]
    r = reasons_for(rows, "supply_escrow_walker")
    assert r and r[0].startswith("STALE "), (
        "with the bridge gone a declared 3600 must be honoured as declared: "
        f"{r}"
    )


# ── guard-the-guard: the exemption maps cannot rot ───────────────────

def test_every_exemption_states_a_reason():
    for table in (c.DEMAND_DRIVEN, c.PAUSED, c.RETIRED):
        for name, reason in table.items():
            assert reason and reason.strip(), f"{name} exempt with no reason"
            assert len(reason) > 30, f"{name} reason is too thin to review"


def test_a_name_in_two_maps_is_a_finding(monkeypatch):
    monkeypatch.setitem(c.PAUSED, "mcp_session_start", "contradictory")
    f = findings([row("mcp_session_start")])
    assert any("exempt_in_multiple_maps" in r["reason"] for r in f)


def test_an_exemption_for_an_unknown_walker_is_a_finding(monkeypatch):
    """A RENAMED job would otherwise keep its old name exempt forever while
    the new name went unnoticed -- the escrow_supply/supply_escrow hazard."""
    ghost = "ghost_walker_that_does_not_exist"
    monkeypatch.setitem(c.PAUSED, ghost, "x" * 40)
    # Rows must contain every exempt name EXCEPT the ghost -- base() is
    # derived from EXEMPTION_TABLES, so calling it after the monkeypatch
    # would hand the ghost a row and make it known by construction.
    rows = [r for r in base() if r["walker_name"] != ghost] + [row("w")]
    f = [r for r in c.evaluate_walker_declarations(rows) if not r["ok"]]
    assert any(r["label"] == f"declare:{ghost}"
               and r["reason"] == "exemption_for_unknown_walker" for r in f)


def test_a_blank_reason_is_a_finding(monkeypatch):
    """An exemption with no stated reason is a silence with extra steps."""
    monkeypatch.setitem(c.RETIRED, "some_walker", "   ")
    f = findings([row("some_walker")])
    assert any("exemption_without_reason" in r["reason"] for r in f)


# ── a check that cannot see must not report health ──────────────────

def test_pg_unavailable_is_a_finding_not_silence(monkeypatch):
    import db
    monkeypatch.setattr(db, "pg_available", lambda: False, raising=False)
    res = c.check_walker_declarations()
    assert len(res) == 1 and res[0]["ok"] is False
    assert res[0]["reason"] == "pg_unavailable"


def test_a_read_failure_is_a_finding_not_silence(monkeypatch):
    import db
    monkeypatch.setattr(db, "pg_available", lambda: True, raising=False)

    def boom():
        raise RuntimeError("neon gone")
    monkeypatch.setattr(db, "read_walker_health_all", boom, raising=False)
    res = c.check_walker_declarations()
    assert len(res) == 1 and res[0]["ok"] is False
    assert res[0]["reason"].startswith("read_failed:")


def test_an_empty_walker_health_yields_no_false_health():
    """No rows means nothing was verified; it must not add ok_count.

    It must ALSO not emit bogus exemption_for_unknown_walker findings: an
    empty or unavailable walker_health is a single different fault, already
    reported as pg_unavailable / read_failed, and dressing it up as one
    finding per exemption would bury the real cause.
    """
    assert c.evaluate_walker_declarations([]) == []


# ── result shape must match check_one so main() needs no special case ──

def test_results_carry_the_same_keys_as_check_one():
    res = c.evaluate_walker_declarations([row("w"), row("x", cadence=None)])
    for r in res:
        for key in ("label", "ok", "reason", "path", "age_seconds",
                    "ceiling_seconds"):
            assert key in r, f"missing {key}; main() would KeyError"
        assert isinstance(r["ceiling_seconds"], int)


def test_labels_are_namespaced_so_they_cannot_collide_with_jobs():
    """JOBS labels and walker names share one results list, and several
    names appear in both -- an un-namespaced label would make the printed
    output ambiguous about which check failed."""
    res = evaluate([row("dockvault_mirror")])
    labels = {r["label"] for r in res}
    assert "declare:dockvault_mirror" in labels
    assert not (labels & {j[0] for j in c.JOBS})


def test_malformed_rows_are_skipped_not_crashed():
    res = evaluate([None, "junk", {}, {"walker_name": ""}, row("good")])
    assert "declare:good" in {r["label"] for r in res}
    assert all(r["label"].startswith("declare:") for r in res)
    # Nothing was invented for the four malformed entries.
    assert len(res) == len(base()) + 1
