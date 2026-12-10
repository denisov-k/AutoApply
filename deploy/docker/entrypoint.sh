#!/bin/bash
# Без аргументов: бот + расписание в одном контейнере (общие lock-файлы run/watch).
# С аргументами: выполнить команду (например, claude, hh-applicant-tool ... auth).
cd /app
if [ "$#" -gt 0 ]; then exec "$@"; fi
# lock-файлы от прошлого запуска контейнера: PID в новом контейнере могут совпасть
rm -f work/run.lock work/watch.lock work/tg_dm.lock
supercronic -quiet /etc/aa-crontab &
python run.py bot &
# если упал любой из двух процессов, падаем целиком, docker перезапустит
wait -n
exit 1
