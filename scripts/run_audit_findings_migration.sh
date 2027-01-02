#!/usr/bin/env bash
#
# ONE-SHOT migration wrapper: creates the audit_findings table.
#
# This is NOT a recurring walker and has NO plist. It is run once, by hand, by
# Charlie (or by an operator with owner access) after PR review:
#
#     ~/xrpl_test/scripts/run_audit_findings_migration.sh
#
# WHY IT IS A WRAPPER AND NOT SOMETHING JJ RUNS
# ---------------------------------------------
# Tier 0 secrets rule (Charlie, 2027-01-02): owner credentials belong only to
# the wrapper scripts, and JJ never reads the env file nor applies a prod write
# from an interactive session. So JJ authored this wrapper and the applier; the
# wrapper sources the owner env exactly as every other run_*.sh does, and the
# credential never reaches a command line, a log, or JJ.
#
# WHY scripts/ AND NOT launchd/: launchd/ is gitignored in this repo
# (.gitignore:139) because the plists and their generated wrappers are tracked
# in the private infra repo instead. This one-shot has no plist and needs to be
# reviewable in THIS repo next to the migration it applies, so it lives in
# scripts/. It is the same class of credentialed wrapper, in the only tracked
# place that makes sense for it.
#
# Idempotent: every statement in the migration is IF NOT EXISTS, so running
# this twice is a no-op and a partially-applied migration is finished by
# running it again.
#
# Charlie approved the DDL on 2027-01-02 08:32 ET, after a dry run proved the
# table was ABSENT and that jj_ro's CREATE was refused with
# "permission denied for schema public".
#
# Exit: 0 ok | 78 env unreadable | 2 env/file missing | 3 SQL failed
#       | 4 verification failed
set -euo pipefail

ENV_FILE="$HOME/.config/xrpldashboard/env"
if [[ ! -r "$ENV_FILE" ]]; then
  echo "[$(date '+%F %T')] ERROR: env file missing or unreadable: $ENV_FILE" >&2
  exit 78  # EX_CONFIG
fi
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

REPO="/Users/charliebruce/xrpl_test"
PYTHON="$REPO/venv/bin/python"
SCRIPT="$REPO/scripts/apply_audit_findings_migration.py"
LOG_DIR="$REPO/launchd_logs/audit_findings_migration"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/$(date '+%Y-%m-%d').log"

echo "[$(date '+%F %T')] one-shot audit_findings migration starting" | tee -a "$LOG"

# cd into the repo so the applier resolves migrations/ relative to itself.
cd "$REPO"
rc=0
"$PYTHON" "$SCRIPT" 2>&1 | tee -a "$LOG" || rc=$?

echo "[$(date '+%F %T')] exit=$rc" | tee -a "$LOG"
exit "$rc"
