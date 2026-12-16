"""Переписки и статусы откликов на hh: ответы работодателей (черновик, ответ сам или владельцу), анкеты по ссылкам, статусы откликов (приглашение, отказ)."""
from __future__ import annotations

import logging
import re
import time
from aa.scoring import brain
from aa.core import db, in_work_hours, load_config, now_iso
from aa.apply.formqueue import queue_form
from aa.i18n import tr
from aa import telegram
from aa.apply import cards as bot_cards
from aa import hh
from aa.vacancies import chat_profile
from aa.core import kv_get, kv_set
from aa import profiles
log = logging.getLogger("aa.hh")


def chats(stats: dict, errors: list[str], hh_tool, dry: bool, cfg: dict | None = None) -> None:
    if hh_tool is None:
        return
    con = db()
    try:
        pending = hh.pending_chats(hh_tool)
    except Exception as e:  # noqa: BLE001
        errors.append(f"чаты hh: {type(e).__name__}: {str(e)[:200]}")
        # 23.11: этот шаг молча падал с 11.11 две недели. Теперь громкий алерт в бот, не чаще раза в 6 часов.
        if time.time() - float(kv_get(con, "chats_fail_alert", "0") or 0) > 6 * 3600:
            kv_set(con, "chats_fail_alert", str(time.time()))
            telegram.send(tr("🚨 <b>Автоответы HR на hh не работают</b>: ") + telegram.esc(str(e)[:300])
                     + tr(". Переписки копятся без ответа, напишите Claude в бот или в терминал."))
        return
    fresh = [c for c in pending if not con.execute(
        "SELECT 1 FROM chat_replies WHERE chat_id=? AND message_id=?", (c["chat_id"], c["message_id"])).fetchone()]
    stats["chats_new"] = len(fresh)
    if not fresh:
        return

    def save(c: dict, answer: str, status: str) -> None:
        # новое сообщение в той же переписке: прежняя карточка без ответа устарела, в очереди остаётся одна
        con.execute("UPDATE chat_replies SET status='superseded' WHERE chat_id=? AND message_id!=? AND "
                    "status IN ('alerted','pending')", (c["chat_id"], c["message_id"]))
        con.execute("INSERT OR REPLACE INTO chat_replies VALUES(?,?,?,?,?,?,?,NULL,?)",
                    (c["chat_id"], c["message_id"], f"{c['vacancy']} — {c['company']}", c["history"], answer, status, now_iso(),
                     chat_profile(con, c["vacancy"], c["company"])))
        con.commit()

    # Отвечаем сами и живым HR, и HR-ботам: владельцу уведомление, что ответили.
    # Человеку передаём только оффер, документы, большое тестовое (needs_human). Пишем только в рабочие часы.
    cfg = cfg or load_config()
    todo = fresh if in_work_hours(cfg, "chat_hours_msk") else []
    form_chats: list[dict] = []   # чаты со ссылкой на анкету: черновик ответов готовим заранее
    stats["chats_human"] = len([c for c in fresh if not c["is_bot"]])
    if not todo:
        return
    try:
        answers = {a.get("chat_id"): a for a in brain.answer_chats(todo)}
    except Exception as e:  # noqa: BLE001
        errors.append(f"ИИ-ответы в чатах: {e}")
        return
    auto = 0
    auto_reply = bool(cfg.get("chats", {}).get("auto_reply", True))
    for c in todo:
        a = answers.get(c["chat_id"]) or {}
        answer = (a.get("answer") or "").strip()
        if a.get("reject") and not a.get("needs_human"):
            save(c, "", "rejected")     # отказ или вакансия закрыта: в очередь не кладём, не отвечаем
            stats["chats_rejected"] = stats.get("chats_rejected", 0) + 1
            continue
        if a.get("form_url"):
            queue_form(a["form_url"], f"{c['vacancy']} — {c['company']}")
            form_chats.append(c)
        if bool(a.get("needs_human")) or dry:
            save(c, answer, "alerted")
            alert_chat(hh_tool, c, tr("🙋 <b>Нужен ваш ответ</b>: {p0}", p0=telegram.esc(a.get('why') or '')))
            continue
        if not answer:
            save(c, "", "noreply")      # автоответ «изучим резюме» и т.п.
            continue
        if c.get("is_bot") and len(answer) > 40:
            # анкета работодателя принимает только короткий ответ: длинный она не поймёт и спросит снова
            save(c, answer, "alerted")
            alert_chat(hh_tool, c, tr("🙋 <b>Анкета работодателя ждёт короткий ответ</b> («Да», «Нет», вариант): ответьте "
                                      "кнопками в приложении hh или пришлите короткий ответ через «Править»."))
            continue
        if not auto_reply:
            # [chats] auto_reply = false: черновик владельцу на подтверждение, сами не отправляем
            save(c, answer, "pending")
            row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?",
                              (c["chat_id"], c["message_id"])).fetchone()
            body, buttons = bot_cards.chat_card(row)
            telegram.send(tr("✋ <b>Ответ HR на подтверждение</b> · {p0}\n", p0=telegram.esc(c['company'])) + body, buttons)
            stats["chats_pending"] = stats.get("chats_pending", 0) + 1
            continue
        try:
            hh.send_chat(hh_tool, c["chat_id"], answer)
            save(c, answer, "sent")
            auto += 1
            if not c["is_bot"]:
                last = c["history"].rsplit("\n", 1)[-1][-600:]
                telegram.send(tr("🤖 <b>Ответил HR</b>: {p0} — {p1}\n\n<i>{p2}</i>\n\n➡️ {p3}", p0=telegram.esc(c['vacancy']), p1=telegram.esc(c['company']), p2=telegram.esc(last), p3=telegram.esc(answer[:900])))
        except Exception as e:  # noqa: BLE001
            if "no_invitation" in str(e) or "not_allowed" in str(e):
                save(c, answer, "noreply")   # после отказа hh не даёт писать: молча пропускаем
                continue
            save(c, answer, "alerted")
            errors.append(f"отправка в чат {c['chat_id']}: {e}")
    stats["chats_auto"] = auto
    for c in form_chats:   # черновик ответов на анкету заранее, чтобы кнопка в очереди открывала его сразу
        row = con.execute("SELECT rowid,* FROM chat_replies WHERE chat_id=? AND message_id=?",
                          (c["chat_id"], c["message_id"])).fetchone()
        if row:
            try:
                from aa.apply import hr_forms
                d = hr_forms.draft(con, row)
                stats["forms_drafted"] = stats.get("forms_drafted", 0) + (0 if d.get("error") else 1)
            except Exception as e:  # noqa: BLE001
                log.warning("черновик анкеты %s: %s", c["chat_id"], e)


