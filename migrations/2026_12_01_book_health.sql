-- book_health: one row per order book, written by the Lenovo's
-- xrpld-book-health timer, read by Render's price check.
--
-- NOT APPLIED. Run manually against prod after a dated backup; see the
-- dry-run plan. init_schema() is a manual one-off that no web entrypoint
-- calls, so deploying code does NOT create this table -- the migration must
-- land BEFORE the Render wiring is merged, or every request falls closed.
--
-- WHY A TABLE AT ALL. Render computes the header price inside gunicorn and
-- cannot reach 127.0.0.1:5005 on the Lenovo. Order-book depth is only
-- measurable through an admin-role connection: the public port caps
-- book_offers at 100 offers regardless of `limit`, and on a dust-heavy book
-- (USDC median offer $10.28 across 346 offers) that cap lands somewhere
-- different every call -- which is what produced a one-off $2,096 depth
-- reading against an otherwise stable $42k. So the Lenovo measures and
-- writes; Render reads and judges staleness.
--
-- ONE ROW PER BOOK, keyed by book_id rather than (pair, venue): the three
-- books are not interchangeable and must be nameable individually in the
-- hover text.

BEGIN;

CREATE TABLE IF NOT EXISTS book_health (
    -- 'XRP/USDC.circle' | 'XRP/USD.gatehub' | 'XRP/USD.bitstamp'
    book_id         TEXT PRIMARY KEY,

    -- TRUE only for the Circle USDC book. Only USDC sources can SATISFY the
    -- "at least one healthy USDC source" rule. GateHub and Bitstamp can
    -- still FAIL the check by disagreeing while healthy, but they can never
    -- qualify it -- a dead legacy book must not be able to green-light a
    -- price on its own.
    counts_as_usdc  BOOLEAN NOT NULL DEFAULT FALSE,

    -- When the Lenovo measured, not when Render read. Render treats any row
    -- older than 180s as IGNORED, so a stalled timer degrades to pool-only
    -- rather than to a stale cross-check silently vouching for a price.
    measured_at     TIMESTAMPTZ NOT NULL,

    healthy         BOOLEAN NOT NULL,

    -- TRUE when a side returned exactly the requested limit, i.e. the server
    -- truncated it. Depth is then a LOWER BOUND, which can only make a
    -- verdict more cautious, never falsely healthy. At limit=1000 both
    -- gh_asks and bs_asks hit the cap, which is why this column exists.
    capped          BOOLEAN NOT NULL DEFAULT FALSE,

    mid             NUMERIC,
    best_bid        NUMERIC,
    best_ask        NUMERIC,
    spread_pct      NUMERIC,

    -- FUNDED USD within 1% of the MID, both sides added. Face amounts lie:
    -- USDC's largest offer is $272,478 face but $50,101 funded, and
    -- Bitstamp advertises a $6,100,000 offer that is entirely unfunded.
    depth_usd       NUMERIC,
    largest_usd     NUMERIC,

    offers_fetched  INTEGER,
    counted         INTEGER,

    -- Why a book was ignored, verbatim into the visitor hover.
    reason          TEXT
);

-- Render's read is always "fresh rows for these book_ids", so index the
-- staleness predicate rather than the key.
CREATE INDEX IF NOT EXISTS book_health_measured_at_idx
    ON book_health (measured_at DESC);

COMMIT;

-- Verification (read-only, after applying):
--   SELECT book_id, counts_as_usdc, healthy, capped,
--          round(spread_pct,2) AS spread, round(depth_usd) AS depth,
--          measured_at
--     FROM book_health ORDER BY book_id;
-- Expect zero rows until the Lenovo timer is enabled -- an empty table must
-- fail the check closed, never serve.
--
-- Rollback:
--   BEGIN; DROP TABLE IF EXISTS book_health; COMMIT;
-- Safe at any time: nothing else reads it, and Render falls closed without
-- it, which is the same behaviour as before this feature existed.
