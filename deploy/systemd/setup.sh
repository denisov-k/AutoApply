#!/usr/bin/env bash
# Развёртывание autoapply на чистом Ubuntu 22.04/24.04 (VPS).
# Запуск из корня репозитория: sudo bash deploy/systemd/setup.sh
# Ставит Python venv, Node + Claude Code, systemd-таймеры. Ключи и входы делаете вы (см. README).
set -euo pipefail

USER_NAME=${USER_NAME:-autoapply}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
APP=/home/$USER_NAME/autoapply

id "$USER_NAME" >/dev/null 2>&1 || adduser --disabled-password --gecos "" "$USER_NAME"

apt-get update
apt-get install -y python3-venv python3-pip git curl ufw fail2ban

# Node 20 + Claude Code (ИИ работает через claude -p по вашей подписке Claude)
if ! command -v node >/dev/null; then
  curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
  apt-get install -y nodejs
fi
npm install -g @anthropic-ai/claude-code

# Код в домашнюю папку пользователя
if [ "$SRC" != "$APP" ]; then
  mkdir -p "$APP"
  cp -r "$SRC"/. "$APP"/
fi
chown -R "$USER_NAME:$USER_NAME" "$APP"

# Шаблоны настроек (существующие файлы не трогаем)
cd "$APP"
[ -f config.toml ] || sudo -u "$USER_NAME" cp config.example.toml config.toml
[ -f .env ] || sudo -u "$USER_NAME" cp .env.example .env
[ -f channels.txt ] || sudo -u "$USER_NAME" cp channels.example.txt channels.txt
[ -f companies.txt ] || sudo -u "$USER_NAME" cp companies.example.txt companies.txt
for f in facts criteria tone; do
  [ -f "profile/$f.md" ] || sudo -u "$USER_NAME" cp "profile/$f.example.md" "profile/$f.md"
done
chmod 600 .env

# Python
sudo -u "$USER_NAME" python3 -m venv "$APP/.venv"
sudo -u "$USER_NAME" "$APP/.venv/bin/pip" install -q -r "$APP/requirements.lock"

# Firewall: снаружи только SSH
ufw allow OpenSSH
ufw --force enable

# systemd: таймеры ставим, но включаем после входа в hh и Claude (см. README)
cp "$APP"/deploy/systemd/*.service "$APP"/deploy/systemd/*.timer /etc/systemd/system/
sed -i "s#__USER__#$USER_NAME#g; s#__APP__#$APP#g" /etc/systemd/system/aa-*.service
systemctl daemon-reload

cat <<EOF

Готово. Дальше по README, шаг «Входы»:
 1) sudo -iu $USER_NAME claude          -> /login, войти по подписке Claude, выйти (/exit)
 2) cd $APP && sudo -u $USER_NAME .venv/bin/hh-applicant-tool -c secrets/hh auth
 3) cd $APP && sudo -u $USER_NAME .venv/bin/python run.py setup   (бот; почту и Telegram он спросит сам)
 4) заполнить config.toml и profile/*.md
 5) systemctl enable --now aa-bot.service aa-run.timer aa-watch.timer
EOF
