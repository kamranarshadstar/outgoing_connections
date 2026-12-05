#!/bin/sh
# Applies db/migrations/*.sql that this database has not seen yet, in order.
# Run by the one-shot `db-migrate` service on every `docker compose up`, so
# existing volumes are upgraded automatically; the other services wait for it.
#
# Applied files are recorded in schema_migrations. A database created before
# that table existed (schema applied by docker-entrypoint-initdb.d) is
# bootstrapped by detecting which migrations are already present, so the seed
# rules in 002 are never re-inserted after you deleted or changed them.
set -eu

DIR="${MIGRATIONS_DIR:-/migrations}"
export PGHOST="${POSTGRES_HOST:-master-db}" PGPORT="${POSTGRES_PORT:-5432}"
export PGDATABASE="$POSTGRES_DB" PGUSER="$POSTGRES_USER" PGPASSWORD="$POSTGRES_PASSWORD"
export PGCONNECT_TIMEOUT=5 PGOPTIONS='-c client_min_messages=warning'

psql_q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }

i=0
until psql_q -tAc 'SELECT 1' >/dev/null 2>&1; do
    i=$((i + 1))
    [ "$i" -ge 30 ] && { echo "db-migrate: database not reachable" >&2; exit 1; }
    sleep 2
done

psql_q <<'SQL'
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Bootstrap: a database initialised before schema_migrations existed.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations)
       AND to_regclass('public.routing_rules') IS NOT NULL THEN
        INSERT INTO schema_migrations (filename) VALUES
            ('001_schema.sql'), ('002_seed_rules.sql');
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'destination_routes' AND column_name = 'country_code') THEN
            INSERT INTO schema_migrations (filename) VALUES ('003_geo_country.sql');
        END IF;
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'routing_rules' AND column_name = 'updated_at') THEN
            INSERT INTO schema_migrations (filename) VALUES ('004_web_ui.sql');
        END IF;
        RAISE WARNING 'db-migrate: bootstrapped schema_migrations for an existing database';
    END IF;
END $$;
SQL

applied=0
for f in "$DIR"/*.sql; do
    [ -e "$f" ] || continue
    name=$(basename "$f")
    done_already=$(psql_q -tAc "SELECT 1 FROM schema_migrations WHERE filename = '$name'")
    [ "$done_already" = "1" ] && continue
    echo "db-migrate: applying $name"
    # one transaction: the migration and its record commit together
    psql_q -1 -f "$f" -c "INSERT INTO schema_migrations (filename) VALUES ('$name')"
    applied=$((applied + 1))
done
echo "db-migrate: up to date ($applied applied)"
