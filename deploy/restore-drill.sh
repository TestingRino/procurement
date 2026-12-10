#!/usr/bin/env bash
# Restore drill: prove a backup can actually be restored, WITHOUT touching the live database.
#
#   deploy/restore-drill.sh                      # the newest backup in $BACKUP_DIR
#   deploy/restore-drill.sh procurement-20261203T0200Z
#
# It restores into a scratch database (procurement_restore_drill), unpacks the uploads into a temporary
# folder, then checks:
#   1. the backup's checksums still match (nothing was damaged in storage);
#   2. the restored row counts and migration version equal what was recorded at backup time;
#   3. every uploaded file exists and matches its recorded SHA-256 (python -m app.cli verify-files).
# It prints how long the restore took: write that number down, it is your real recovery time.
# Run it after the first backup, after every upgrade that changes the database, and at least quarterly.
#
# Settings are the same as backup.sh, plus:
#   VERIFY_CMD   command that runs `verify-files` against $DRILL_DB_NAME and $DRILL_UPLOADS_DIR
#                (the default starts a one-off app container as this user, so it can read the private
#                scratch folder, and connects as APP_DB_USER with the app role's password; override for tests)
#   APP_DB_USER  the role the file check connects as (default pt_app, the app's own data-only role)
#   DRILL_DB_NAME  scratch database name (default procurement_restore_drill; never the live one)
#   KEEP=1       keep the scratch database and files for inspection
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "$0")" && pwd)"
BACKUP_DIR="${BACKUP_DIR:-/backup}"
COMPOSE="${COMPOSE:-docker compose -f $HERE/compose.yml}"
DB_EXEC="${DB_EXEC-$COMPOSE exec -T db}"
DB_USER="${DB_USER:-pt_admin}"
APP_DB_USER="${APP_DB_USER:-pt_app}"
DB_NAME="${DB_NAME:-procurement}"
DRILL_DB_NAME="${DRILL_DB_NAME:-procurement_restore_drill}"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
fail() { log "RESTORE DRILL FAILED: $*"; exit 1; }

[ "$DRILL_DB_NAME" != "$DB_NAME" ] || fail "DRILL_DB_NAME must not be the live database ($DB_NAME)."
case "$DRILL_DB_NAME" in *[!a-z0-9_]*|"") fail "DRILL_DB_NAME may only contain a-z, 0-9 and _." ;; esac

if [ -n "${1:-}" ]; then
  case "$1" in /*) SRC="$1" ;; *) SRC="$BACKUP_DIR/$1" ;; esac
else
  SRC="$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name 'procurement-????????T????Z' | sort | tail -n 1)"
  [ -n "$SRC" ] || fail "No backups found in $BACKUP_DIR. Run deploy/backup.sh first."
fi
[ -f "$SRC/manifest.sha256" ] || fail "$SRC is not a backup folder (no manifest.sha256)."
log "drilling with $SRC"
START=$(date +%s)

log "1/5 checking the backup's checksums"
( cd "$SRC" && sha256sum -c --quiet manifest.sha256 ) || fail "A backup file does not match its checksum: the backup is damaged. Use an older one."

get() { grep "^$1=" "$SRC/meta.txt" | cut -d= -f2-; }

WORK="$(mktemp -d)"
RESTORED="$WORK/uploads"
mkdir "$RESTORED"
# shellcheck disable=SC2086
dbx() { $DB_EXEC "$@"; }
cleanup() {
  status=$?
  if [ "${KEEP:-0}" != "1" ]; then
    dbx psql -U "$DB_USER" -d postgres -qc "DROP DATABASE IF EXISTS $DRILL_DB_NAME" >/dev/null 2>&1 || true
    rm -rf -- "$WORK"
  else
    log "KEEP=1: scratch database $DRILL_DB_NAME and $WORK left in place."
  fi
  exit "$status"
}
trap cleanup EXIT

log "2/5 restoring the database into $DRILL_DB_NAME"
dbx psql -U "$DB_USER" -d postgres -qc "DROP DATABASE IF EXISTS $DRILL_DB_NAME" -c "CREATE DATABASE $DRILL_DB_NAME" >/dev/null \
  || fail "Could not create the scratch database. The database role needs CREATEDB."
dbx pg_restore -U "$DB_USER" -d "$DRILL_DB_NAME" --no-owner --exit-on-error < "$SRC/db.dump" \
  || fail "pg_restore failed."

q() { dbx psql -U "$DB_USER" -d "$DRILL_DB_NAME" -tAc "$1" | tr -d '[:space:]'; }
log "3/5 comparing the restored data with what was recorded at backup time"
check() {  # name, restored value, expected value
  [ "$2" = "$3" ] || fail "$1: restored $2 but the backup recorded $3."
  log "    $1 = $2"
}
check "migration" "$(q 'select version_num from alembic_version')" "$(get migration)"
check "requests" "$(q 'select count(*) from purchase_requests')" "$(get requests)"
check "attachments" "$(q 'select count(*) from attachments')" "$(get attachments)"
check "audit events" "$(q 'select count(*) from audit_events')" "$(get audit_events)"

log "4/5 unpacking the uploaded files"
tar -xzf "$SRC/uploads.tar.gz" -C "$RESTORED" || fail "Could not unpack uploads.tar.gz."

log "5/5 checking every uploaded file against its recorded checksum"
export DRILL_DB_NAME DRILL_UPLOADS_DIR="$RESTORED" COMPOSE
if [ -z "${VERIFY_CMD:-}" ]; then
  # A one-off app container on the backend network: reads the scratch database as the app role, and runs as
  # this user so it can read the unpacked files (the scratch folder is private to this user).
  VERIFY_CMD='$COMPOSE run --rm --no-deps -T --user "$(id -u):$(id -g)" -v "$DRILL_UPLOADS_DIR":/restore:ro --entrypoint /bin/sh app -c \
    ". /run/secrets/app_secrets && export PT_DATABASE_URL=postgresql+psycopg://'"$APP_DB_USER"':\$(cat /run/secrets/db_password)@db/$DRILL_DB_NAME PT_UPLOAD_DIR=/restore && python -m app.cli verify-files"'
fi
bash -c "$VERIFY_CMD" || fail "File verification found problems (listed above). This backup would lose or corrupt documents."

END=$(date +%s)
log "RESTORE DRILL PASSED in $((END - START)) seconds."
log "Record this in docs/runbooks/operations.md (restore log): backup $(basename "$SRC"), $((END - START)) s."
