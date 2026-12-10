#!/bin/sh
# Runs once, when the database volume is first created (the postgres image runs everything in
# /docker-entrypoint-initdb.d as the bootstrap superuser, against POSTGRES_DB).
#
# Three roles, so a compromise of the app cannot switch off the append-only audit trigger:
#   POSTGRES_USER  bootstrap superuser. Used only from inside this container (backups, maintenance).
#   pt_owner       owns the database and tables; runs migrations (the `migrate` service). No superuser.
#   pt_app         what the app and mailer connect as. Owns nothing; migration 0008 gives it data rights only.
set -eu

owner_pw="$(cat /run/secrets/db_owner_password)"
app_pw="$(cat /run/secrets/db_password)"

psql -v ON_ERROR_STOP=1 -v owner_pw="$owner_pw" -v app_pw="$app_pw" -v db="$POSTGRES_DB" \
  --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE pt_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'owner_pw';
CREATE ROLE pt_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_pw';
ALTER DATABASE :"db" OWNER TO pt_owner;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO pt_app;
GRANT USAGE ON SCHEMA public TO pt_app;
SQL
