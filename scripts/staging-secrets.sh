#!/usr/bin/env bash
# Generate the Procurement Tracker's staging secrets and store them in Google Secret Manager
# through smoke-landing, so nobody has to invent, type or see them.
#
#   scripts/staging-secrets.sh [--rotate] [--deploy] [--dry-run] [--smokectl PATH]
#
#   --rotate     replace secrets that already exist (default: keep them; signs everyone out)
#   --deploy     run `smokectl deploy ProcurementAutomation` afterwards (secrets reach staging on deploy)
#   --dry-run    show what would happen; generate and store nothing
#   --smokectl   path to smoke-landing's bin/smokectl (default: ~/smoke-landing/bin/smokectl)
#   --explain    say why before doing it
#   --help       this text
#
# Run in Cloud Shell as someone who can add smoke secrets (`smokectl grant-secrets`).
# Each value is generated and piped straight into `smokectl secret set`: it is never printed,
# written to disk, or kept in a shell variable. smoke-landing stores it as
# smoke-procurementautomation-<KEY> and wires it into the staging service on the next deploy.
#
# Exit codes: 0 done (or nothing to do), 1 a secret could not be stored, 2 cannot run.
set -euo pipefail

APP="ProcurementAutomation"
SMOKECTL="${HOME}/smoke-landing/bin/smokectl"
ROTATE=false; DEPLOY=false; DRY=false; EXPLAIN=false

usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --rotate) ROTATE=true ;;
    --deploy) DEPLOY=true ;;
    --dry-run) DRY=true ;;
    --explain) EXPLAIN=true ;;
    --smokectl) SMOKECTL="${2:?--smokectl needs a path}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

if $EXPLAIN; then
  cat <<'EOF'
Why: staging needs a session-signing key and a password for the first local admin. Generating
them here means they are long and random, never typed or shown, and live only in Secret Manager
(smoke-landing's single source of truth). The app reads them as environment variables at runtime.
EOF
fi

[[ -x "$SMOKECTL" ]] || { echo "Can't find smokectl at $SMOKECTL. Pass --smokectl /path/to/smoke-landing/bin/smokectl." >&2; exit 2; }
command -v openssl >/dev/null || { echo "openssl is required (it is in Cloud Shell)." >&2; exit 2; }
SMOKE_DIR="$(cd "$(dirname "$SMOKECTL")/.." && pwd)"

# Generators print one value without a trailing newline. smokectl strips one newline anyway.
gen_session_secret() { openssl rand -base64 48 | tr -d '\n'; }
# 32 URL-safe characters: easy to paste, far over the app's 12-character minimum, and never
# contains the admin email name (the app rejects passwords that do).
gen_admin_password() { openssl rand -base64 36 | tr -d '\n/+=' | cut -c1-32; }

# KEY:generator. Optional secrets (Entra, database, SMTP) are added by people when needed.
SECRETS=("PT_SESSION_SECRET:gen_session_secret" "PT_LOCAL_ADMIN_PASSWORD:gen_admin_password")

existing="$("$SMOKECTL" secret list "$APP" 2>/dev/null || true)"
prefix="smoke-$(echo "$APP" | tr '[:upper:]' '[:lower:]')-"
failed=0
for entry in "${SECRETS[@]}"; do
  key="${entry%%:*}"; gen="${entry#*:}"
  if grep -qw -- "${prefix}${key}" <<< "$existing" && ! $ROTATE; then
    echo "  keep   ${key} (already in Secret Manager; use --rotate to replace it)"
    continue
  fi
  if $DRY; then
    echo "  would  generate and store ${key}"
    continue
  fi
  if "$gen" | "$SMOKECTL" secret set "$APP" "$key" >/dev/null; then
    echo "  stored ${key} as ${prefix}${key}"
  else
    echo "  FAILED ${key}: check you can add smoke secrets (smokectl grant-secrets) and try again." >&2
    failed=1
  fi
done

project="$(sed -n 's/^GCP_PROJECT="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$SMOKE_DIR/smoke.config.env" 2>/dev/null | head -1)"
cat <<EOF

Sign in to staging as the email in .smoke.yml (PT_LOCAL_ADMIN_EMAIL). To see the admin password
when you need it (requires permission to read secret values):
  gcloud secrets versions access latest --secret ${prefix}PT_LOCAL_ADMIN_PASSWORD --project ${project:-<smoke GCP project>}
EOF

if [[ $failed -ne 0 ]]; then exit 1; fi
if $DEPLOY && ! $DRY; then
  echo; echo "Deploying so staging picks up the secrets..."
  "$SMOKECTL" deploy "$APP"
else
  echo; echo "Secrets reach staging on the next deploy: ${SMOKECTL} deploy ${APP}"
fi
