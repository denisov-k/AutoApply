"""Вопросы владельцу из форм на сайтах: через бот, с запоминанием ответов в profile/answers.md.

Сервер заполняет форму, встречает вопрос без ответа в facts.md / answers.md (или капчу) и вызывает
`python scripts/ask_owner.py`. Бот присылает вопрос, владелец отвечает текстом (реплаем или сразу).
Ответ на вопрос (не на капчу) дописывается в answers.md и дальше используется без вопросов.
Ответ, пришедший позже ожидания (реплаем на вопрос), тоже сохраняется: форма дозаполнится в следующий раз.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date

from aa.core import ROOT, db, kv_get, kv_set, set_status
from aa.i18n import tr
from aa import telegram

ANSWERS = ROOT / "profile" / "answers.md"
SKIP_RE = re.compile(r"^\s*(пропусти\w*|skip|не отвеча\w*|не знаю)\s*\.?\s*$", re.I)
HEADER = ("# Ответы на вопросы из форм\n\nClaude берёт ответ отсюда, если вопрос в форме тот же по смыслу. В квадратных скобках область:\n[везде], страна ([США], [Германия]) или тип вакансии. Ответ действует только в своей области.\nФайл можно править руками.\n\n")


def remember(question: str, answer: str, scope: str = tr("везде")) -> None:
    if not ANSWERS.exists():
        ANSWERS.write_text(HEADER, encoding="utf-8")
    q = " ".join(question.split())
    a = " ".join(answer.split())
    head = f"- [{scope or tr("везде")}] {q} → "
    line = f"{head}{a} ({date.today().isoformat()})\n"
    lines = ANSWERS.read_text(encoding="utf-8").splitlines(keepends=True)
    same = [i for i, ln in enumerate(lines) if ln.lower().startswith(head.lower())]
    if any(lines[i][len(head):].rsplit(" (", 1)[0].strip() == a for i in same):
        return   # тот же ответ уже записан: формы спрашивают одно и то же много раз
    if same:     # тот же вопрос в той же области с новым ответом: заменить старый
        lines[same[0]] = line
        lines = [ln for i, ln in enumerate(lines) if i not in same[1:]]
        ANSWERS.write_text("".join(lines), encoding="utf-8")
        return
    with ANSWERS.open("a", encoding="utf-8") as f:
        f.write(line)


def ask(question: str, form: str = "", photo: bytes | None = None, save: bool = True,
        scope: str = tr("везде"), timeout: int = 540) -> str | None:
    """Спросить владельца и ждать ответ до timeout секунд. None: ответа нет (вопрос остаётся открытым,
    поздний ответ реплаем всё равно запишется). "SKIP": владелец сказал пропустить форму."""
    head = tr("❓ <b>Вопрос из формы</b>{p0}\n\n", p0=': ' + telegram.esc(form) if form else '')
    tail = (tr("\n\n<i>Ответьте текстом. Запомню и больше не спрошу. «пропусти»: пропустить эту форму.</i>") if save
            else tr("\n\n<i>Ответьте текстом в течение нескольких минут. «пропусти»: пропустить форму.</i>"))
    body = head + telegram.esc(question) + tail
    mid = telegram.send_photo(photo, body, html_caption=True) if photo else telegram.send(body)
    if not mid:
        return None
    con = db()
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
                return ans
    finally:
        if kv_get(db(), "owner_wait", "") == str(mid):
            kv_set(db(), "owner_wait", "")
    if not save:   # капча через несколько минут уже бесполезна
        kv_set(db(), f"owner_q:{mid}", "")
    return None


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
