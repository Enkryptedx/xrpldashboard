#!/usr/bin/env python3
"""Apply migrations/2027_01_02_audit_findings.sql, once, under owner creds.

Charlie approved this prod write on 2027-01-02 08:32 ET after a dry run showed
the table ABSENT and jj_ro's CREATE refused ("permission denied for schema
public"). It is deliberately a SEPARATE one-shot script rather than part of
init_schema(), which is broken against prod.

SECRETS (Tier 0, Charlie 2027-01-02)
------------------------------------
* DATABASE_URL is read from the PROCESS ENVIRONMENT and nowhere else. The
  launchd wrapper sources the owner env the same way every run_*.sh does.
* It is NEVER passed as an argument. `psql "$DATABASE_URL" -f file.sql` puts
  the credential in argv, where any `ps` can read it - that is exactly the
  prohibition, so this applier exists partly to avoid it.
* It is NEVER printed, logged, or echoed - not even partially, not even to
  confirm it is set. Only the host-free fact "DATABASE_URL present" is logged.
* This script prints DDL statement names, row counts and verification results.
  Nothing else.

IDEMPOTENT: every statement in the .sql is IF NOT EXISTS, so re-running is a
no-op and a partially-applied migration is finished by running it again.

Exit: 0 applied/already-present+verified | 2 env missing | 3 SQL failed
      | 4 verification failed
"""

from __future__ import annotations

import os
import pathlib
import sys

MIGRATION = "migrations/2027_01_02_audit_findings.sql"
TABLE = "audit_findings"

EXPECTED_INDEXES = {
    "audit_findings_run_ts_idx",
    "audit_findings_number_run_idx",
    "audit_findings_open_idx",
}


def log(msg: str) -> None:
    print(f"[apply_audit_findings_migration] {msg}", flush=True)


def main() -> int:
    repo = pathlib.Path(__file__).resolve().parent.parent
    sql_path = repo / MIGRATION
    if not sql_path.is_file():
        log(f"FAIL: migration not found at {MIGRATION}")
        return 2

    # Presence only. Never the value, never a prefix, never a host.
    if not os.environ.get("DATABASE_URL"):
        log("FAIL: DATABASE_URL not present in the environment. This script "
            "must run from scripts/run_audit_findings_migration.sh, which "
            "sources the owner env; it will not read any env file itself.")
        return 2
    log("DATABASE_URL present (value never read, logged, or passed as an arg)")

    try:
        import psycopg
    except Exception as e:  # pragma: no cover
        log(f"FAIL: psycopg import: {e}")
        return 3

    sql = sql_path.read_text(encoding="utf-8")
    log(f"applying {MIGRATION} ({len(sql)} bytes)")

    try:
        # psycopg reads the connection string from the environment variable
        # itself; it is not interpolated into any command line.
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("SET lock_timeout = '10s'")
                cur.execute("SET statement_timeout = '120s'")
                cur.execute(sql)
            conn.commit()
        log("SQL executed and committed")
    except Exception as e:
        # Exception text from the driver can quote the connection string on
        # some failure modes, so report only the exception TYPE.
        log(f"FAIL: SQL execution raised {type(e).__name__} "
            "(message suppressed: driver errors can echo the DSN)")
        return 3

    # ---- verify, separately from applying ----
    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_name = %s", (TABLE,))
                table_ok = (cur.fetchone() or [0])[0] == 1

                cur.execute(
                    "SELECT indexname FROM pg_indexes WHERE tablename = %s",
                    (TABLE,))
                found = {r[0] for r in cur.fetchall()}

                cur.execute(
                    "SELECT count(*) FROM information_schema.table_privileges "
                    "WHERE table_name = %s AND grantee = 'jj_ro' "
                    "AND privilege_type = 'SELECT'", (TABLE,))
                grant_ok = (cur.fetchone() or [0])[0] >= 1

                cur.execute(f"SELECT count(*) FROM {TABLE}")
                rows = (cur.fetchone() or [0])[0]
    except Exception as e:
        log(f"FAIL: verification raised {type(e).__name__}")
        return 4

    missing = EXPECTED_INDEXES - found
    log(f"table {TABLE}: {'present' if table_ok else 'MISSING'}")
    log(f"indexes present: {sorted(found & EXPECTED_INDEXES)}")
    if missing:
        log(f"indexes MISSING: {sorted(missing)}")
    log(f"jj_ro SELECT grant: {'yes' if grant_ok else 'NO'}")
    log(f"row count: {rows}")

    if not table_ok or missing or not grant_ok:
        log("RESULT: VERIFICATION FAILED")
        return 4
    log("RESULT: OK - table, indexes and grant all verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
