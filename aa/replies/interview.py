"""Подготовка к собеседованию: когда приходит приглашение (hh или письмо), бот присылает справку.

ИИ с веб-поиском собирает: чем занимается компания, что требует вакансия и чем из facts.md на это ответить,
где пробелы и как о них говорить, вероятные вопросы и что спросить самому. Если в переписке есть дата и время
собеседования, бот напомнит утром в этот день и за час (watch каждые 15 минут, remind()).
Справка хранится в kv interview_prep:<id вакансии>; повторно не готовится, если не нажать «Обновить».
"""
from __future__ import annotations

import html
import json
import logging
from datetime import datetime, timedelta, timezone

from aa.core import db, kv_get, kv_set
from aa.i18n import tr
from aa import telegram
from aa import llm
from aa.scoring import brain

log = logging.getLogger("aa.replies.interview")
MSK = timezone(timedelta(hours=3))
PROMPT = """Кандидата пригласили на собеседование. Подготовь его. Профиль кандидата (только эти факты, ничего не выдумывай)
и данные вакансии ниже. Найди через веб-поиск, чем занимается компания (продукт, масштаб, новости за последний год).

Ответь только JSON:
{{"company": "<2-4 предложения о компании по найденному; если ничего не нашёл — так и напиши>",
  "fit": ["<требование вакансии> → <чем из опыта кандидата ответить, с цифрами из facts.md>", ...до 6],
  "gaps": ["<чего у кандидата нет по требованиям> → <как честно ответить, какой смежный опыт назвать>", ...до 4],
  "questions": ["<вероятный вопрос на собеседовании>", ...до 6],
  "ask": ["<что кандидату спросить у компании>", ...до 4],
  "when": "<дата и время собеседования из переписки в формате YYYY-MM-DD HH:MM по Москве, или пусто>"}}
Пиши по-русски, коротко.

===== Вакансия =====
{vacancy}

===== Переписка с работодателем =====
{chat}

===== Профиль =====
{profile}"""


def _vacancy(con, vid: str):
    return con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (vid,)).fetchone()


def _chat(con, row) -> str:
    parts = []
    for r in con.execute("SELECT question FROM chat_replies WHERE vacancy LIKE ? ORDER BY created_at DESC LIMIT 1",
                         (f"{row['title']}%",)):
        parts.append(r["question"] or "")
    try:
        for r in con.execute("SELECT subject, body FROM mail_replies WHERE vacancy_id=? ORDER BY created_at DESC LIMIT 3",
                             (row["id"],)):
            parts.append(f"Письмо «{r['subject']}»:\n{(r['body'] or '')[:1500]}")
    except Exception:  # noqa: BLE001 — таблицы почты нет
        pass
    return "\n\n".join(parts)[-5000:] or "(переписки нет)"


def prepare(vid: str, fresh: bool = False, notify: bool = True) -> dict | None:
    """Справка по вакансии vid (vacancies.id). Возвращает данные справки или None."""
    con = db()
    if not fresh:
        old = kv_get(con, f"interview_prep:{vid}", "")
        if old:
            return json.loads(old)
    row = _vacancy(con, vid)
    if not row:
        return None
    vac = json.dumps({"title": row["title"], "company": row["company"], "location": row["location"], "url": row["url"],
                      "description": (row["description"] or "")[:5000]}, ensure_ascii=False, indent=1)
    r = llm.run(PROMPT.format(vacancy=vac, chat=_chat(con, row), profile=brain.profile_text()), "interview",
                timeout=900, tools="WebSearch", check=False)
    try:
        data = llm.extract_json(r.text) if r.ok else None
    except Exception as e:  # noqa: BLE001
        log.warning("справка к собеседованию: ответ модели без JSON: %s", e)
        data = None
    if not isinstance(data, dict):
        log.warning("подготовка %s: %s", vid, r.error if not r.ok else "нет JSON")
        if notify:
            telegram.send(tr("😕 Не получилось подготовить справку к собеседованию: {p0}. Попробуйте ещё раз: /prep",
                        p0=html.escape(row["title"][:80])))
        return None
    kv_set(con, f"interview_prep:{vid}", json.dumps(data, ensure_ascii=False))
    _schedule(con, vid, data.get("when") or "", row)
    if notify:
        telegram.send(text(row, data), [[(tr("🔄 Обновить"), f"ip:new:{row['rowid']}")]])
    return data


