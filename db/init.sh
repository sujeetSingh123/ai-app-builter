#!/bin/bash
# Runs once, when the PostgreSQL data volume is first created.
# Two login roles with separate passwords, so each service can only reach
# its own data:
#   auth_svc     - owns the "auth" schema (user accounts) and nothing else
#   executor_svc - may create one schema per generated app; cannot see "auth".
#                  CREATEROLE lets it make one NOLOGIN role per app (app_<id>)
#                  that owns that app's schema. It runs every data query as
#                  that role, so PostgreSQL itself keeps each app's queries
#                  inside its own schema. (PostgreSQL 16 limits CREATEROLE to
#                  roles it created itself: it cannot touch auth_svc or make
#                  superusers.)
#   replicator   - REPLICATION only: the backup server (db/replica.sh) streams
#                  changes with it. It cannot read or change tables.
#
# An existing database (volume created before these lines were added) needs:
#   docker compose exec postgres psql -U postgres -d appbuilder \
#     -c "ALTER ROLE executor_svc CREATEROLE"
#   docker compose exec postgres psql -U postgres -d appbuilder \
#     -c "CREATE ROLE replicator REPLICATION LOGIN PASSWORD '<REPLICATION_DB_PASSWORD>'"
set -euo pipefail
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v auth_pw="$AUTH_DB_PASSWORD" -v exec_pw="$EXECUTOR_DB_PASSWORD" \
     -v repl_pw="$REPLICATION_DB_PASSWORD" <<'SQL'
CREATE ROLE auth_svc LOGIN PASSWORD :'auth_pw';
CREATE ROLE executor_svc LOGIN CREATEROLE PASSWORD :'exec_pw';
CREATE ROLE replicator REPLICATION LOGIN PASSWORD :'repl_pw';

REVOKE ALL ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE :"DBNAME" TO auth_svc, executor_svc;

CREATE SCHEMA auth AUTHORIZATION auth_svc;
REVOKE ALL ON SCHEMA auth FROM PUBLIC;

GRANT CREATE ON DATABASE :"DBNAME" TO executor_svc;
SQL
