"""Очередь в боте: карточки вакансий и ответов работодателей, меню очереди одним сообщением (листается
кнопками), черновик анкеты HR."""
from __future__ import annotations

import json
import logging
import os
import re
import threading


from aa import bot
from aa.core import EMAIL_RE, apply_route, db, kv_set, now_iso, set_status
from aa.i18n import N_, tr

log = logging.getLogger("aa.bot")

from aa.collectors.registry import TITLES as SOURCE_NAMES   # названия источников из реестра

def forms_howto() -> str:
    """Подсказка для форм в Chrome. AA_SSH в .env: ваша команда подключения к серверу (например ssh root@1.2.3.4)."""
    ssh = bot.esc(os.environ.get("AA_SSH") or tr("ssh [ваш сервер]"))
    return (tr("Чтобы заполнить формы, напишите Claude на компьютере (в приложении Claude, нужен Claude in Chrome):\n<code>Заполни формы autoapply. Инструкция: {p0} cat /opt/autoapply/app/prompts/chrome_forms.md</code>\nClaude заполнит формы во вкладках Chrome. Что сервер не отправил сам, отправляете вы.", p0=ssh))


def vacancy_card(row) -> tuple[str, list]:
    b = json.loads(row["brain"] or "{}")
    sal = b.get("salary_text") or ""
    lines = [
        f"<b>{bot.esc(b.get('title') or row['title'])}</b>",
        f"{bot.esc(b.get('company') or row['company'])} · {SOURCE_NAMES.get(row['source'], row['source'])} · score {row['score']}",
    ]
    if sal:
        lines.append(f"💰 {bot.esc(sal)}")
    lines.append(f"🧭 {bot.esc(b.get('reason'))}")
    if b.get("uncovered"):
        lines.append(tr("⚠️ не покрыто: {p0}", p0=bot.esc(', '.join(b['uncovered'][:4]))))
    if row["status_reason"] and row["status_reason"] != (b.get("reason") or "")[:300]:   # не повторять причину оценки
        lines.append(f"ℹ️ {bot.esc(row['status_reason'])}")
    contact = b.get("contact") or row["contact"]
    extra = json.loads(row["extra"] or "{}")
    route = apply_route(row)
    lines.append(f"🔗 {bot.esc(extra.get('post') or row['url'])}")
    if route == "dm":
        from aa.apply.tg_dm import recruiter_username
        user = recruiter_username(f"{row['contact'] or ''} {b.get('contact') or ''}", extra.get("channel", ""))
        lines.append(tr("✈️ Отклик: написать в Telegram @{p0}", p0=bot.esc(user)))
    elif route == "form":
        url = extra.get("apply_url") or row["url"]
        lines.append(tr("📝 Отклик: форма на сайте, в очереди для Chrome (/forms)"))
        if url != (extra.get("post") or row["url"]):
            lines.append(bot.esc(url))
        if extra.get("platform_apply"):
            lines.append(tr("🏢 Отклик только на {p0}: их правила запрещают автоматический отклик, откройте ссылку и отправьте сами, письмо ниже.", p0=bot.esc(extra['platform_apply'])))
        if extra.get("thin"):
            lines.append(tr("⚠️ Сайт не отдал описание боту: оценка только по названию, письмо общее. Проверьте вакансию по ссылке."))
    elif route == "hh":
        from aa.core import hh_link_id
        lines.append(tr("🤖 Отклик: бот сам откликнется на hh в рабочие часы (https://hh.ru/vacancy/{p0})", p0=hh_link_id(row)))
    elif route == "email":
        m = EMAIL_RE.search(f"{row['contact'] or ''} {b.get('contact') or ''}")
        lines.append(tr("📧 Отклик: письмо на {p0}", p0=bot.esc(m.group(0) if m else contact)))
    elif route == "none":
        lines.append(tr("❓ Способ отклика в посте не найден, откройте пост") + (tr(" (контакты: {p0})", p0=bot.esc(contact)) if contact else ""))
    lines.append(f"\n<pre>{bot.esc(row['letter'])}</pre>")
    rid = row["rowid"]
    if row["source"] == "hh":
        buttons = [[(tr("✅ Откликнуться"), f"v:send:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    else:
        buttons = [[(tr("✅ Отправил"), f"v:done:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    return "\n".join(lines), buttons


def chat_card(row) -> tuple[str, list]:
    text = (tr("💬 <b>Чат hh: {p0}</b>\n{p1}\n\nЧерновик ответа:\n<pre>{p2}</pre>", p0=bot.esc(row['vacancy']), p1=bot.esc(row['question'])[-1500:], p2=bot.esc(row['answer'])))
    key = f"{row['chat_id']}:{row['message_id']}"
    return text, [[(tr("✅ Отправить"), f"c:send:{key}"), (tr("✏️ Править"), f"c:edit:{key}"), ("⏭", f"c:skip:{key}")]]


# ------------------------------------------------------------------ меню очереди: одно сообщение, листается кнопками

# фильтр меню -> способы отклика (apply_route)
# подписи короткие: на телефоне в ряду из четырёх кнопок помещается около 8 знаков
MENU_FILTERS = {"a": (N_("Все"), None), "d": (N_("ЛС"), ("dm",)), "f": (N_("Формы"), ("form",)),
                "o": (N_("Иное"), ("email", "none"))}
MENU_TITLES = {"a": N_("все"), "d": N_("написать в личку"), "f": N_("формы на сайтах"),
               "o": N_("почта или способ не найден")}
FILTER_ROWS = (("a", "d", "f", "o"),)   # четыре кнопки: больше в ряд на телефоне не помещается


def _menu_title(flt: str) -> str:
    """Подпись вкладки очереди и чьи в ней вакансии, если профилей несколько."""
    from aa import profiles
    if len(set(profiles.names()) | {profiles.active()}) < 2:
        return tr(MENU_TITLES[flt])
    return tr("{p0} · профиль «{p1}»", p0=tr(MENU_TITLES[flt]), p1=bot.esc(profiles.active()))


def _chat_rows(con) -> list:
    """Ответы работодателей на hh, где что-то нужно от владельца: сначала «нужен ваш ответ», потом черновики."""
    from aa.profiles import mine
    cond, arg = mine(con)
    return con.execute(f"SELECT rowid,* FROM chat_replies WHERE status IN ('alerted','pending') AND {cond} "
                       "ORDER BY status='alerted' DESC, created_at DESC", arg).fetchall()


def _menu_items(con, flt: str) -> list:
    """Единая очередь активного профиля: ответы работодателей на hh (они срочнее) и вакансии.
    Элемент: ('c' | 'v', строка)."""
    chats = [("c", r) for r in _chat_rows(con)] if flt == "a" else []
    return chats + [("v", r) for r in _menu_rows(con, flt)]


def menu_chat_card(row) -> str:
    need = row["status"] == "alerted"
    q = row["question"] or ""
    lines = [tr("💬 <b>Ответ работодателя на hh</b> · {p0}", p0='нужен ваш ответ' if need else 'черновик на подтверждение'),
             f"<b>{bot.esc(row['vacancy'])}</b>", "", f"<i>{bot.esc(q[-900:].strip())}</i>", ""]
    links = list(dict.fromkeys(u.rstrip(".,)") for u in re.findall(r"https?://[^\s<>\"]+", q[-2500:])))
    tg = list(dict.fromkeys(re.findall(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{4,31}", q[-2500:])))
    if links:
        lines.append(tr("📝 Ссылки из сообщения: ") + " · ".join(bot.esc(u) for u in links[:4]))
    if tg:
        lines.append(tr("✈️ Telegram из сообщения: ") + ", ".join(tg[:3]))
    lines.append(tr("🔗 <a href=\"https://hh.ru/applicant/negotiations\">Открыть отклики на hh</a>"))
    if row["answer"]:
        head = tr("Заготовка ответа (бот считает, что отвечать лучше вам):") if need else tr("Черновик ответа:")
        lines.append(f"\n{head}\n<pre>{bot.esc(row['answer'])}</pre>")
    return "\n".join(lines)


def _menu_rows(con, flt: str) -> list:
    routes = MENU_FILTERS.get(flt, MENU_FILTERS["a"])[1]
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC, rowid").fetchall()
    return [r for r in rows if routes is None or apply_route(r) in routes]


def menu_view(flt: str = "a", pos: int = 0, header: str = "") -> tuple[str, list]:
    """Текст и кнопки меню: одна вакансия из очереди + листание, фильтр по источнику, действия."""
    con = db()
    flt = flt if flt in MENU_FILTERS else "a"
    rows = _menu_items(con, flt)
    filters = [[(f"{tr(MENU_FILTERS[k][0])} {len(_menu_items(con, k))}", f"m:go:{k}:0") for k in line] for line in FILTER_ROWS]
    if not rows:
        return (header + tr("📥 <b>Очередь</b> · {p0}: пусто.", p0=_menu_title(flt))).strip(), filters
    n = len(rows)
    pos = pos % n
    kind, row = rows[pos]
    nav = [("◀", f"m:go:{flt}:{pos - 1}"), (f"{pos + 1}/{n}", "noop"), ("▶", f"m:go:{flt}:{pos + 1}")]
    if kind == "c":   # ответ работодателя в чате hh
        text = tr("{p0}📥 <b>Очередь</b> · {p1} · {p2} из {p3}\n\n{p4}", p0=header, p1=_menu_title(flt), p2=pos + 1, p3=n, p4=menu_chat_card(row))
        tail = f"c{row['rowid']}:{flt}:{pos}"
        first = (tr("✅ Отправить"), f"m:send:{tail}") if row["answer"] else (tr("✍️ Черновик"), f"m:draft:{tail}")
        from aa.apply import hr_forms
        locked = hr_forms.blocked(con, row["rowid"])
        if locked:   # анкета закрыта входом в Google: черновик не сделать, сразу говорим, что делать
            text = (text + tr("\n\n🔒 <b>Анкета требует входа в Google</b>: бот её прочитать не может. Заполните в своём "
                              "браузере или через Claude in Chrome: {p0}", p0=bot.esc(locked)))[:4090]
        form = [[(tr("📝 Ответы на анкету"), f"m:form:{tail}")]] if hr_forms.form_url(row["question"]) and not locked else []
        return text[:4090], [nav, *form, [first, (tr("✏️ Править"), f"m:edit:{tail}")],
                             [(tr("👌 Сделал сам"), f"m:done:{tail}"), (tr("⏭ Убрать"), f"m:skip:{tail}")], *filters]
    body, _ = vacancy_card(row)
    text = tr("{p0}📥 <b>Очередь</b> · {p1} · {p2} из {p3}\n\n{p4}", p0=header, p1=_menu_title(flt), p2=pos + 1, p3=n, p4=body)
    if len(text) > 4000:  # письмо длинное: режем его, а не теги
        text = text[:3900].rsplit("<pre>", 1)[0] + tr("<i>письмо не поместилось, откройте /letter_%s</i>") % row["rowid"]
    tail = f"{row['rowid']}:{flt}:{pos}"
    buttons = [
        nav,
        [(tr("✅ Отправил"), f"m:done:{tail}"), (tr("✏️ Править"), f"m:edit:{tail}"), (tr("⏭ Убрать"), f"m:skip:{tail}")],
        *filters,
    ]
    route = apply_route(row)
    if route == "dm":  # есть рекрутёр: бот сам напишет ему с аккаунта владельца
        buttons.insert(1, [(tr("✈️ Написать рекрутёру"), f"m:dm:{tail}")])
    elif route == "email":  # в посте только почта: бот отправит письмо с резюме с ящика владельца
        from aa.apply import mail
        if mail.configured():
            buttons.insert(1, [(tr("📧 Отправить письмо"), f"m:mail:{tail}")])
    return text, buttons


def send_menu(header: str = "") -> int | None:
    text, buttons = menu_view("a", 0, header)
    return bot.send(text, buttons)


def _menu_chat_action(con, action: str, rid: str) -> str:
    """Кнопки под ответом работодателя в очереди. Возвращает подпись для всплывающего уведомления."""
    row = con.execute("SELECT rowid,* FROM chat_replies WHERE rowid=?", (rid,)).fetchone()
    if not row or row["status"] not in ("alerted", "pending"):
        return tr("уже разобрано")
    where = (row["chat_id"], row["message_id"])

    def mark(status: str) -> None:
        con.execute("UPDATE chat_replies SET status=? WHERE chat_id=? AND message_id=?", (status,) + where)
        con.commit()

    if action == "skip":
        mark("skipped")
        return tr("⏭ убрано")
    if action == "done":
        mark("done")
        return tr("👌 отмечено: ответили сами")
    if action == "edit":
        kv_set(con, "await_edit", f"c:{row['chat_id']}:{row['message_id']}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        from aa.scoring import brain
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        try:
            res = brain.answer_chats([{"chat_id": row["chat_id"], "message_id": row["message_id"], "is_bot": False,
                                       "vacancy": vac, "company": comp, "history": row["question"]}])
        except Exception as e:  # noqa: BLE001
            return tr("❌ черновик не получился: {p0}", p0=e)[:190]
        answer = ((res or [{}])[0].get("answer") or "").strip()
        if not answer:
            return tr("❌ черновик не получился")
        con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (answer,) + where)
        con.commit()
        return tr("✍️ черновик готов")
    if action == "send":
        if not row["answer"]:
            return tr("❌ нет текста ответа")
        from aa.apply import hh
        try:
            cid = row["chat_id"]
            hh.send_chat(hh.tool(), cid if str(cid).startswith("n") else int(cid), row["answer"])
        except Exception as e:  # noqa: BLE001
            return tr("❌ не отправилось: {p0}", p0=e)[:190]
        mark("sent")
        return tr("✅ ответ отправлен в чат hh")
    return ""


def form_view(rid: str, flt: str, pos: int, page: int = 0, fresh: bool = False) -> tuple[str, list]:
    """Черновик ответов на анкету от HR: страницы с вопросами и ответами. Отправляет форму владелец сам."""
    from aa.apply import hr_forms
    con = db()
    row = con.execute("SELECT rowid,* FROM chat_replies WHERE rowid=?", (rid,)).fetchone()
    back = [(tr("↩️ К сообщению работодателя"), f"m:go:{flt}:{pos}")]
    if not row:
        return tr("Чат не найден."), [back]
    d = hr_forms.draft(con, row, fresh)
    title = tr("📝 <b>Черновик анкеты</b> · {p0}", p0=bot.esc(row['vacancy']))
    if d.get("error"):
        return f"{title}\n\n❌ {bot.esc(d['error'])}" + (f"\n{bot.esc(d['url'])}" if d.get("url") else ""), [back]
    pgs = hr_forms.pages(d)
    page %= len(pgs)
    check = sum(1 for i in d["items"] if i["check"])
    head = tr("{p0}\nВопросов: {p1}, из них проверить: {p2} (помечены ⚠️)", p0=title, p1=len(d['items']), p2=check)
    if d.get("note") and page == 0:
        head += f"\n\n❗ {bot.esc(d['note'])}"
    foot = tr("\n\n🔗 {p0}\nФорму отправляете вы. Правка: кнопка ниже, затем сообщение вида «7: новый ответ».", p0=bot.esc(d['url']))
    tail = f"c{rid}:{flt}:{pos}"
    buttons = []
    if len(pgs) > 1:
        buttons.append([("◀", f"m:form:{tail}:{page - 1}"), (tr("стр. {p0}/{p1}", p0=page + 1, p1=len(pgs)), "noop"), ("▶", f"m:form:{tail}:{page + 1}")])
    buttons += [[(tr("✏️ Править ответ"), f"m:fedit:{tail}:{page}"), (tr("🔄 Заново"), f"m:fnew:{tail}")], back]
    return f"{head}\n\n{pgs[page]}{foot}", buttons


def _menu_edit(msg: dict, text: str, buttons: list) -> None:
    try:
        bot.api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


def _menu_callback(cb: dict, action: str, key: str) -> None:
    msg = cb.get("message") or {}
    con = db()
    note = ""
    parts = key.split(":")
    if action in ("form", "fedit", "fnew"):   # черновик анкеты от HR
        from aa.apply import hr_forms
        rid, flt, pos = parts[0][1:], parts[1], int(parts[2] or 0)
        page = int(parts[3]) if len(parts) > 3 and parts[3].lstrip("-").isdigit() else 0
        if action == "fedit":
            kv_set(con, "await_edit", f"f:{rid}")
            note = tr("✏️ Пришлите сообщение вида «7: новый ответ». Для вариантов: текст варианта, несколько через точку с запятой.")
        slow = action == "fnew" or (action == "form" and hr_forms.get(con, rid) is None)
        if slow:
            note = tr("📝 Читаю анкету и пишу ответы, это около минуты. Черновик появится в этом сообщении.")
        try:
            bot.api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=bool(note))
        except Exception as e:  # noqa: BLE001
            log.warning("menu answer: %s", e)
        if msg and slow:   # минута работы Claude: в фоне, чтобы бот отвечал на другие сообщения
            threading.Thread(target=lambda: _menu_edit(msg, *form_view(rid, flt, pos, page, fresh=action == "fnew")),
                             daemon=True).start()
        elif msg:
            _menu_edit(msg, *form_view(rid, flt, pos, page))
        return
    if action == "go":
        flt, pos = parts[0], int(parts[1] or 0)
    elif parts[0].startswith("c"):   # ответ работодателя в чате hh
        flt, pos = parts[1], int(parts[2] or 0)
        note = _menu_chat_action(con, action, parts[0][1:])
    else:
        rid, flt, pos = parts[0], parts[1], int(parts[2] or 0)
        row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rid,)).fetchone()
        if not row or row["status"] != "queued":
            note = tr("уже разобрано")
        elif action == "skip":
            set_status(con, row["id"], "skipped", "пропущено вручную")
            note = tr("⏭ пропущено")
        elif action == "done":
            set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
            note = tr("✅ отмечено как отправленное")
        elif action == "edit":
            kv_set(con, "await_edit", f"v:{rid}")
            note = tr("✏️ пришлите новый текст письма следующим сообщением")
        elif action == "dm":
            from aa.apply import tg_dm
            note = tg_dm.queue_dm(con, row)
            if note.startswith("✈️"):
                note += tr(". Сообщение уйдёт в рабочие часы (11-19 МСК), о доставке напишу.")
        elif action == "mail":
            from aa.apply import mail
            note = mail.queue(con, row)
            if note.startswith("📧"):
                note += tr(". Письмо с резюме уйдёт в течение 15 минут, об отправке напишу.")
    try:
        bot.api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=action in ("dm", "mail", "send"))
    except Exception as e:  # noqa: BLE001
        log.warning("menu answer: %s", e)
    if not msg:
        return
    text, buttons = menu_view(flt, pos)
    try:
        bot.api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


