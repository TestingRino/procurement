#!/usr/bin/env bash
# pass/fail/warn always return 0, so "test && pass || fail" is a safe if/else here (SC2015).
# .env and app_secrets.sh exist only on the server (SC1091).
# shellcheck disable=SC2015,SC1091
# Preflight for the Procurement Tracker VM. Run from the deploy/ directory BEFORE `docker compose up`
# (run sheet step 7). It reads configuration but never prints secret values and changes nothing.
#
#   ./preflight.sh            run all checks
#   ./preflight.sh --help     show this help
#
# Exit codes: 0 all checks passed, 1 at least one check failed, 2 could not run (wrong directory).
set -uo pipefail

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  sed -n "5,12p" "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi
if [[ ! -f compose.yml ]]; then
  echo "Run this from the deploy/ directory (where compose.yml is)." >&2
  exit 2
fi

fails=0
pass() { printf '  PASS  %s\n' "$1"; }
fail() { printf '  FAIL  %s\n        -> %s\n' "$1" "$2"; fails=$((fails + 1)); }
warn() { printf '  WARN  %s\n        -> %s\n' "$1" "$2"; }
mode_of() { stat -c '%a' "$1" 2>/dev/null || echo "?"; }
# Production signs in with Entra unless .env says PT_REQUIRE_ENTRA=false: then local accounts only, never both.
# The same false values as the app (pydantic): false, 0, no, off, f, n, in any case.
entra_optional() { local v="${PT_REQUIRE_ENTRA:-true}"; case "${v,,}" in false | 0 | no | off | f | n) return 0 ;; *) return 1 ;; esac; }

echo "Tools"
if docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then pass "Docker Engine $(docker version --format '{{.Server.Version}}')"
else fail "Docker Engine" "Install Docker Engine (run sheet step 2) and add this account to the docker group."; fi
if docker compose version >/dev/null 2>&1; then pass "$(docker compose version | head -1)"
else fail "docker compose plugin" "Install docker-compose-plugin from Docker's apt repository."; fi

echo "Settings (.env)"
if [[ ! -f .env ]]; then
  fail ".env exists" "cp env.example .env && chmod 600 .env, then fill it in (step 6)."
