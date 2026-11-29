-- first_seen_at on issuer_facts + token_facts. INSERT-ONLY by contract.
--
-- WHY: observed_at is LAST-seen and every writer overwrites it, so "when did
-- this row first appear" was unanswerable for 28,036 token_facts rows and
-- 10,663 issuer_facts rows. On 2026-11-28 the only way to decide whether 7
-- Ceres CRA issuers were newly ISSUED or merely newly OBSERVED was to diff
-- the hand-taken token_facts_backup_20261128 snapshot. That snapshot exists
-- by luck, is NOT reproduced by the rolling backup, and could be dropped at
-- any time -- so the floor it encodes is captured here while it still exists.
--
-- RUN THIS BEFORE deploying issuer_facts_writer. Its upsert names
-- first_seen_at, so the column must exist first. Deliberately isolated
-- statements rather than relying on init_schema(), which is not trustworthy
-- against prod (see xrpl-dashboard-walker).
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, and each backfill is guarded by
-- `WHERE first_seen_at IS NULL` so re-running cannot move an existing value.

BEGIN;

ALTER TABLE issuer_facts ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ;
ALTER TABLE token_facts  ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ;

-- ── issuer_kind + nullable blackholed ───────────────────────────────
--
-- AMM pools are protocol-created pseudo-accounts: master key disabled, no
-- RegularKey, no SignerList, BY DESIGN. That is indistinguishable from a
-- maximally blackholed account unless you read AMMID -- which is how all 255
-- rows the 2026-09-06 load marked blackholed=TRUE turned out to be AMM pools,
-- every one of them, with nothing else in the table marked at all.
--
-- `blackholed` means "supply cannot change". An LP token's supply changes on
-- every deposit and withdrawal, so for a pool neither TRUE nor FALSE is
-- honest and NULL is the only correct value. The column was
-- NOT NULL DEFAULT FALSE, so the writer's first pool row would have failed
-- outright -- this DROP NOT NULL must land BEFORE any apply.
ALTER TABLE issuer_facts ALTER COLUMN blackholed DROP NOT NULL;
ALTER TABLE issuer_facts ADD COLUMN IF NOT EXISTS issuer_kind TEXT;
UPDATE issuer_facts SET issuer_kind = 'account' WHERE issuer_kind IS NULL;
ALTER TABLE issuer_facts ALTER COLUMN issuer_kind SET DEFAULT 'account';
ALTER TABLE issuer_facts ALTER COLUMN issuer_kind SET NOT NULL;
CREATE INDEX IF NOT EXISTS issuer_facts_kind_idx ON issuer_facts (issuer_kind);

-- ── issuer_facts: exact, not a floor ────────────────────────────────
-- Every row was written by one out-of-band load and min(observed_at) ==
-- max(observed_at) == 2026-09-06 23:42:53 UTC, so observed_at IS the
-- first-seen time for all 10,663 rows. No guesswork.
UPDATE issuer_facts
   SET first_seen_at = observed_at
 WHERE first_seen_at IS NULL;

-- ── token_facts: a FLOOR, and labelled as one ───────────────────────
-- Rows present in the 2026-11-28 dated snapshot were already there before
-- the first writer run, so that snapshot's observed_at is the latest
-- possible first-seen -- i.e. a floor, not an exact date. Those rows all
-- carry the Sep-7 bulk-load timestamp.
--
-- Rows ABSENT from the snapshot first appeared in a writer run after it, so
-- their current observed_at is a much tighter bound and is used directly.
UPDATE token_facts tf
   SET first_seen_at = b.observed_at
  FROM token_facts_backup_20261128 b
 WHERE tf.currency_hex = b.currency_hex
   AND tf.issuer       = b.issuer
   AND tf.first_seen_at IS NULL;

UPDATE token_facts
   SET first_seen_at = observed_at
 WHERE first_seen_at IS NULL;