def alert_chat(hh_tool, c: dict, head: str) -> None:
    link = hh.chat_link(hh_tool, c["chat_id"])
    last = c["history"].rsplit("\n", 1)[-1] if c["history"] else ""
    text = (tr("{p0}\n<b>{p1}</b> — {p2}\n\n<i>{p3}</i>\n\n💬 <a href=\"{p4}\">Открыть чат</a> · <a href=\"https://hh.ru/applicant/negotiations\">Все отклики</a>", p0=head, p1=telegram.esc(c['vacancy']), p2=telegram.esc(c['company']), p3=telegram.esc(last[-1200:]), p4=telegram.esc(link)))
    key = f"{c['chat_id']}:{c['message_id']}"
    telegram.send(text, [[(tr("✍️ Черновик ответа"), f"c:draft:{key}"), (tr("👌 Отвечу сам"), f"c:skip:{key}")]])


def track(stats: dict, errors: list[str], hh_tool) -> None:
    if hh_tool is None:
        return
    con = db()
    changed = {"invitation": 0, "discard": 0}
    prep: list[str] = []   # новые приглашения: справка к собеседованию (aa/replies/interview.py)
    try:
        for n in hh.negotiations(hh_tool):
            vid = f"hh:{(n.get('vacancy') or {}).get('id')}"
            state = (n.get("state") or {}).get("id", "")
            row = con.execute("SELECT hh_state FROM vacancies WHERE id=?", (vid,)).fetchone()
            if row is None or row["hh_state"] == state:
                continue
            con.execute("UPDATE vacancies SET hh_state=?, hh_state_at=? WHERE id=?", (state, n.get("updated_at") or now_iso(), vid))
            invited = ("invitation", "interview")   # hh отдаёт то одно, то другое для одного и того же приглашения
            if state in invited and row["hh_state"] in invited:
                continue
            key = "invitation" if state in invited else state
            if key in changed:
                changed[key] += 1
            if state in invited:
                v = n.get("vacancy") or {}
                prep.append(vid)
                telegram.send(tr("🎉 <b>Приглашение на собеседование!</b>\n<b>{p0}</b> — {p1}\n\n🔗 <a href=\"{p2}\">Вакансия</a> · <a href=\"https://hh.ru/applicant/negotiations\">Отклики и чат</a>", p0=telegram.esc(v.get('name')), p1=telegram.esc((v.get('employer') or {}).get('name')), p2=telegram.esc(v.get('alternate_url'))))
        con.commit()
    except Exception as e:  # noqa: BLE001
        errors.append(f"статусы hh: {e}")
    for vid in prep:
        try:
            from aa.replies import interview
            interview.prepare(vid)
        except Exception as e:  # noqa: BLE001
            errors.append(f"подготовка к собеседованию: {e}")
    stats["hh_new_invitations"] = changed["invitation"]
    stats["hh_new_discards"] = changed["discard"]


