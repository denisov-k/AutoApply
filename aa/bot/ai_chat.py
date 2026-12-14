"""Разговор владельца с ИИ в боте: обычное сообщение — задача для Claude на сервере (разговор продолжается), /ai, /new."""
from __future__ import annotations

import os
import threading
from aa.i18n import tr
from aa import telegram
from aa import llm
from aa.bot.router import command


@command("/ai", "/claude", "/new")   # /claude: прежнее имя, работает как синоним
def _cmd_claude(m, text, con):
    task = text.split(maxsplit=1)[1] if " " in text else ""
    new = text.startswith(("/claude_new", "/ai_new", "/new"))
    if not task:
        telegram.send(tr("Напишите задачу: <code>/ai обнови список каналов</code>. Новый разговор — /new &lt;задача&gt;."))
        return
    start_claude(task, new)


# Чат владельца в боте: помощник по поиску работы, а не разработчик. Разработку ведут не здесь.
OWNER_ROLE = ("Ты отвечаешь владельцу в Telegram-боте автооткликов. Он ищет работу; помогай с этим: вакансии, отклики, "
              "ответы HR, письма, настройки поиска и профилей, что делает бот и почему. Отвечай коротко и по-русски, "
              "как в мессенджере. Не предлагай действий разработчика (git, коммиты, файлы .bak, правка кода, деплой, "
              "таймеры, live), если владелец сам об этом не просит: служебные и незакоммиченные файлы к его вопросам "
              "не относятся. Если сообщение начинается с цитаты сообщения бота, владелец отвечает на него.")


_CLAUDE_LOCK = None


def start_claude(task: str, new: bool) -> None:
    global _CLAUDE_LOCK
    if _CLAUDE_LOCK is None:
        _CLAUDE_LOCK = threading.Lock()
    busy = _CLAUDE_LOCK.locked()
    threading.Thread(target=_claude_locked, args=(task, new), daemon=True).start()
    telegram.send(tr("⏳ Claude занят прошлой задачей, эта следующая в очереди.") if busy else tr("🧠 Взял, думаю..."))


def _claude_locked(task: str, new: bool) -> None:
    with _CLAUDE_LOCK:
        _claude_task(task, new)


def _claude_task(task: str, new: bool) -> None:
    """/ai <задача> (или /claude): ИИ в папке проекта (Claude Code или провайдер из «Настройка» → «ИИ»), разговор продолжается (--continue), пока не /claude_new.
    Права — AA_CLAUDE_TOOLS из .env (на сервере полный набор, на ноутбуке по умолчанию только чтение)."""
    r = llm.run(task, "owner_chat", timeout=60 * 60, cont=not new, check=False,
                tools=os.environ.get("AA_CLAUDE_TOOLS", "Read Grep Glob").split(), system=OWNER_ROLE)
    out = (r.text if r.ok else tr("ошибка: {p0}", p0=r.error)).strip() or tr("(пустой ответ)")
    for i in range(0, min(len(out), 16000), 3900):
        telegram.send(telegram.esc(out[i:i + 3900]))
