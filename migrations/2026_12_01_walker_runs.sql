-- walker_runs: append-only run history behind walker_health.
--
-- WHY. walker_health holds CURRENT STATE only (last_success_at,
-- consecutive_failures, ...). Asked on 2026-12-01 how many times in 7 days
-- each sub-hourly walker exceeded a proposed staleness threshold, the answer
-- had to be assembled from three hosts and two log formats -- and was
-- unanswerable for 15 of 33 walkers, because Mac .out.log files carry no
-- timestamps, several .err.log files carry none either, and newsyslog
-- rotates at 51200K. Three walkers had timestamped logs with ZERO lines in
-- the window while walker_health showed success minutes earlier, so their
-- "0 gaps" was absence of data, not health.
--
-- With this table that question is one query with lag(), and the 15 walkers
-- in l1_pager.SUBHOURLY_SHADOW can be promoted on evidence instead of
-- judgement.
--
-- Written by db.write_walker_health_start / _end, the same two functions
-- that own walker_health, so a walker cannot report health without also
-- leaving history.

CREATE TABLE IF NOT EXISTS walker_runs (
    id          bigserial   PRIMARY KEY,
    walker      text        NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,            -- NULL while the run is in flight
    ok          boolean,                -- NULL while the run is in flight
    note        text,
    CONSTRAINT walker_runs_finished_after_started
        CHECK (finished_at IS NULL OR finished_at >= started_at)
);

-- The gap query: per walker, ordered by time.
CREATE INDEX IF NOT EXISTS walker_runs_walker_started_idx
    ON walker_runs (walker, started_at DESC);

-- The retention sweep, and "what ran across the fleet at 04:00".
CREATE INDEX IF NOT EXISTS walker_runs_started_idx
    ON walker_runs (started_at);

-- Closing a run: find this walker's open row without the caller holding an
-- id. The shell wrappers call _start and _end in SEPARATE python processes
-- (python -c "import db; db.write_walker_health_end(...)"), so an in-process
-- handle would be lost for six of them -- run_auto_pull_mac.sh,
-- run_is_bot_writer.sh, run_lending_snapshot.sh, run_pg_backup_canary.sh,
-- run_refresh_ofac_sdn.sh, run_route_5xx_rate_walker.sh.
CREATE INDEX IF NOT EXISTS walker_runs_open_idx
    ON walker_runs (walker, started_at DESC)
    WHERE finished_at IS NULL;

-- ── retention bookkeeping ────────────────────────────────────────────
-- One row, ever. The 30-day DELETE must run ONCE A DAY, not on every
-- walker run (Charlie, 2026-12-01) -- the fleet does ~20k runs/day and a
-- scan-and-delete on each would be absurd.
--
-- Claiming the sweep is a single atomic UPDATE ... RETURNING, so whichever
-- process wins the race does the delete and every other process that day
-- gets zero rows back and skips it. No cron entry, no extra unit, and no
-- two hosts sweeping at once.
CREATE TABLE IF NOT EXISTS walker_runs_retention (
    id            boolean     PRIMARY KEY DEFAULT true
        CONSTRAINT walker_runs_retention_single_row CHECK (id),
    last_swept_at timestamptz NOT NULL DEFAULT '-infinity'
);

INSERT INTO walker_runs_retention (id) VALUES (true)
    ON CONFLICT (id) DO NOTHING;
