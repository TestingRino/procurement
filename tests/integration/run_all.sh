#!/usr/bin/env bash
# Clean integrated run: a fresh stack from empty volumes, the run sheet's data steps, then scenarios 1-5.
# Usage: PYTHON=<interpreter with the app's requirements> tests/integration/run_all.sh   (see README.md)
# Exit status 1 if anything failed. Evidence: <work folder>/evidence.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
PY="${PYTHON:-python3}"
WORK="$("$HERE/prepare.sh")" || { echo "FAIL prepare.sh"; exit 1; }
export INTEG_WORK="$WORK" PT_TIMEZONE=America/Chicago
cd "$HERE"
VERSION="$(sed -n 's/^PT_VERSION=//p' "$WORK/stack.vars")"
if ! docker image inspect "procurement-tracker:$VERSION" >/dev/null 2>&1; then
  echo "== building procurement-tracker:$VERSION"
  docker build -q -t "procurement-tracker:$VERSION" "$REPO" >/dev/null || { echo "FAIL image build"; exit 1; }
fi
rm -rf "$WORK/evidence" && mkdir "$WORK/evidence"
./dc --profile tools down -v --remove-orphans >/dev/null 2>&1
echo "== image procurement-tracker:$VERSION, fresh volumes"
./dc up -d >/dev/null 2>&1 || { echo "FAIL compose up"; ./dc ps -a; exit 1; }
for _ in $(seq 1 30); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' ptinteg-app-1 2>/dev/null)" = healthy ] && break
  sleep 3
done
./dc ps -a --format '{{.Service}}: {{.Status}}' | tee "$WORK/evidence/stack.txt"
fails=0
echo "== run sheet step 8 and staging data, as the app role"
for c in seed demo-users demo-data bootstrap-local-admin check-config; do
  if ./dc run --rm -T cli "$c" > "$WORK/evidence/cli-$c.log" 2>&1; then
    echo "PASS  cli $c"
  else
    echo "FAIL  cli $c"; fails=$((fails + 1))
  fi
done
results=()
for s in setup_people.py s1_lifecycle.py s2_separation.py s3_sam.py s4_imports.py; do
  echo "== $s"
  out=$("$PY" "$HERE/$s" 2>&1 | tail -1)
  echo "$out" | cut -c1-600
  results+=("$s: ${out%% *}")
  [ "${out%% *}" = PASS ] || fails=$((fails + 1))
done
echo "== s5_ops.sh"
"$HERE/s5_ops.sh" 2>&1 | tee "$WORK/evidence/s5.txt"
[ "${PIPESTATUS[0]}" = 0 ] || fails=$((fails + 1))
results+=("s5_ops.sh: $(tail -1 "$WORK/evidence/s5.txt")")
echo "== summary"
printf '%s\n' "${results[@]}" | tee "$WORK/evidence/summary.txt"
echo "evidence: $WORK/evidence"
exit $((fails > 0))
