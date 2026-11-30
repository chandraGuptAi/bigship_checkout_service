#!/bin/sh
# Runs once when the local postgres volume is first created (docker-entrypoint-initdb.d).
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_role=bsc_app -v app_password="$BSC_LOCAL_APP_DB_PASSWORD" -v owner_role="$POSTGRES_USER" -v dbname="$POSTGRES_DB" \
  -f /provision/provision_roles.sql
