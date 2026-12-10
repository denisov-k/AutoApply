# AutoApply в контейнере: Python-зависимости, Claude Code CLI, браузер для форм, supercronic (расписание).
# Код и данные НЕ в образе: репозиторий монтируется в /app (см. docker-compose.yml).
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates git tzdata ripgrep \
 && rm -rf /var/lib/apt/lists/*

# Браузер для отправки форм с сервера: Node 22 (из официального образа), Playwright MCP и Chromium.
# Версии закреплены: обновлять вместе.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g --no-fund --no-audit @playwright/mcp@0.0.86 \
 && node /usr/local/lib/node_modules/@playwright/mcp/node_modules/playwright/cli.js install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* /root/.npm

# supercronic: cron для контейнеров
ENV SUPERCRONIC_URL=https://github.com/aptible/supercronic/releases/download/v0.2.51/supercronic-linux-amd64 \
    SUPERCRONIC_SHA1SUM=1692066e350a88ff4d7d6474fe3c7a6c41ec5e89
RUN curl -fsSL -o /usr/local/bin/supercronic "$SUPERCRONIC_URL" \
 && echo "${SUPERCRONIC_SHA1SUM}  /usr/local/bin/supercronic" | sha1sum -c - \
 && chmod +x /usr/local/bin/supercronic

# Claude Code (официальный установщик), бинарник кладём в /usr/local/bin
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && cp -L /root/.local/bin/claude /usr/local/bin/claude \
 && rm -rf /root/.local /root/.claude* \
 && claude --version

# Python-зависимости в /opt/venv (в /app будет симлинк .venv -> /opt/venv)
COPY requirements.lock /tmp/requirements.lock
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -q -r /tmp/requirements.lock

RUN useradd -m -u 10001 -s /bin/bash aa
COPY deploy/docker/crontab /etc/aa-crontab
COPY deploy/docker/entrypoint.sh /usr/local/bin/aa-entrypoint
RUN chmod +x /usr/local/bin/aa-entrypoint

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONIOENCODING=utf-8 \
    PYTHONUNBUFFERED=1 \
    DISABLE_AUTOUPDATER=1 \
    AA_CLAUDE_EXE=/usr/local/bin/claude

USER aa
WORKDIR /app
ENTRYPOINT ["/usr/local/bin/aa-entrypoint"]
