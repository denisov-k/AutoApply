#!/bin/bash
# Без аргументов: бот + обработчик очереди задач + расписание в одном контейнере.
# С аргументами: выполнить команду (например, claude, hh-applicant-tool ... auth).
cd /app
if [ "$#" -gt 0 ]; then exec "$@"; fi
# lock-файлы от прошлого запуска контейнера: PID в новом контейнере могут совпасть
rm -f work/run.lock work/watch.lock work/tg_dm.lock work/worker.pid work/drain.pid work/critical.lock work/forms.lock
supercronic -quiet /etc/aa-crontab &
python run.py bot &
python run.py worker &   # очередь задач: прогон этапами, формы (aa/jobs.py)
# если упал любой из процессов, падаем целиком, docker перезапустит
wait -n
exit 1
