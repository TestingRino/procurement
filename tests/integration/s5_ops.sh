#!/usr/bin/env bash
# Scenario 5: operations on the running stack. Prints PASS/FAIL per check; exit 1 if any failed.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
WORK="${INTEG_WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/procurement-integ}"
export INTEG_WORK="$WORK"
PY="${PYTHON:-python3}"
CERT="$WORK/tls/server.crt"
URL=https://localhost:18443
EVID="$WORK/evidence"
cd "$HERE"
fails=0
check() { if eval "$2" >/dev/null 2>&1; then echo "PASS  $1"; else echo "FAIL  $1"; fails=$((fails + 1)); fi; }
# psql exits 1 when a statement is refused; the check looks at what it printed, not its exit code (pipefail).
psql_app() { ./dc exec -T db psql -U pt_app -d procurement -tAc "$1" 2>&1 || true; }
psql_admin() { ./dc exec -T db psql -U pt_admin -d procurement -tAc "$1"; }
pending() { psql_admin 'select count(*) from outbox where sent_at is null'; }
health() { docker inspect -f '{{.State.Health.Status}}' "$1"; }
app_ip() { docker inspect -f '{{(index .NetworkSettings.Networks "ptinteg_frontend").IPAddress}}' ptinteg-app-1; }

echo "== app role on PostgreSQL"
for sql in "UPDATE audit_events SET summary='x' WHERE id=1" "DELETE FROM vendor_checks WHERE id=1" \
           "UPDATE vendor_checks SET result='Clear' WHERE id=1" "TRUNCATE audit_events" \
           "ALTER TABLE audit_events DISABLE TRIGGER ALL" "UPDATE alembic_version SET version_num='x'"; do
  check "app role refused: $sql" "psql_app \"$sql\" | grep -qE 'permission denied|must be owner'"
done
check "app role reads the migration version" "psql_app 'SELECT version_num FROM alembic_version' | grep -qE '^[0-9]{4}$'"

echo "== health and mail"
check "deep health 200 through the proxy" "curl -fsS --cacert '$CERT' $URL/health/deep | grep -q '\"status\": \"ok\"'"
# The mailer sends on its own pass; scenarios 1-4 have just queued mail, so wait up to two passes.
for _ in $(seq 1 24); do [ "$(pending)" = 0 ] && break; sleep 5; done
echo "      outbox: $(psql_admin 'select count(*) from outbox') queued, $(pending) not sent"
check "every queued email sent" "[ \"\$(pending)\" = 0 ]"

echo "== worker check saves evidence on the shared volume"
"$PY" - <<'EOF'
from drv import forms, sign_in

b = sign_in("buyer@example.com")
new = next(f for f in forms(b.get("/admin/vendors").text) if f.action == "/admin/vendors" and f.data().get("id") == [""])
fields = new.data(name="Blue Mesa Technologies", uei="DEMO00000005", business_size="SB", is_active="on")
b.post("/admin/vendors", fields, step="add never-checked vendor for the worker")
EOF
since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
./dc restart mailer >/dev/null 2>&1
for _ in $(seq 1 30); do docker logs --since "$since" ptinteg-mailer-1 2>&1 | grep -q 'SAM.gov: vendor' && break; sleep 2; done
docker logs --since "$since" ptinteg-mailer-1 2>&1 | grep 'SAM.gov: vendor' | tail -1
check "worker checked the new vendor" "docker logs --since '$since' ptinteg-mailer-1 2>&1 | grep -q 'SAM.gov: vendor'"
check "verify-files: no problems" "./dc run --rm -T cli verify-files 2>&1 | grep -q ' 0 problem(s)'"

echo "== the proxy follows the app to a new address"
old_ip=$(app_ip)
./dc stop app >/dev/null 2>&1
# Hold the app's old address so it comes back on a new one, as after an upgrade.
grab=$(docker run -d --rm --network ptinteg_frontend --entrypoint sleep \
  "procurement-tracker:$(sed -n 's/^PT_VERSION=//p' "$WORK/stack.vars")" 120)
./dc start app >/dev/null 2>&1
new_ip=$(app_ip)
echo "      app address $old_ip -> $new_ip"
for _ in $(seq 1 30); do curl -fs -o /dev/null --cacert "$CERT" $URL/health && break; sleep 2; done  # 502 while it boots
check "proxy reaches the restarted app at its new address (no proxy restart)" \
  "[ '$old_ip' != '$new_ip' ] && curl -fsS --cacert '$CERT' $URL/health"
docker rm -f "$grab" >/dev/null 2>&1
check "data survives the restart (request INTEG-1 still closed)" \
  "psql_admin \"select status from purchase_requests where title like 'INTEG-1%'\" | grep -qx closed"

echo "== backup and restore drill (default commands)"
rm -rf "$WORK/backups"
check "backup.sh" "COMPOSE='$HERE/dc' BACKUP_DIR='$WORK/backups' bash '$REPO/deploy/backup.sh' > '$EVID/backup.log' 2>&1"
check "restore-drill.sh with its default file check" \
  "COMPOSE='$HERE/dc' BACKUP_DIR='$WORK/backups' bash '$REPO/deploy/restore-drill.sh' > '$EVID/restore-drill.log' 2>&1"
tail -3 "$EVID/restore-drill.log"

echo "== mailer health (Docker health check runs every 60 s)"
for _ in $(seq 1 18); do [ "$(health ptinteg-mailer-1)" = healthy ] && break; sleep 10; done
check "mailer container healthy" "[ \"\$(health ptinteg-mailer-1)\" = healthy ]"

echo "== deployment verifier (staging profile)"
python3 -I "$REPO/scripts/verify_deployment.py" --url $URL --profile staging --cafile "$CERT" \
  --log-check-cmd "$HERE/hooks/logchk.sh" --log-wait 20 --monitor-check-cmd "$HERE/hooks/mon.sh" \
  --backup-dir "$WORK/backups" --json "$EVID/verify_deployment.json" > "$EVID/verify_deployment.txt" 2>&1
check "verify_deployment.py: no failures" "grep -q ', 0 failed' '$EVID/verify_deployment.txt'"
grep -E 'passed,|FAIL' "$EVID/verify_deployment.txt"

echo "scenario 5: $fails failed"
exit $((fails > 0))
