"""Маршрутизация бота: регистрация команд (@command), кнопок (@callback) и ожиданий ответа (@awaiting), разбор входящих сообщений и нажатий, цикл getUpdates. Обработчики — commands.py, awaits.py, ai_chat.py."""
from __future__ import annotations

import logging
import threading
import time
from aa.core import db, kv_get, kv_set, load_env, set_env
from aa.i18n import tr
from aa import telegram
from dataclasses import dataclass
from typing import Callable
from aa.apply import linkadd
from aa.bot import facts_wizard
from aa.bot import site_accounts
from aa.apply import owner
from aa.apply.linkadd import is_link

log = logging.getLogger("aa.bot")


COMMANDS: list[tuple[str, Callable]] = []


CALLBACKS: dict[str, Callable] = {}


@dataclass
class Await:
    handle: Callable                         # (m, key, text, con) -> None
    secret: Callable = lambda key: False     # удалить сообщение пользователя из чата (пароли, ключи, коды)
    exclusive: bool = False                  # не отдавать текст в ответ на вопрос из формы, пока ждём это
    accepts: Callable = lambda key, text: True   # похоже ли сообщение на ожидаемый ответ (ключ, код); нет: обычное


AWAITS: dict[str, Await] = {}


def command(*prefixes: str):
    def deco(fn):
        for p in prefixes:
            COMMANDS.append((p, fn))
        COMMANDS.sort(key=lambda x: -len(x[0]))
        return fn
    return deco


def callback(kind: str):
    def deco(fn):
        CALLBACKS[kind] = fn
        return fn
    return deco


def awaiting(kind: str, secret: Callable = lambda key: False, exclusive: bool = False,
             accepts: Callable = lambda key, text: True):
    def deco(fn):
        AWAITS[kind] = Await(fn, secret, exclusive, accepts)
        return fn
    return deco


def _delete_message(m: dict) -> None:
    try:
        telegram.api("deleteMessage", chat_id=m["chat"]["id"], message_id=m["message_id"])
    except Exception:  # noqa: BLE001
        telegram.send(tr("Не смог удалить сообщение с секретом, удалите его сами."))


def handle_callback(cb: dict) -> None:
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    kind, action, key = (data.split(":", 2) + ["", ""])[:3]
    fn = CALLBACKS.get(kind)
    note = fn(cb, action, key, db()) if fn else ""
    if note is None:
        return
    try:
        telegram.api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190])
        if note and msg and not note.startswith("✏️"):
            telegram.api("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                 reply_markup={"inline_keyboard": [[{"text": note[:60], "callback_data": "noop"}]]})
    except Exception as e:  # noqa: BLE001
        log.warning("callback reply: %s", e)


def handle_text(m: dict) -> None:
    """Порядок: файл → команда → ответ на вопрос из формы → капча → ожидаемый ответ → задача для Claude."""
    text = (m.get("text") or "").strip()
    con = db()
    if m.get("document"):   # файл: резюме (/facts) или cookies сайта (/accounts)
        waiting = telegram.expected(con) or ""
        if waiting == "w:fx_cv":
            telegram.clear_expected(con)
            facts_wizard.on_document(m)
        elif waiting.startswith("w:cookies_"):
            telegram.clear_expected(con)
            site_accounts.on_cookies(m, waiting.split("_", 1)[1])
        else:
            telegram.send(tr("Файлы бот принимает, когда ждёт резюме (/facts) или cookies сайта (/accounts)."))
        return
    for prefix, fn in COMMANDS:
        if text.startswith(prefix):
            fn(m, text, con)
            return
    pending = telegram.expected(con) or ""
    kind, _, key = pending.partition(":")
    spec = AWAITS.get(kind)
    if spec and text and not text.startswith("/") and not spec.accepts(key, text):
        # ждали ключ, а пришло обычное сообщение: не удалять его и не принимать за ключ
        telegram.clear_expected(con)
        telegram.send(tr("Это не похоже на ключ, поэтому ждать его перестал. Прислать ключ позже: /setup."))
        spec, pending = None, ""
    if text and not text.startswith("/") and not (spec and spec.exclusive):
        note = owner.take_reply(con, (m.get("reply_to_message") or {}).get("message_id"), text)
        if note:
            telegram.send(note)
            return
    if kv_get(con, "await_captcha") == "1" and text and not text.startswith("/"):
        kv_set(con, "await_captcha", "")
        kv_set(con, "captcha_answer", text)
        telegram.send(tr("Принял, отправляю капчу."))
        return
    if spec:
        telegram.clear_expected(con)
        if spec.secret(key):
            _delete_message(m)
        spec.handle(m, key, text, con)
        return
    if pending:
        telegram.clear_expected(con)   # неизвестный вид ожидания: сбросить, чтобы не зависнуть
    url = is_link(text)
    if url:   # ссылка на вакансию: прочитать, оценить, в очередь (aa/apply/linkadd.py)
        telegram.send(tr("🔎 Смотрю вакансию по ссылке, это до минуты."))
        threading.Thread(target=linkadd.add, args=(url,), daemon=True).start()
        return
    if text and not text.startswith("/"):
        # обычное сообщение = задача для ИИ на сервере (продолжаем текущий разговор); реплай на сообщение бота:
        # ИИ видит, на что отвечают, иначе короткое «да» ему непонятно
        quoted = ((m.get("reply_to_message") or {}).get("text") or (m.get("reply_to_message") or {}).get("caption") or "")
        if quoted:
            text = tr("(Владелец отвечает на сообщение бота: «{p0}»)\n\n{p1}", p0=quoted[:1500], p1=text)
        ai_chat.start_claude(text, False)


def process_updates(timeout: int = 0) -> int:
    """Забирает накопившиеся нажатия/сообщения. timeout>0 — long polling."""
    con = db()
    offset = int(kv_get(con, "tg_offset", "0") or 0)
    updates = telegram.api("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])
    for u in updates:
        kv_set(con, "tg_offset", str(u["update_id"] + 1))
        m = u.get("message")
        cb = u.get("callback_query")
        sender = str(((m or cb or {}).get("from") or {}).get("id", ""))
        if not telegram.chat_id() and m and (m.get("text") or "").startswith("/start"):
            set_env("TG_CHAT_ID", str(m["chat"]["id"]))
            log.info("TG_CHAT_ID сохранён: %s", m["chat"]["id"])
        if sender != telegram.chat_id():
            continue  # чужие сообщения игнорируем
        try:
            if cb:
                handle_callback(cb)
            elif m:
                handle_text(m)
        except Exception as e:  # noqa: BLE001
            log.exception("update: %s", e)
            try:
                from aa.core import log_incident
                log_incident(con, f"бот: {type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001 — журнал инцидентов не должен ронять бота; сама ошибка уже записана выше
                pass
            telegram.send(tr("😕 Не получилось обработать это сообщение. Попробуйте ещё раз; если повторится, ошибка уже "
                    "записана в журнал. Главное: /menu"))
    return len(updates)


def serve_forever() -> None:
    load_env()
    log.info("бот запущен")
    commands.set_commands()
    while True:
        try:
            process_updates(timeout=50)
        except Exception as e:  # noqa: BLE001
            log.warning("polling: %s", e)
            time.sleep(10)


# Обработчики регистрируются при загрузке своих модулей (декораторы выше). Импорт в конце: им нужны
# command / callback / awaiting из этого модуля.
from aa.bot import ai_chat, awaits, commands  # noqa: E402

HANDLERS = (ai_chat, awaits, commands)