# ---------------------------------------------------------------- переписки для бота и очереди

def chat_get(con, chat_id, message_id):
    return con.execute("SELECT rowid,* FROM chat_replies WHERE chat_id=? AND message_id=?", (chat_id, message_id)).fetchone()


def chat_by_rowid(con, rowid):
    return con.execute("SELECT rowid,* FROM chat_replies WHERE rowid=?", (rowid,)).fetchone()


def chat_update(con, chat_id, message_id, status: str | None = None, answer: str | None = None) -> None:
    """Статус переписки (alerted, pending, sent, skipped) и/или черновик ответа."""
    sets, args = [], []
    if status is not None:
        sets.append("status=?")
        args.append(status)
    if answer is not None:
        sets.append("answer=?")
        args.append(answer)
    con.execute(f"UPDATE chat_replies SET {', '.join(sets)} WHERE chat_id=? AND message_id=?", (*args, chat_id, message_id))
    con.commit()


MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
DEADLINE_RE = re.compile(r"(?:срок\w*|до|не позднее|deadline|until|by)\D{0,25}?(\d{1,2})(?:[./](\d{1,2})|\s+([а-яё]+))", re.I)


def deadline(text: str, today=None):
    """Срок из сообщения работодателя («срок заполнения — 15 декабря», «до 20.12»): дата или None."""
    from datetime import date
    today = today or date.today()
    for m in DEADLINE_RE.finditer(text or ""):
        day = int(m.group(1))
        if m.group(2):
            month = int(m.group(2))
        else:
            word = m.group(3).lower()
            month = next((i + 1 for i, p in enumerate(MONTHS) if word.startswith(p) and (p != "ма" or word.startswith(("мая", "май")))), 0)
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        try:
            d = date(today.year, month, day)
        except ValueError:
            continue
        if (today - d).days > 180:   # «до 10 января», сказанное в декабре
            d = d.replace(year=today.year + 1)
        return d
    return None


def chats_waiting(con) -> list:
    """Переписки активного профиля, где что-то нужно от владельца: сначала «нужен ваш ответ», потом черновики."""
    cond, arg = profiles.mine(con)
    return con.execute(f"SELECT rowid,* FROM chat_replies WHERE status IN ('alerted','pending') AND {cond} "
                       "ORDER BY status='alerted' DESC, created_at DESC", arg).fetchall()
