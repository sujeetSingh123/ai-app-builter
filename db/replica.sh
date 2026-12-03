#!/bin/sh
# Entrypoint of the PostgreSQL backup server (streaming replica).
#
# First start: copy the primary with pg_basebackup. "-R" writes
# standby.signal and the connection settings, so the server starts as a
# read-only standby that streams every change (WAL) from the primary.
# Later starts: the data directory already exists, so just run.
#
# Promote it (failure demo, scripts/postgres_failover.py):
#   docker compose exec -u postgres postgres-replica pg_ctl promote -D "$PGDATA"
set -eu
PGDATA="${PGDATA:-/var/lib/postgresql/data}"
mkdir -p "$PGDATA"
chown -R postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "replica: cloning the primary at $PRIMARY_HOST"
  until su-exec postgres env PGPASSWORD="$REPLICATION_DB_PASSWORD" \
        pg_basebackup -h "$PRIMARY_HOST" -U replicator -D "$PGDATA" \
                      -R -X stream --checkpoint=fast --progress; do
    echo "replica: primary not ready, retrying in 3 s"
    rm -rf "${PGDATA:?}"/*
    sleep 3
  done
  echo "replica: clone done, starting as standby"
fi
# pg_basebackup -R stored the connection settings in postgresql.auto.conf.
exec su-exec postgres postgres -c hba_file=/etc/postgresql/pg_hba.conf -c hot_standby=on
