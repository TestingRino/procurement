#!/bin/sh
# Container start: apply database migrations, optionally load starting data, then serve on
# 0.0.0.0:$PORT. The on-prem compose file runs its own command; this is what Cloud Run (staging)
# and a plain `docker run` use.
set -eu

if [ "${PT_ENV:-production}" = "staging" ]; then
  # Staging may start before every secret is added, so the smoke check can pass early.
  # Production never takes these shortcuts (app/config.py refuses to start instead).
  if [ -z "${PT_SESSION_SECRET:-}" ]; then
    echo "WARNING: PT_SESSION_SECRET is not set; using a random one, so sign-ins reset when the container restarts." >&2
    PT_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
    export PT_SESSION_SECRET
  fi
  if [ -z "${PT_DATABASE_URL:-}" ]; then
    echo "WARNING: PT_DATABASE_URL is not set; using a throwaway SQLite database (everything is lost on restart)." >&2
    export PT_DATABASE_URL="sqlite:////tmp/procurement-staging.db"
  fi
fi

alembic upgrade head
if [ "${PT_SEED_ON_START:-false}" = "true" ]; then
  python -m app.cli seed
fi
if [ "${PT_SEED_DEMO_USERS:-false}" = "true" ]; then
  # Example people (Riley Requestor, Pat ProjectLead, ...) so routing works for testers.
  # They have no password until an admin sets one. Refused in production.
  python -m app.cli demo-users
fi
if [ "${PT_SEED_DEMO_DATA:-false}" = "true" ]; then
  # Example requests in every stage (with photos and history). Skipped if already loaded;
  # refused in production. A failure must not stop the app.
  python -m app.cli demo-data || echo "WARNING: demo data not loaded; see the message above." >&2
fi
if [ "${PT_LOCAL_AUTH:-false}" = "true" ]; then
  # First admin for local sign-in, from PT_LOCAL_ADMIN_EMAIL + the PT_LOCAL_ADMIN_PASSWORD secret.
  # A bad or missing secret must not stop the app; it just means no local admin yet.
  python -m app.cli bootstrap-local-admin || echo "WARNING: local admin not created; see the message above." >&2
fi

if [ "${PT_RUN_MAILER:-false}" = "true" ]; then
  # Staging has no separate mail container: send queued email every 30 seconds and approval
  # reminders hourly from a background process. On-prem runs this as its own compose service.
  # A small supervisor restarts it if it ever exits (it should not), so notifications can't silently stop.
  ( while true; do python -m app.cli send-mail --loop || echo "WARNING: mail sender exited; restarting in 10 s" >&2; sleep 10; done ) &
fi

# --proxy-headers: honour X-Forwarded-* from the trusted front end (FORWARDED_ALLOW_IPS).
# The app writes its own access log (with the signed-in user), so uvicorn's is switched off; no server header.
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8080}" --proxy-headers --no-access-log --no-server-header --workers "${WEB_CONCURRENCY:-2}"
