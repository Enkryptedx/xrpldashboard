-- 2026-12-03  walker_health.last_progress_at
--
-- Liveness heartbeat written DURING a long run, at each checkpoint.
--
-- Why: rank_amms' daily full re-rank is a DESIGNED ~157-minute pass (the
-- wrapper run_rank_amms.sh auto-resets when amm_ranked.json is older than
-- 20h: AGE_S > 72000 -> --reset). Between write_walker_health_start and
-- write_walker_health_end that row shows no liveness at all, so a correct
-- long pass is indistinguishable from a wedged one and reads as stale.
--
-- This column is NOT a freshness signal. It says the PROCESS is alive, not
-- that the DATASET is current. Readers must prefer it over last_success_at
-- ONLY while the run is in progress. Writers must never touch
-- last_success_at or last_run_ok when stamping it -- advancing freshness
-- mid-pass would claim a half-rebuilt dataset is current, the same defect
-- already on record against dockvault_mirror_freshness_canary advancing
-- last_success_at on a failed run.
--
-- Additive and non-breaking: nullable, no default, no backfill, no index.
-- Every existing reader selects named columns. NULL means "this walker has
-- never reported progress", which is the correct reading for all existing
-- rows.
--
-- Charlie ruling 2026-12-03: this column comes ONLY from this deliberate
-- migration. It must NOT be created by a runtime
-- `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` inside the writer, because
-- that statement still takes a brief ACCESS EXCLUSIVE lock on
-- walker_health -- the table every walker in the fleet writes on every
-- tick -- even when the column already exists. db.write_walker_health_progress
-- therefore tolerates the column being absent (logs once, then no-ops)
-- instead of creating it, which also keeps rollback order-independent.

ALTER TABLE walker_health
    ADD COLUMN IF NOT EXISTS last_progress_at TIMESTAMPTZ;

COMMENT ON COLUMN walker_health.last_progress_at IS
  'Liveness heartbeat written DURING a long run, at each checkpoint. '
  'Deliberately NOT a freshness signal: it says the process is alive, not '
  'that the dataset is current. Readers must prefer it over last_success_at '
  'ONLY while the run is in progress. Writers must never touch '
  'last_success_at or last_run_ok when stamping it.';

-- ROLLBACK (order-independent; the writer tolerates the column being gone):
--   ALTER TABLE walker_health DROP COLUMN IF EXISTS last_progress_at;
--   DROP TABLE IF EXISTS walker_health_bak_2026_12_03;
