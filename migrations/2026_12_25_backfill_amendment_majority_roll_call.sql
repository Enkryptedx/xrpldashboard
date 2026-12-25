-- One-off backfill: pin every majority-history row to its OWN roll call.
--
-- Owner ruling 2026-12-25: every number in a majority-history line must come
-- from the same roll call -- the one at the majority window, not the newest.
--
-- WHY A ONE-OFF IS NEEDED
-- -----------------------
-- amendment_majority_walker only upserts amendments that CURRENTLY hold a
-- majority, so its ON CONFLICT backfill can only ever reach rows whose window
-- is still open. Of the 11 rows in production on 2026-12-25, exactly ONE is in
-- that state (fixCleanup3_5_0); the other 10 are closed (4 enabled, 6 lost)
-- and are never re-upserted. Without this script those 10 render an em dash
-- for the bar forever.
--
-- WHAT IT SETS
-- ------------
-- For each row, the most recent tally reconstruction AT OR BEFORE that row's
-- majority window close -- the roll call that was standing when the majority
-- formed -- and then, from that single row:
--
--   vote_count_at_first  <- its unl_votes_count
--   unl_validations      <- its unl_validations
--   unl_threshold        <- max(1, (unl_validations * 80) / 100)
--
-- The line is RECOMPUTED by flooring rather than copied from the tally's
-- stored unl_threshold, because rows written before the 2026-12-25 root-cause
-- fix carry our upstream's rounded-UP value (ceil, e.g. 28 for 34 validations
-- where rippled's integer division gives 27). Copying it would re-import the
-- exact defect this change removes. `(x * 80) / 100` is integer division in
-- Postgres, i.e. floor, matching rippled's AmendmentSet::threshold_.
--
-- All three columns are written together, so a row can never mix a vote count
-- from one day with validations from another.
--
-- SAFETY
-- ------
-- * Requires 2026_12_25_amendment_majority_history_validations.sql first.
-- * Rows with no usable tally row at or before their window are left ALONE
--   (NULL), so they render an em dash rather than a guessed bar.
-- * Idempotent: re-running selects the same window-bounded row and writes the
--   same values. It is not time-dependent.
-- * Owner-run once under neondb_owner. Not run by any walker.

BEGIN;

-- NB: a LATERAL cannot reference the UPDATE target in Postgres
-- ("invalid reference to FROM-clause entry"), so the per-row pick is made in
-- a derived table with DISTINCT ON and joined back on the primary key.
UPDATE amendment_majority_history h
   SET vote_count_at_first = p.unl_votes_count,
       unl_validations     = p.unl_validations,
       unl_threshold       = GREATEST(1, (p.unl_validations * 80) / 100)
  FROM (
         SELECT DISTINCT ON (m.amendment_hash, m.majority_close_time)
                m.amendment_hash,
                m.majority_close_time,
                r.unl_votes_count,
                r.unl_validations
           FROM amendment_majority_history m
           JOIN amendment_tally_reconstructions r
             ON r.amendment_hash = m.amendment_hash
            AND r.unl_validations IS NOT NULL
            AND r.as_of_date <= (
                  to_timestamp(m.majority_close_time + 946684800)
                  AT TIME ZONE 'UTC')::date
          ORDER BY m.amendment_hash,
                   m.majority_close_time,
                   r.as_of_date DESC
       ) p
 WHERE h.amendment_hash       = p.amendment_hash
   AND h.majority_close_time  = p.majority_close_time;

COMMIT;
