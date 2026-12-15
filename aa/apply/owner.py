"""Вопросы владельцу из форм на сайтах: через бот, с запоминанием ответов в profile/answers.md.

Сервер заполняет форму, встречает вопрос без ответа в facts.md / answers.md (или капчу) и вызывает
`python scripts/ask_owner.py`. Бот присылает вопрос, владелец отвечает текстом (реплаем или сразу).
Ответ на вопрос (не на капчу) дописывается в answers.md и дальше используется без вопросов.
Ответ, пришедший позже ожидания (реплаем на вопрос), тоже сохраняется: форма дозаполнится в следующий раз.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

from aa.core import ROOT, db, kv_get, kv_set, set_status
from aa.i18n import tr
from aa import telegram

log = logging.getLogger("aa.apply.owner")

from aa.answers import ANSWERS  # noqa: E402,F401 — путь файла ответов (для старых вызовов)
SKIP_RE = re.compile(r"^\s*(пропусти\w*|skip|не отвеча\w*|не знаю)\s*\.?\s*$", re.I)


def remember(question: str, answer: str, scope: str = tr("везде")) -> None:
    """Ответ владельца в базу ответов (aa/answers.py): тот же по смыслу вопрос в той же области заменяется."""
    from aa import answers
    answers.add(question, answer, scope)


def ask(question: str, form: str = "", photo: bytes | None = None, save: bool = True,
        scope: str = tr("везде"), timeout: int = 540) -> str | None:
    """Спросить владельца и ждать ответ до timeout секунд. None: ответа нет (вопрос остаётся открытым,
    поздний ответ реплаем всё равно запишется). "SKIP": владелец сказал пропустить форму."""
    con = db()
    if save and open_question(con, question):   # тот же вопрос уже ждёт ответа: второй раз не спрашиваем
        return None
    head = tr("❓ <b>Вопрос из формы</b>{p0}\n\n", p0=': ' + telegram.esc(form) if form else '')
    tail = (tr("\n\n<i>Ответьте текстом (можно позже, реплаем). Запомню и больше не спрошу.</i>") if save
            else tr("\n\n<i>Ответьте текстом в течение нескольких минут.</i>"))
    body = head + telegram.esc(question) + tail
    mid = telegram.send_photo(photo, body, html_caption=True) if photo else telegram.send(body)
    if not mid:
        return None
    try:   # кнопки после отправки: в них номер самого сообщения
        telegram.api("editMessageReplyMarkup", chat_id=telegram.chat_id(), message_id=mid, reply_markup={"inline_keyboard": [[
            {"text": tr("⏭ Пропустить вакансию"), "callback_data": f"oq:skip:{mid}"},
            {"text": tr("🕓 Отвечу позже"), "callback_data": f"oq:later:{mid}"}]]})
    except Exception as e:  # noqa: BLE001
        log.warning("кнопки вопроса: %s", e)
    # AA_FORM_ID: вакансия формы (v<rowid>), её передаёт сервер в задачу Claude (aa/apply/webforms.run_form)
    kv_set(con, f"owner_q:{mid}", json.dumps({"q": question, "scope": scope, "save": save, "form": form,
                                              "form_id": os.environ.get("AA_FORM_ID", ""), "at": time.time()},
                                             ensure_ascii=False))
    kv_set(con, "owner_wait", str(mid))
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            time.sleep(3)
            ans = kv_get(db(), f"owner_a:{mid}", "")
            if ans:
                kv_set(db(), f"owner_a:{mid}", "")
                return None if ans == LATER else ans
    finally:
        if kv_get(db(), "owner_wait", "") == str(mid):
            kv_set(db(), "owner_wait", "")
    if not save:   # капча через несколько минут уже бесполезна
        kv_set(db(), f"owner_q:{mid}", "")
    return None


LATER = "\x00later"   # «Отвечу позже»: форма не ждёт, вопрос остаётся открытым для ответа реплаем
OPEN_DAYS = 7


def open_question(con, question: str) -> str:
    """Номер сообщения с тем же вопросом, который ещё ждёт ответа (за OPEN_DAYS дней), или пусто."""
    norm = " ".join(question.lower().split())
    for k, v in con.execute("SELECT k, v FROM kv WHERE k LIKE 'owner_q:%' AND v!=''").fetchall():
        try:
            q = json.loads(v)
        except ValueError:
            continue
        if q.get("save") and time.time() - q.get("at", 0) < OPEN_DAYS * 86400 and " ".join(q.get("q", "").lower().split()) == norm:
            return k.split(":", 1)[1]
    return ""


def button(con, mid: str, action: str) -> str:
    """Кнопки под вопросом: пропустить вакансию или ответить позже. Возвращает подпись для бота."""
    if not kv_get(con, f"owner_q:{mid}", ""):
        return tr("вопрос уже закрыт")
    if action == "skip":
        return take_reply(con, int(mid), "пропусти") or ""
    if action == "later":
        if kv_get(con, "owner_wait", "") == mid:
            kv_set(con, f"owner_a:{mid}", LATER)
        return tr("🕓 жду ответ реплаем, форма подождёт")
    return ""


def take_reply(con, reply_to: int | None, text: str) -> str | None:
    """Сообщение владельца в бот. Если это ответ на вопрос из формы, сохраняем и возвращаем подтверждение,
    иначе None (сообщение обрабатывается как обычно)."""
    if reply_to and kv_get(con, f"owner_done:{reply_to}", ""):
        return tr("✅ На этот вопрос ответ уже принят, форма продолжает без вас.")
    if reply_to and not kv_get(con, f"owner_q:{reply_to}", ""):
        # реплай на другое сообщение (отчёт, карточку): не приписывать его к открытому вопросу
        if kv_get(con, "owner_wait", "") and len(text) <= 60:
            return tr("Не понял, к какому вопросу это ответ. Ответьте реплаем на само сообщение «❓ Вопрос из формы».")
        return None
    mid = str(reply_to) if reply_to else kv_get(con, "owner_wait", "")
    raw = kv_get(con, f"owner_q:{mid}", "") if mid else ""
    if not raw:
        return None
    q = json.loads(raw)
    kv_set(con, f"owner_q:{mid}", "")
    kv_set(con, f"owner_done:{mid}", "1")   # реплай на закрытый вопрос: «ответ уже принят», а не в чат с ИИ
    waiting = kv_get(con, "owner_wait", "") == mid   # форма ещё ждёт ответа (иначе ответ поздний)
    if waiting:
        kv_set(con, "owner_wait", "")
    if SKIP_RE.match(text):
        kv_set(con, f"owner_a:{mid}", "SKIP")
        if q.get("form_id"):   # и поздний «пропусти» не теряется: вакансия снимается из очереди у своего профиля
            kv_set(con, f"form_skip:{q['form_id']}", "1")
            apply_form_skips(con)
        return tr("Ок, эту форму пропускаю.") if waiting else tr("Ок, форма уже закрылась без ответа; вакансию убираю из очереди.")
    kv_set(con, f"owner_a:{mid}", text)
    if q.get("save"):
        remember(q["q"], text, q.get("scope") or tr("везде"))
        return tr("✅ Записал в answers.md, дальше отвечу сам.")
    return tr("Принял.")


def apply_form_skips(con) -> int:
    """Вакансии, по которым владелец ответил «пропусти» на вопрос формы: снять из очереди (у активного профиля; у
    остальных — когда до них дойдёт очередь форм или Chrome). Возвращает, сколько снято."""
    n = 0
    for r in con.execute("SELECT k FROM kv WHERE k LIKE 'form_skip:v%' AND v='1'").fetchall():
        rowid = r[0].split(":v", 1)[1]
        row = con.execute("SELECT id, status FROM vacancies WHERE rowid=?", (rowid,)).fetchone()
        if row and row["status"] == "queued":
            set_status(con, row["id"], "skipped", "владелец: пропустить форму")
            kv_set(con, r[0], "")
            n += 1
        elif not row:
            kv_set(con, r[0], "")
    return n