else
  [[ "$(mode_of .env)" =~ ^6[04]0$ ]] && pass ".env permissions $(mode_of .env)" || fail ".env permissions $(mode_of .env)" "chmod 600 .env"
  # shellcheck disable=SC1091
  set -a; . ./.env; set +a
  oidc_keys=""; entra_optional || oidc_keys="PT_OIDC_AUTHORITY PT_OIDC_CLIENT_ID"
  for k in PT_VERSION PT_POSTGRES_IMAGE PT_BASE_URL $oidc_keys PT_MAIL_FROM; do
    [[ -n "${!k:-}" ]] && pass "$k is set" || fail "$k is set" "Fill in $k in .env."
  done
  [[ "${PT_POSTGRES_IMAGE:-}" == *@sha256:* ]] && pass "PostgreSQL image pinned by digest" \
    || fail "PostgreSQL image pinned by digest" "Use the value from env.example (name@sha256:...)."
  [[ "${PT_BASE_URL:-}" == https://* ]] && pass "PT_BASE_URL uses https" || fail "PT_BASE_URL uses https" "Set PT_BASE_URL=https://<hostname>."
  if ! entra_optional; then
    case "${PT_OIDC_AUTHORITY:-}" in
      https://login.microsoftonline.us/*/v2.0) pass "OIDC authority is GCC High (login.microsoftonline.us)";;
      https://login.microsoftonline.com/*) warn "OIDC authority is commercial Azure" "GCC High tenants use https://login.microsoftonline.us/<tenant-id>/v2.0";;
      *) fail "OIDC authority format" "Expected https://login.microsoftonline.us/<tenant-id>/v2.0";;
    esac
  fi
  if entra_optional; then
    warn "Entra sign-in is not required (PT_REQUIRE_ENTRA=false)" "Local accounts have no multi-factor sign-in, and the admin knows each temporary password until its owner changes it. Register the app in Entra (step 1) when you can."
    [[ "${PT_LOCAL_AUTH:-}" == "true" ]] && pass "PT_LOCAL_AUTH is true" || fail "PT_LOCAL_AUTH is true" "Set PT_LOCAL_AUTH=true, or nobody can sign in."
    [[ -n "${PT_LOCAL_ADMIN_EMAIL:-}" ]] && pass "PT_LOCAL_ADMIN_EMAIL is set" || fail "PT_LOCAL_ADMIN_EMAIL is set" "Set the first admin's email in .env (step 6)."
    [[ -z "${PT_OIDC_CLIENT_ID:-}" ]] && pass "PT_OIDC_CLIENT_ID is empty" \
      || fail "PT_OIDC_CLIENT_ID is empty" "PT_REQUIRE_ENTRA=false means local accounts only: empty the Entra settings, or remove PT_REQUIRE_ENTRA and PT_LOCAL_AUTH to sign in with Entra."
  fi
  if [[ "${PT_MAIL_BACKEND:-smtp}" == "smtp" ]]; then
    [[ -n "${PT_SMTP_HOST:-}" ]] && pass "SMTP relay host set" || fail "SMTP relay host set" "Set PT_SMTP_HOST (and PT_SMTP_PORT) in .env."
  else
    warn "PT_MAIL_BACKEND=${PT_MAIL_BACKEND}" "Emails will only be written to the mailer log, not sent."
  fi
  if docker image inspect "procurement-tracker:${PT_VERSION:-missing}" >/dev/null 2>&1; then pass "Image procurement-tracker:${PT_VERSION} is built"
  else fail "Image procurement-tracker:${PT_VERSION:-?} is built" "Build it (step 5) with that tag, or fix PT_VERSION."; fi
fi

echo "Secrets (values are never shown)"
if [[ -d secrets ]]; then
  [[ "$(mode_of secrets)" == "700" ]] && pass "secrets/ is private (700)" || fail "secrets/ permissions $(mode_of secrets)" "chmod 700 secrets"
  for f in db_admin_password db_owner_password db_password; do
    if [[ -s secrets/$f ]]; then pass "secrets/$f present"; else fail "secrets/$f present" "Create it (step 6)."; fi
  done
  if [[ -s secrets/app_secrets.sh ]]; then
    (
      # shellcheck disable=SC1091
      . ./secrets/app_secrets.sh
      [[ ${#PT_SESSION_SECRET} -ge 32 ]] && echo ok1
      [[ -n "${PT_OIDC_CLIENT_SECRET:-}" ]] && echo ok2
      admin_pw="${PT_LOCAL_ADMIN_PASSWORD:-}"
      [[ ${#admin_pw} -ge 12 ]] && echo ok3
    ) > /tmp/.pt_preflight.$$ 2>/dev/null
    grep -q ok1 /tmp/.pt_preflight.$$ && pass "PT_SESSION_SECRET is at least 32 characters" \
      || fail "PT_SESSION_SECRET is at least 32 characters" "Generate one: python3 -c \"import secrets; print(secrets.token_urlsafe(48))\""
    if ! entra_optional; then
      grep -q ok2 /tmp/.pt_preflight.$$ && pass "PT_OIDC_CLIENT_SECRET is set" || fail "PT_OIDC_CLIENT_SECRET is set" "Paste the Entra client secret value (step 1.4)."
    fi
    if entra_optional; then
      grep -q ok3 /tmp/.pt_preflight.$$ && pass "PT_LOCAL_ADMIN_PASSWORD is set" \
        || fail "PT_LOCAL_ADMIN_PASSWORD is set" "Set the first admin's password, 12 or more characters (step 6)."
    fi
    rm -f /tmp/.pt_preflight.$$
  else
    fail "secrets/app_secrets.sh present" "cp app_secrets.example.sh secrets/app_secrets.sh, fill it, chmod 444 (step 6)."
  fi
else
  fail "secrets/ directory" "mkdir -m 700 secrets (step 6)."
fi

echo "TLS certificate"
host="${PT_BASE_URL:-https://unset}"; host="${host#https://}"; host="${host%%/*}"
if [[ -s tls/server.crt && -s tls/server.key ]]; then
  c=$(openssl x509 -in tls/server.crt -noout -pubkey 2>/dev/null | openssl sha256)
  k=$(openssl pkey -in tls/server.key -pubout 2>/dev/null | openssl sha256)
  [[ -n "$c" && "$c" == "$k" ]] && pass "Key matches certificate" || fail "Key matches certificate" "server.key is not the key for server.crt."
  if openssl x509 -in tls/server.crt -noout -checkend $((30 * 86400)) >/dev/null 2>&1; then pass "Certificate valid for 30+ days"
  else fail "Certificate valid for 30+ days" "Renew it from the internal CA (step 4)."; fi
  if openssl x509 -in tls/server.crt -noout -ext subjectAltName 2>/dev/null | grep -qiF "DNS:${host}"; then pass "Certificate covers ${host}"
  else fail "Certificate covers ${host}" "Request a certificate whose Subject Alternative Name includes ${host}."; fi
  [[ "$(mode_of tls/server.key)" =~ ^[46]00$ ]] && pass "server.key permissions $(mode_of tls/server.key)" || warn "server.key permissions $(mode_of tls/server.key)" "chmod 600 tls/server.key"
else
  fail "tls/server.crt and tls/server.key" "Place the certificate (with chain) and key from the internal CA (step 4)."
fi

echo "Network (from this VM)"
if getent hosts "$host" >/dev/null 2>&1; then pass "DNS: $host resolves"; else fail "DNS: $host resolves" "Create the DNS record (step 4)."; fi
if ! entra_optional; then
  if [[ -n "${PT_OIDC_AUTHORITY:-}" ]] && curl -sf --max-time 10 "${PT_OIDC_AUTHORITY%/}/.well-known/openid-configuration" >/dev/null; then
    pass "Entra sign-in metadata reachable"
  else
    fail "Entra sign-in metadata reachable" "Allow outbound HTTPS to login.microsoftonline.us and check the tenant ID in PT_OIDC_AUTHORITY."
  fi
fi
if [[ "${PT_MAIL_BACKEND:-smtp}" == "smtp" && -n "${PT_SMTP_HOST:-}" ]]; then
  if timeout 5 bash -c "exec 3<>/dev/tcp/${PT_SMTP_HOST}/${PT_SMTP_PORT:-587}" 2>/dev/null; then pass "SMTP relay ${PT_SMTP_HOST}:${PT_SMTP_PORT:-587} reachable"
  else fail "SMTP relay ${PT_SMTP_HOST}:${PT_SMTP_PORT:-587} reachable" "Allow outbound to the relay, or check host/port."; fi
fi

echo "Compose file"
if docker compose config -q 2>/tmp/.pt_cfg.$$; then pass "docker compose config is valid"
else fail "docker compose config is valid" "$(head -1 /tmp/.pt_cfg.$$)"; fi
rm -f /tmp/.pt_cfg.$$

echo
if [[ $fails -eq 0 ]]; then echo "All checks passed. Next: docker compose up -d (step 7)."; exit 0; fi
echo "$fails check(s) failed. Fix them and run ./preflight.sh again."
exit 1
