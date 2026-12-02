#!/usr/bin/env bash
# Тестовый Postgres 18 в Docker — только для pytest на этой машине.
# Слушает только 127.0.0.1, пароль одноразовый (создаётся при каждом up),
# данные живут внутри контейнера и пропадают при down.
#
#   scripts/test-db.sh up      поднять (адрес базы пишется в .test-db-url)
#   scripts/test-db.sh down    остановить и удалить
#   scripts/test-db.sh status  показать состояние
#   scripts/test-db.sh url     напечатать адрес базы
set -euo pipefail

NAME="tgbot-test-pg"
IMAGE="postgres:18"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
URL_FILE="$ROOT/.test-db-url"

port_busy() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }

free_port() {
  local port="${TEST_DB_PORT:-55432}"
  while port_busy "$port"; do port=$((port + 1)); done
  echo "$port"
}

case "${1:-}" in
  up)
    if docker ps --format '{{.Names}}' | grep -qx "$NAME" && [ -f "$URL_FILE" ]; then
      echo "Тестовая база уже работает ($URL_FILE)"
      exit 0
    fi
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    port="$(free_port)"
    password="$(openssl rand -hex 16)"
    docker run -d --rm --name "$NAME" \
      -e POSTGRES_PASSWORD="$password" -e POSTGRES_DB=tgbot_test \
      -p "127.0.0.1:${port}:5432" "$IMAGE" >/dev/null
    (umask 077 && echo "postgresql://postgres:${password}@127.0.0.1:${port}/tgbot_test" > "$URL_FILE")
    for _ in $(seq 1 60); do
      # Первый запуск Postgres делает временный рестарт — ждём готовности по TCP.
      if docker exec "$NAME" pg_isready -q -h 127.0.0.1 -U postgres -d tgbot_test 2>/dev/null; then
        echo "Тестовая база готова: 127.0.0.1:${port} (адрес в .test-db-url)"
        exit 0
      fi
      sleep 0.5
    done
    echo "Тестовая база не поднялась за 30 с" >&2
    docker logs --tail 20 "$NAME" >&2 || true
    exit 1
    ;;
  down)
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -f "$URL_FILE"
    echo "Тестовая база остановлена"
    ;;
  status)
    if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
      docker ps --filter "name=^${NAME}$" --format '{{.Names}}: {{.Status}}, {{.Ports}}'
    else
      echo "Тестовая база не запущена"
    fi
    ;;
  url)
    cat "$URL_FILE"
    ;;
  *)
    echo "Использование: $0 up|down|status|url" >&2
    exit 2
    ;;
esac
