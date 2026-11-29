#!/bin/bash
# ЛР6: запуск Read-Replica PostgreSQL (потокова фізична реплікація, асинхронна).
#
# Перший запуск (порожній volume):
#   1. чекаємо Primary;
#   2. ідемпотентно створюємо на Primary користувача реплікації і слот реплікації
#      (слот гарантує, що Primary не видалить WAL, поки репліка його не отримала);
#   3. pg_basebackup знімає повну копію Primary і (-R) створює standby.signal + primary_conninfo.
# Наступні запуски: просто стартуємо як standby, репліка сама дочитує WAL, якого не вистачає.
set -euo pipefail

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
: "${PRIMARY_HOST:=db}" "${PRIMARY_PORT:=5432}" "${PRIMARY_USER:=globus}" "${PRIMARY_PASSWORD:=globus}"
: "${REPLICATION_USER:=replicator}" "${REPLICATION_PASSWORD:=replicator}" "${REPLICATION_SLOT:=replica_1}"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "[replica] очікую Primary ${PRIMARY_HOST}:${PRIMARY_PORT}..."
  until pg_isready -q -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$PRIMARY_USER"; do sleep 1; done

  echo "[replica] створюю користувача реплікації та слот на Primary (якщо їх ще немає)"
  PGPASSWORD="$PRIMARY_PASSWORD" psql -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$PRIMARY_USER" -d postgres \
    -v ON_ERROR_STOP=1 -v repl_user="$REPLICATION_USER" -v repl_pass="$REPLICATION_PASSWORD" \
    -v slot="$REPLICATION_SLOT" <<'SQL'
SELECT format('CREATE ROLE %I WITH REPLICATION LOGIN PASSWORD %L', :'repl_user', :'repl_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'repl_user') \gexec
SELECT pg_create_physical_replication_slot(:'slot')
WHERE NOT EXISTS (SELECT 1 FROM pg_replication_slots WHERE slot_name = :'slot');
SQL

  echo "[replica] pg_basebackup: копіюю дані Primary"
  mkdir -p "$PGDATA" && chown postgres:postgres "$PGDATA" && chmod 700 "$PGDATA"
  PGPASSWORD="$REPLICATION_PASSWORD" gosu postgres pg_basebackup \
    -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$REPLICATION_USER" -D "$PGDATA" \
    -X stream -R -S "$REPLICATION_SLOT" --checkpoint=fast
  echo "[replica] копію знято, стартую як standby"
fi

# hot_standby=on: репліка приймає SELECT (Read-Only).
# hot_standby_feedback=on: Primary не видаляє версії рядків, які ще читає репліка (менше конфліктів запитів).
# Затримку застосування WAL для демонстрації Stale Read вмикають «на ходу»:
#   ALTER SYSTEM SET recovery_min_apply_delay = '5s'; SELECT pg_reload_conf();
exec gosu postgres postgres \
  -c hot_standby=on \
  -c hot_standby_feedback=on \
  -c max_standby_streaming_delay=30s
