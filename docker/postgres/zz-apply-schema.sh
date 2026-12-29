#!/usr/bin/env bash
set -euo pipefail

apply_schema() {
  local db_name=$1

  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db_name" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_bigm;
SQL

  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db_name" \
    --file /docker-entrypoint-initdb.d/schema.sql
}

# Create the database (and grant privileges) when it does not yet exist so that
# apply_schema can connect. This honors TEST_DB_NAME overrides, which init.sql
# cannot (it is static SQL executed by psql and cannot read shell env vars).
ensure_database() {
  local db_name=$1
  local admin_db="${POSTGRES_DB:-context_store}"
  local exists

  exists=$(psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$admin_db" \
    -tAc "SELECT 1 FROM pg_database WHERE datname = '${db_name}'")

  if [ "$exists" != "1" ]; then
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$admin_db" \
      -c "CREATE DATABASE \"${db_name}\""
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$admin_db" \
      -c "GRANT ALL PRIVILEGES ON DATABASE \"${db_name}\" TO \"${POSTGRES_USER}\""
  fi
}

# Provision the disposable test database (SPEC.md §18.6). tests/safety.py refuses to
# run destructive fixtures unless every property set up here can be verified:
#   - the admin-owned marker comment exists on the test database, and
#   - the test role is unprivileged, does not own the database (so it cannot forge
#     the marker) and cannot connect to any other database.
# The test role owns only the tables, which TRUNCATE requires.
provision_test_database() {
  local admin_db="${POSTGRES_DB:-context_store}"
  export TEST_DB_NAME="${TEST_DB_NAME:-context_store_test}"
  export TEST_DB_USER="${TEST_DB_USER:-context_store_test}"
  export TEST_DB_PASSWORD="${TEST_DB_PASSWORD:-test_only_password}"

  if [[ ! "$TEST_DB_NAME" =~ ^[a-z0-9_]+_test$ ]] || [ "$TEST_DB_NAME" = "$admin_db" ]; then
    echo "TEST_DB_NAME must be a dedicated *_test database" >&2
    return 1
  fi
  if [[ ! "$TEST_DB_USER" =~ ^[a-z0-9_]+$ ]] || [ "$TEST_DB_USER" = "$POSTGRES_USER" ]; then
    echo "TEST_DB_USER must be a dedicated role, not POSTGRES_USER" >&2
    return 1
  fi

  ensure_database "$TEST_DB_NAME"

  # The password is read from the environment to keep it out of process arguments.
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$TEST_DB_NAME" \
    -v admin_db="$admin_db" <<'SQL'
\set db `printf '%s' "$TEST_DB_NAME"`
\set role `printf '%s' "$TEST_DB_USER"`
\set password `printf '%s' "$TEST_DB_PASSWORD"`
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_bigm;
CREATE ROLE :"role" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD :'password';
REVOKE CONNECT ON DATABASE :"admin_db" FROM PUBLIC;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"role";
GRANT USAGE, CREATE ON SCHEMA public TO :"role";
SET ROLE :"role";
\i /docker-entrypoint-initdb.d/schema.sql
RESET ROLE;
COMMENT ON DATABASE :"db" IS 'chronos-graph:disposable-test-database:v1';
SQL
}

apply_schema "${POSTGRES_DB:-context_store}"
provision_test_database
