-- audit_findings: the ONLY Neon object the public-number auditor writes.
--
-- NOT APPLIED. This file is a dry-run artifact awaiting Charlie's explicit go
-- (2027-01-02: "The audit_findings CREATE is a prod write: dry run, then my go").
--
-- HOW IT MUST BE APPLIED, when approved:
--   * As an ISOLATED migration, run once by a walker wrapper under owner creds.
--     NOT via init_schema() - that function is broken against prod, so schema
--     changes are migrated explicitly before deploy, never implicitly on boot.
--   * Never by me, and never from an interactive session: jj_ro is SELECT-only
--     and Postgres refusing these statements is the guardrail working, not an
--     obstacle to route around (Tier 0 secrets rule).
--
-- WHAT MAY NEVER GO IN A ROW HERE (Tier 0 secrets rule, 2027-01-02):
--   no connection string, no key, no token, and no raw row of live data that
--   could carry one. This table holds counts, ids, verdicts and formulas.
--   `expected` / `observed` / `detail` are bounded, human-readable summaries
--   produced by the checks - they are NOT a dumping ground for query output.
--
-- Report only: nothing here ever gates a deploy.

CREATE TABLE IF NOT EXISTS audit_findings (
    id             BIGSERIAL    PRIMARY KEY,
    run_ts         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    run_id         TEXT         NOT NULL,
    number_id      TEXT         NOT NULL,
    check_name     TEXT         NOT NULL,
    verdict        TEXT         NOT NULL,
    expected       TEXT,
    observed       TEXT,
    detail         TEXT,
    -- The one ledger moment this finding was judged at, and the ledger the
    -- source itself declared. Both NULL is legitimate: it means the number is
    -- not ledger-sourced (e.g. a code allowlist) or declared nothing, and the
    -- verdict column already says which.
    ledger_audit   BIGINT,
    ledger_source  BIGINT,
    CONSTRAINT audit_findings_verdict_known CHECK (
        verdict IN ('PASS','FAIL','UNCOMPARABLE','UNDECLARED','EXPECTED','ADVISORY')
    ),
    -- Bound the free-text columns so a check cannot accidentally persist a
    -- large payload (and with it, anything sensitive it happened to contain).
    CONSTRAINT audit_findings_text_bounded CHECK (
        COALESCE(length(expected), 0) <= 500
    AND COALESCE(length(observed), 0) <= 500
    AND COALESCE(length(detail),   0) <= 2000
    )
);

CREATE INDEX IF NOT EXISTS audit_findings_run_ts_idx
    ON audit_findings (run_ts DESC);

CREATE INDEX IF NOT EXISTS audit_findings_number_run_idx
    ON audit_findings (number_id, run_ts DESC);

-- Findings worth looking at first. UNCOMPARABLE and PASS are deliberately
-- excluded: UNCOMPARABLE is not a problem, and PASS is the common case.
CREATE INDEX IF NOT EXISTS audit_findings_open_idx
    ON audit_findings (run_ts DESC)
    WHERE verdict IN ('FAIL','UNDECLARED');

COMMENT ON TABLE audit_findings IS
    'Public-number auditor output. Report only; never gates a deploy. '
    'Counts/ids/verdicts only - no credentials, keys, or raw data rows.';

GRANT SELECT ON audit_findings TO jj_ro;
