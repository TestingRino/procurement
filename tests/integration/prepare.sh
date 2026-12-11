#!/usr/bin/env bash
# Creates the private work folder for the integration stack (INTEG_WORK, default ~/.cache/procurement-integ):
# random database and app passwords, a self-signed certificate for localhost, and the stack's settings.
# Nothing in it is committed. Safe to rerun: existing passwords are kept; the certificate is renewed when
# it has less than 30 days left.
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
WORK="${INTEG_WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/procurement-integ}"
PT_VERSION="${PT_VERSION:-$(git -C "$REPO" rev-parse --short HEAD)}"
# The verified PostgreSQL pin lives in deploy/env.example (run sheet step 3).
PT_POSTGRES_IMAGE="${PT_POSTGRES_IMAGE:-$(sed -n 's/^PT_POSTGRES_IMAGE=//p' "$REPO/deploy/env.example")}"
[ -n "$PT_POSTGRES_IMAGE" ] || { echo "PT_POSTGRES_IMAGE not found in deploy/env.example" >&2; exit 1; }

mkdir -p "$WORK/pw" "$WORK/tls" "$WORK/evidence" "$WORK/backups"
chmod 700 "$WORK" "$WORK/pw"
chmod 755 "$WORK/tls"
pw() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }
for f in db_admin_password db_owner_password db_password; do
  [ -s "$WORK/pw/$f" ] || pw > "$WORK/pw/$f"
done
if [ ! -s "$WORK/pw/app_env.sh" ]; then
  {
    echo "export PT_SESSION_SECRET='$(pw)$(pw)'"
    echo "export PT_LOCAL_ADMIN_PASSWORD='$(pw)'"
    for v in PT_OIDC_CLIENT_SECRET PT_SMTP_USERNAME PT_SMTP_PASSWORD PT_SAM_API_KEY; do echo "export $v=''"; done
  } > "$WORK/pw/app_env.sh"
fi
# The database and app containers run as their own users, so the files are readable by all, inside the
# private folder only (as in run sheet step 6).
chmod 444 "$WORK"/pw/*

if ! openssl x509 -checkend $((30 * 86400)) -noout -in "$WORK/tls/server.crt" >/dev/null 2>&1; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj /CN=localhost \
    -addext subjectAltName=DNS:localhost,IP:127.0.0.1 \
    -keyout "$WORK/tls/server.key" -out "$WORK/tls/server.crt" 2>/dev/null
  chmod 644 "$WORK/tls/server.key" "$WORK/tls/server.crt"  # throwaway, localhost only; nginx reads them
fi

cat > "$WORK/stack.vars" <<EOF
INTEG_WORK=$WORK
PT_POSTGRES_IMAGE=$PT_POSTGRES_IMAGE
PT_VERSION=$PT_VERSION
PT_BASE_URL=https://localhost:18443
PT_TIMEZONE=America/Chicago
PT_LOCAL_AUTH=true
PT_LOCAL_ADMIN_EMAIL=integ-admin@example.com
PT_LOCAL_ADMIN_NAME=Integration Admin
PT_MAIL_BACKEND=log
PT_SAM_DEMO=true
PT_LOG_FORMAT=json
EOF
echo "$WORK"