-- ── refresh curator_review_queue so it exposes issuer_kind ───────────
--
-- Extracted VERBATIM from db.py's SCHEMA_DDL so the committed code and
-- production cannot drift. init_schema() is a manual one-off and no web
-- entrypoint calls it, so deploying #220 would NOT refresh this view: the
-- column would exist, the writer would populate it, and the admin badge
-- reading row.issuer_kind would silently render nothing.
--
-- issuer_kind is LAST (position 17). CREATE OR REPLACE VIEW is append-only:
-- every existing column keeps its name, type and ordinal. Verified
-- column-by-column against production's 16 before writing this.
CREATE OR REPLACE VIEW curator_review_queue AS
WITH current AS (
    SELECT currency_hex, issuer, category, tier
    FROM token_category_current
),
scored AS (
    SELECT
        tf.currency_hex,
        tf.issuer,
        tf.decoded_name,
        tf.trades_30d,
        tf.ticker_collision,
        tf.ticker_collision_of,
        tf.non_standard_code,
        tf.is_lp_token,
        if_t.domain,
        if_t.blackholed,
        -- Carried so /admin/token-review can render WHY there is no
        -- blackholed verdict. NULL blackholed on an AMM pool is correct but
        -- renders as an absent badge, which reads like "not blackholed";
        -- the kind makes the absence explicit.
        COALESCE(if_t.issuer_kind, 'account') AS issuer_kind,
        if_t.first_ledger_seen,
        cur.category AS current_category,
        cur.tier AS current_tier,
        -- log10-scaled volume component
        LOG(GREATEST(tf.trades_30d, 1) + 1) AS log_vol,
        -- log10-scaled amm-pool count proxy (real holder count TBD)
        LOG(GREATEST(tf.amm_pool_count, 1) + 1) AS log_holders,
        -- collision → 5x multiplier (impostor USDT/USDC/etc. jumps queue)
        CASE WHEN tf.ticker_collision THEN 5.0 ELSE 1.0 END AS collision_mult,
        -- self-submission signal: TBD in Layer 2c; placeholder 1.0
        1.0::float AS self_sub_mult,
        -- freshness: issuer <30d old + trades rising → bonus.
        -- 30d = ~2.6M ledgers (3.5s/ledger). Very rough proxy.
        CASE
            WHEN if_t.first_ledger_seen IS NOT NULL
             AND if_t.first_ledger_seen > (SELECT MAX(first_ledger_seen)::bigint - 2600000 FROM issuer_facts)
            THEN 2.0 ELSE 1.0
        END AS freshness_mult
    FROM token_facts tf
    LEFT JOIN issuer_facts if_t USING (issuer)
    LEFT JOIN current cur USING (currency_hex, issuer)
    -- Exclude already-touched tiers; keep bare + curator-inferred
    WHERE (cur.tier IS NULL OR cur.tier IN ('bare', 'curator-inferred', 'mechanical'))
      -- Exclude LP tokens from queue by default (they're structural)
      AND tf.is_lp_token = FALSE
      -- Exclude junk-hex from surface queue (they render as non_standard_code
      -- via the mechanical tier already)
      AND tf.non_standard_code = FALSE
)
SELECT
    currency_hex,
    issuer,
    decoded_name,
    trades_30d,
    ticker_collision,
    ticker_collision_of,
    domain,
    blackholed,
    current_category,
    current_tier,
    log_vol,
    log_holders,
    collision_mult,
    self_sub_mult,
    freshness_mult,
    -- Impact score: log(vol) * log(holders_proxy) * collision * self_sub * freshness
    (log_vol * log_holders * collision_mult * self_sub_mult * freshness_mult) AS impact_score,
    -- APPENDED LAST, position 17. CREATE OR REPLACE VIEW can only ADD
    -- columns at the END: every existing column must keep its name, type and
    -- ordinal. I first put this next to `blackholed` for readability, which
    -- would have aborted the replace with
    --   cannot change name of view column "current_category" to "issuer_kind"
    -- and rolled back the whole migration transaction with it.
    issuer_kind
FROM scored;

COMMIT;

-- Verification (run read-only afterwards):
--   SELECT count(*) FILTER (WHERE first_seen_at IS NULL) AS unset,
--          min(first_seen_at), max(first_seen_at) FROM token_facts;
--   SELECT count(*) FILTER (WHERE first_seen_at IS NULL) AS unset,
--          min(first_seen_at), max(first_seen_at) FROM issuer_facts;
-- Expect unset = 0 on both; issuer_facts min == max == 2026-09-06 23:42:53Z.
