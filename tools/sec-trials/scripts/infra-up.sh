#!/usr/bin/env bash
# Поднимает общую инфраструктуру стенда: Postgres и Redis в контейнерах.
# Идемпотентно: существующий контейнер запускается, отсутствующий создаётся.
set -euo pipefail

PG_NAME="${SEC_TRIALS_PG_CONTAINER:-sec-trials-pg}"
REDIS_NAME="${SEC_TRIALS_REDIS_CONTAINER:-sec-trials-redis}"
PG_PORT="${SEC_TRIALS_PG_PORT:-55432}"
REDIS_PORT="${SEC_TRIALS_REDIS_PORT:-56379}"
DB="${SEC_TRIALS_DB:-learnflow_trials}"

ensure() {
  local name="$1"; shift
  if docker inspect "$name" >/dev/null 2>&1; then
    docker start "$name" >/dev/null
  else
    docker run -d --name "$name" "$@" >/dev/null
  fi
}

ensure "$PG_NAME" -p "127.0.0.1:${PG_PORT}:5432" \
  -e POSTGRES_USER=learnflow -e POSTGRES_PASSWORD=learnflow -e "POSTGRES_DB=${DB}" postgres:16-alpine
ensure "$REDIS_NAME" -p "127.0.0.1:${REDIS_PORT}:6379" redis:7-alpine

for _ in $(seq 1 60); do
  if docker exec "$PG_NAME" pg_isready -U learnflow -d "$DB" >/dev/null 2>&1; then
    echo "postgres готов"
    exit 0
  fi
  sleep 1
done
echo "postgres не стал готов за 60 секунд" >&2
exit 1