def text(row, d: dict) -> str:
    e = html.escape
    out = [tr("🎯 <b>Подготовка к собеседованию</b>\n<b>{p0}</b> — {p1}", p0=e(row["title"]), p1=e(row["company"] or "")),
           "", tr("🏢 <b>Компания</b>"), e(d.get("company") or "")]
    for title, key in ((tr("✅ <b>Что сказать по требованиям</b>"), "fit"), (tr("⚠️ <b>Пробелы и как о них говорить</b>"), "gaps"),
                       (tr("❓ <b>Вероятные вопросы</b>"), "questions"), (tr("🙋 <b>Что спросить у компании</b>"), "ask")):
        items = [x for x in d.get(key) or [] if isinstance(x, str)]
        if items:
            out += ["", title] + [f"• {e(x)}" for x in items]
    if d.get("when"):
        out += ["", tr("📅 Собеседование: {p0} МСК. Напомню утром и за час.", p0=e(d["when"]))]
    return "\n".join(out)[:4000]


def _schedule(con, vid: str, when: str, row) -> None:
    try:
        at = datetime.strptime(when.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    except ValueError:
        return
    items = [x for x in json.loads(kv_get(con, "interview_reminders", "") or "[]") if x.get("vid") != vid]
    items.append({"vid": vid, "at": at.isoformat(), "title": row["title"], "company": row["company"] or "", "sent": []})
    kv_set(con, "interview_reminders", json.dumps(items, ensure_ascii=False))


def remind() -> None:
    """Из watch: напоминание в 09:00 МСК в день собеседования и за час до него."""
    con = db()
    items = json.loads(kv_get(con, "interview_reminders", "") or "[]")
    now, keep, changed = datetime.now(MSK), [], False
    for x in items:
        at = datetime.fromisoformat(x["at"])
        if now > at + timedelta(hours=2):
            changed = True
            continue   # прошло: убираем
        morning = at.replace(hour=9, minute=0)
        for kind, when in (("morning", morning), ("hour", at - timedelta(hours=1))):
            if kind not in x["sent"] and when <= now < at and not (kind == "morning" and at - now < timedelta(hours=1)):
                telegram.send(tr("⏰ <b>Собеседование {p0}</b> в {p1} МСК: {p2} — {p3}. Справка: /prep",
                            p0=tr("сегодня") if kind == "morning" else tr("через час"), p1=at.strftime("%H:%M"),
                            p2=html.escape(x["title"]), p3=html.escape(x["company"])))
                x["sent"].append(kind)
                changed = True
        keep.append(x)
    if changed:
        kv_set(con, "interview_reminders", json.dumps(keep, ensure_ascii=False))


def invited(con) -> list:
    """Вакансии с приглашением (hh или письмо), новые сверху."""
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE hh_state IN ('invitation','interview') "
                       "ORDER BY hh_state_at DESC LIMIT 20").fetchall()
    try:
        ids = [r["vacancy_id"] for r in con.execute(
            "SELECT DISTINCT vacancy_id FROM mail_replies WHERE kind='invite' AND vacancy_id!='' ORDER BY created_at DESC LIMIT 20")]
    except Exception as e:  # noqa: BLE001
        log.warning("приглашения из писем не прочитались: %s", e)
        ids = []
    seen = {r["id"] for r in rows}
    rows += [r for r in (_vacancy(con, i) for i in ids) if r and r["id"] not in seen]
    return rows
