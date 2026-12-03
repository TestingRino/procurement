#!/usr/bin/env bash
# Backup of the Procurement Tracker: the database AND the uploaded files, verified, with retention.
# Run nightly from the VM's cron or a systemd timer as the `deploy` user (see docs/runbooks/operations.md).
#
#   BACKUP_DIR=/backup deploy/backup.sh
#
# Why the database is dumped BEFORE the files: the app only ever adds files (removal is a soft delete
# that keeps the file), so every attachment in the dump has its file in the archive taken a moment later.
# A file saved in between is an extra, harmless leftover ("orphan"), never a missing one.
#
# Each run makes  $BACKUP_DIR/procurement-<UTC time>/  containing:
#   db.dump           PostgreSQL custom-format dump (restore with pg_restore)
#   uploads.tar.gz    the uploaded files
#   meta.txt          what was backed up (row counts, migration version) so a restore can be checked
#   manifest.sha256   checksums of the three files above
# and updates  $BACKUP_DIR/LAST_SUCCESS  (monitors alert when it is older than ~26 hours).
#
# Settings (environment variables; the defaults suit the on-prem compose stack):
#   BACKUP_DIR       where backups go (default /backup). Must be a different disk or a mount, not the data volume.
#   RETENTION_DAYS   delete backups older than this, always keeping the newest 3 (default 35)
#   OFFSITE_CMD      optional command run after a good backup, given the backup folder as $1, e.g.
#                    OFFSITE_CMD='rsync -a "$1" backup@vault.example.internal:/srv/procurement/'
#   DB_EXEC, APP_EXEC  how to run a command in the db / app container (defaults use docker compose);
#                      overridable so the script can be tested against any PostgreSQL
#   DB_USER, DB_NAME, UPLOADS_PATH  (defaults: procurement, procurement, /data/uploads)
#
# Backups contain personal data and uploaded documents: keep BACKUP_DIR on encrypted storage and
# restrict who can read it (the script creates files readable only by its user).
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "$0")" && pwd)"
BACKUP_DIR="${BACKUP_DIR:-/backup}"
RETENTION_DAYS="${RETENTION_DAYS:-35}"
COMPOSE="${COMPOSE:-docker compose -f $HERE/compose.yml}"
DB_EXEC="${DB_EXEC-$COMPOSE exec -T db}"
APP_EXEC="${APP_EXEC-$COMPOSE exec -T app}"
DB_USER="${DB_USER:-procurement}"
DB_NAME="${DB_NAME:-procurement}"
UPLOADS_PATH="${UPLOADS_PATH:-/data/uploads}"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
fail() { log "BACKUP FAILED: $*"; exit 1; }

case "$BACKUP_DIR" in ""|"/") fail "BACKUP_DIR must be set to a real folder (it is '$BACKUP_DIR')." ;; esac
case "$RETENTION_DAYS" in ''|*[!0-9]*) fail "RETENTION_DAYS must be a whole number of days." ;; esac
mkdir -p "$BACKUP_DIR" || fail "Cannot create $BACKUP_DIR."
[ -w "$BACKUP_DIR" ] || fail "$BACKUP_DIR is not writable by $(id -un)."

STAMP="$(date -u +%Y%m%dT%H%MZ)"
OUT="$BACKUP_DIR/procurement-$STAMP"
TMP="$OUT.partial"
[ ! -e "$OUT" ] || fail "$OUT already exists (a backup for this minute was already made)."
mkdir "$TMP"

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    rm -rf -- "$TMP"
    date -u +%Y-%m-%dT%H:%M:%SZ > "$BACKUP_DIR/LAST_FAILURE" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# shellcheck disable=SC2086  # DB_EXEC / APP_EXEC are command prefixes and must word-split
log "1/6 dumping the database"
$DB_EXEC pg_dump -U "$DB_USER" -d "$DB_NAME" --format=custom --no-owner > "$TMP/db.dump" \
  || fail "pg_dump failed. Is the db container running? (docker compose ps)"

# shellcheck disable=SC2086
log "2/6 archiving uploaded files from $UPLOADS_PATH"
$APP_EXEC tar -C "$UPLOADS_PATH" -czf - . > "$TMP/uploads.tar.gz" \
  || fail "Archiving the uploads failed. Is the app container running and the volume mounted?"

# shellcheck disable=SC2086
log "3/6 verifying both files can be read back"
$DB_EXEC pg_restore --list < "$TMP/db.dump" > /dev/null || fail "The database dump is not readable."
gzip -t "$TMP/uploads.tar.gz" && tar -tzf "$TMP/uploads.tar.gz" > /dev/null || fail "The uploads archive is damaged."

# shellcheck disable=SC2086
q() { $DB_EXEC psql -U "$DB_USER" -d "$DB_NAME" -tAc "$1" | tr -d '[:space:]'; }
log "4/6 recording what was backed up"
{
  echo "created_utc=$STAMP"
  echo "host=$(hostname)"
  echo "app_version=${PT_VERSION:-unknown}"
  echo "migration=$(q 'select version_num from alembic_version')"
  echo "requests=$(q 'select count(*) from purchase_requests')"
  echo "attachments=$(q 'select count(*) from attachments')"
  echo "audit_events=$(q 'select count(*) from audit_events')"
  echo "upload_files=$(tar -tzf "$TMP/uploads.tar.gz" | grep -vc '/$' || true)"
} > "$TMP/meta.txt"
cat "$TMP/meta.txt" >&2

log "5/6 writing checksums"
( cd "$TMP" && sha256sum db.dump uploads.tar.gz meta.txt > manifest.sha256 )

mv "$TMP" "$OUT"
date -u +%Y-%m-%dT%H:%M:%SZ > "$BACKUP_DIR/LAST_SUCCESS"
log "backup complete: $OUT ($(du -sh "$OUT" | cut -f1))"

if [ -n "${OFFSITE_CMD:-}" ]; then
  log "6/6 copying off the VM"
  bash -c "$OFFSITE_CMD" _ "$OUT" || fail "The off-VM copy failed. The local backup is fine; fix OFFSITE_CMD and re-run the copy."
else
  log "6/6 no OFFSITE_CMD set: this backup exists only on this VM. Set one before go-live."
fi

# Retention: remove old backups, but always keep the newest three whatever their age.
mapfile -t all < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name 'procurement-????????T????Z' | sort)
keep_from=$(( ${#all[@]} - 3 ))
for i in "${!all[@]}"; do
  [ "$i" -lt "$keep_from" ] || continue
  d="${all[$i]}"
  if [ -n "$(find "$d" -maxdepth 0 -mtime +"$RETENTION_DAYS")" ]; then
    log "removing old backup $d"
    rm -rf -- "$d"
  fi
done
