-- Durable last-processed-ledger high-water mark for the XRPL stream.
-- Charlie 2026-12-09: restarts stay automatic, so the code must make them
-- harmless. The startup backfill replays from THIS mark and nothing else.
--
-- Why not events.ledger_index: measured over 22,189 healthy ledgers only
-- 8.7% appear in events (whale + watchlisted transactions only), with a max
-- healthy index gap of 139 against a real outage of 80 -- so gaps there are
-- mostly sparsity, not loss, and inferring from it invents phantom ledgers.
-- Why not worker_heartbeat.last_ledger: fleet-shared, upsert-only, no
-- history, and best-effort rather than a progress contract.
--
-- Safe to apply while the stream is running. The code tolerates this table
-- being absent (read_stream_progress returns None -> backfill is skipped),
-- so the deploy may precede this migration.
CREATE TABLE IF NOT EXISTS stream_ledger_progress (
    worker                TEXT   PRIMARY KEY,
    last_processed_ledger BIGINT NOT NULL,
    updated_ts            BIGINT NOT NULL,
    backfilled_through    BIGINT,
    note                  TEXT
);
