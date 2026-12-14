#!/usr/bin/env bash
# Обновить autoapply на сервере: подтянуть код, прогнать тесты и перезапустить, только если всё в порядке.
#   deploy/deploy.sh [remote] [branch]      по умолчанию origin main
# Порядок: git pull --ff-only → права файлов → тесты (упали — без перезапуска, код уже обновлён, см. вывод) →
# ждём, пока закончится небезопасная задача очереди (work/critical.lock: отклики, отправка, формы) и формы,
# запущенные вручную (work/forms.lock), до 30 минут → перезапуск. Прерванные безопасные этапы продолжатся сами.
# Docker (deploy/docker) или systemd (deploy/systemd) определяется сам.
set -euo pipefail

REMOTE="${1:-origin}"
BRANCH="${2:-main}"
APP="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE="$APP/deploy/docker/docker-compose.yml"
WAIT_MIN=30
cd "$APP"
git() { command git -c safe.directory="*" "$@"; }   # каталог принадлежит пользователю контейнера, не root

echo "== код: $REMOTE/$BRANCH"
before="$(git rev-parse --short HEAD)"
git pull -q --ff-only "$REMOTE" "$BRANCH"
after="$(git rev-parse --short HEAD)"
echo "   $before → $after"

if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx autoapply; then
  MODE=docker
  chown -R 10001:10001 "$APP"          # пользователь контейнера
  run_tests() { docker exec -w /app autoapply python -m unittest discover -s tests; }
  restart() { docker compose -f "$COMPOSE" restart; }
else
  MODE=systemd
  run_tests() { (cd "$APP" && .venv/bin/python -m unittest discover -s tests); }
  restart() { systemctl restart aa-bot.service; }
fi
echo "== режим: $MODE"

echo "== тесты"
log="$(mktemp)"
if ! run_tests >"$log" 2>&1; then
  grep -E "^(ERROR|FAIL):" "$log" || true
  tail -3 "$log"
  echo "!! тесты упали: перезапуск отменён. Код уже $after, работающий процесс ещё старый." >&2
  rm -f "$log"
  exit 1
fi
tail -1 "$log"
rm -f "$log"

echo "== ждём окончания отправок и форм"
for ((i = 0; i < WAIT_MIN * 2; i++)); do
  busy=""
  for f in work/critical.lock work/forms.lock; do [ -f "$f" ] && busy="$busy $f"; done
  [ -z "$busy" ] && break
  ((i % 4 == 0)) && echo "   идёт:$busy"
  sleep 30
done
if [ -n "$busy" ]; then
  echo "!! через $WAIT_MIN мин всё ещё идёт:$busy — перезапуск отменён, запустите скрипт позже." >&2
  exit 2
fi

echo "== перезапуск"
restart
echo "готово: $after"
