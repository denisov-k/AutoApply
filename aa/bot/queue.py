"""Очередь в боте: карточки вакансий и ответов работодателей, меню очереди одним сообщением (листается
кнопками), черновик анкеты HR."""
from __future__ import annotations

import logging
import re
import threading


from aa.core import db, now_iso, set_status
from aa.apply.route import apply_route
from aa.i18n import N_, tr
log = logging.getLogger("aa.bot")

from aa import telegram
from aa.apply.cards import vacancy_card
from aa import profiles
from aa.apply import hr_forms
from aa.apply import mail
from aa.scoring import brain
from aa import hh
from aa.apply import tg_dm
from aa import vacancies
from aa.replies import hh_chats


MENU_FILTERS = {"a": (N_("Все"), None), "d": (N_("ЛС"), ("dm",)), "f": (N_("Формы"), ("form",)),
                "o": (N_("Иное"), ("email", "none"))}
MENU_TITLES = {"a": N_("все"), "d": N_("написать в личку"), "f": N_("формы на сайтах"),
               "o": N_("почта или способ не найден")}
FILTER_ROWS = (("a", "d", "f", "o"),)   # четыре кнопки: больше в ряд на телефоне не помещается


def _menu_title(flt: str) -> str:
    """Подпись вкладки очереди и чьи в ней вакансии, если профилей несколько."""
    if len(set(profiles.names()) | {profiles.active()}) < 2:
        return tr(MENU_TITLES[flt])
    return tr("{p0} · профиль «{p1}»", p0=tr(MENU_TITLES[flt]), p1=telegram.esc(profiles.active()))


def _chat_rows(con) -> list:
    """Ответы работодателей на hh, где что-то нужно от владельца: сначала «нужен ваш ответ», потом черновики."""
    return hh_chats.chats_waiting(con)


# Массовая рассылка в чате hh: «свяжитесь с HR в Телеграме, мест мало» — не вопрос по отклику, в конец очереди
MASS_RE = re.compile(r"количество мест ограничено|не упустите|свяжитесь.{0,60}(телеграм|telegram|whatsapp|вотсап)|"
                     r"напишите.{0,40}(в телеграм|в telegram|в whatsapp)|поддержка на данном сервисе не осуществляется", re.I)


def is_mass(row) -> bool:
    return bool(MASS_RE.search((row["question"] or "")[-2500:]))


def menu_items(con, flt: str) -> list:
    """Единая очередь активного профиля по срочности: ответы работодателей на hh, вакансии (личка, почта, формы),
    в конце — массовые рассылки из чатов hh. Формы, которые сервер отправит сам, сюда не входят.
    Элемент: ('c' | 'v', строка)."""
    chats = _chat_rows(con) if flt == "a" else []
    order = {"dm": 0, "email": 1, "form": 2, "none": 3}
    rows = sorted(_menu_rows(con, flt), key=lambda r: order.get(apply_route(r), 4))   # внутри вида — по оценке
    return ([("c", r) for r in chats if not is_mass(r)] + [("v", r) for r in rows]
            + [("c", r) for r in chats if is_mass(r)])


def menu_chat_card(row) -> str:
    need = row["status"] == "alerted"
    q = row["question"] or ""
    state = tr("похоже на массовую рассылку") if is_mass(row) else tr("нужен ваш ответ") if need else tr("черновик на подтверждение")
    lines = [tr("💬 <b>Ответ работодателя на hh</b> · {p0}", p0=state),
             f"<b>{telegram.esc(row['vacancy'])}</b>", "", f"<i>{telegram.esc(q[-900:].strip())}</i>", ""]
    links = list(dict.fromkeys(u.rstrip(".,)") for u in re.findall(r"https?://[^\s<>\"]+", q[-2500:])))
    tg = list(dict.fromkeys(re.findall(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{4,31}", q[-2500:])))
    if links:
        lines.append(tr("📝 Ссылки из сообщения: ") + " · ".join(telegram.esc(u) for u in links[:4]))
    if tg:
        lines.append(tr("✈️ Telegram из сообщения: ") + ", ".join(tg[:3]))
    due = hh_chats.deadline(q[-1500:])
    if due:
        lines.append(tr("⏰ <b>Срок от работодателя: {p0}</b>", p0=due.strftime("%d.%m")))
    lines.append(tr("🔗 <a href=\"https://hh.ru/applicant/negotiations\">Открыть отклики на hh</a>"))
    if row["answer"]:
        head = tr("Заготовка ответа (бот считает, что отвечать лучше вам):") if need else tr("Черновик ответа:")
        lines.append(f"\n{head}\n<pre>{telegram.esc(row['answer'])}</pre>")
    return "\n".join(lines)


def _menu_rows(con, flt: str) -> list:
    routes = MENU_FILTERS.get(flt, MENU_FILTERS["a"])[1]
    rows = vacancies.owner_queue(con)
    return [r for r in rows if routes is None or apply_route(r) in routes]


def menu_view(flt: str = "a", pos: int = 0, header: str = "") -> tuple[str, list]:
    """Текст и кнопки меню: одна вакансия из очереди + листание, фильтр по источнику, действия."""
    con = db()
    flt = flt if flt in MENU_FILTERS else "a"
    rows = menu_items(con, flt)
    filters = [[(f"{tr(MENU_FILTERS[k][0])} {len(menu_items(con, k))}", f"m:go:{k}:0") for k in line] for line in FILTER_ROWS]
    auto = len(vacancies.server_queue(con)) if flt in ("a", "f") else 0
    if auto:   # формы, которые сервер ещё пробует отправить сам: не задача владельца, только счёт
        header += tr("🤖 Сервер отправит сам: форм {p0}\n", p0=auto)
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
        locked = hr_forms.blocked(con, row["rowid"])
        if locked:   # анкета закрыта входом в Google: черновик не сделать, сразу говорим, что делать
            text = (text + tr("\n\n🔒 <b>Анкета требует входа в Google</b>: бот её прочитать не может. Заполните в своём "
                              "браузере или через Claude in Chrome: {p0}", p0=telegram.esc(locked)))[:4090]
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
        if mail.configured():
            buttons.insert(1, [(tr("📧 Отправить письмо"), f"m:mail:{tail}")])
    return text, buttons


def send_menu(header: str = "") -> int | None:
    text, buttons = menu_view("a", 0, header)
    return telegram.send(text, buttons)


def _menu_chat_action(con, action: str, rid: str) -> str:
    """Кнопки под ответом работодателя в очереди. Возвращает подпись для всплывающего уведомления."""
    row = hh_chats.chat_by_rowid(con, rid)
    if not row or row["status"] not in ("alerted", "pending"):
        return tr("уже разобрано")
    where = (row["chat_id"], row["message_id"])

    def mark(status: str) -> None:
        hh_chats.chat_update(con, *where, status=status)

    if action == "skip":
        mark("skipped")
        return tr("⏭ убрано")
    if action == "done":
        mark("done")
        return tr("👌 отмечено: ответили сами")
    if action == "edit":
        telegram.expect(con, f"c:{row['chat_id']}:{row['message_id']}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        try:
            res = brain.answer_chats([{"chat_id": row["chat_id"], "message_id": row["message_id"], "is_bot": False,
                                       "vacancy": vac, "company": comp, "history": row["question"]}])
        except Exception as e:  # noqa: BLE001 — ошибка уходит владельцу во всплывающем уведомлении
            return tr("❌ черновик не получился: {p0}", p0=e)[:190]
        answer = ((res or [{}])[0].get("answer") or "").strip()
        if not answer:
            return tr("❌ черновик не получился")
        hh_chats.chat_update(con, *where, answer=answer)
        return tr("✍️ черновик готов")
    if action == "send":
        if not row["answer"]:
            return tr("❌ нет текста ответа")
        try:
            cid = row["chat_id"]
            hh.send_chat(hh.tool(), cid if str(cid).startswith("n") else int(cid), row["answer"])
        except Exception as e:  # noqa: BLE001 — ошибка уходит владельцу во всплывающем уведомлении
            return tr("❌ не отправилось: {p0}", p0=e)[:190]
        mark("sent")
        return tr("✅ ответ отправлен в чат hh")
    return ""


def form_view(rid: str, flt: str, pos: int, page: int = 0, fresh: bool = False) -> tuple[str, list]:
    """Черновик ответов на анкету от HR: страницы с вопросами и ответами. Отправляет форму владелец сам."""
    con = db()
    row = hh_chats.chat_by_rowid(con, rid)
    back = [(tr("↩️ К сообщению работодателя"), f"m:go:{flt}:{pos}")]
    if not row:
        return tr("Чат не найден."), [back]
    d = hr_forms.draft(con, row, fresh)
    title = tr("📝 <b>Черновик анкеты</b> · {p0}", p0=telegram.esc(row['vacancy']))
    if d.get("error"):
        return f"{title}\n\n❌ {telegram.esc(d['error'])}" + (f"\n{telegram.esc(d['url'])}" if d.get("url") else ""), [back]
    pgs = hr_forms.pages(d)
    page %= len(pgs)
    check = sum(1 for i in d["items"] if i["check"])
    head = tr("{p0}\nВопросов: {p1}, из них проверить: {p2} (помечены ⚠️)", p0=title, p1=len(d['items']), p2=check)
    if d.get("note") and page == 0:
        head += f"\n\n❗ {telegram.esc(d['note'])}"
    foot = tr("\n\n🔗 {p0}\nФорму отправляете вы. Правка: кнопка ниже, затем сообщение вида «7: новый ответ».", p0=telegram.esc(d['url']))
    tail = f"c{rid}:{flt}:{pos}"
    buttons = []
    if len(pgs) > 1:
        buttons.append([("◀", f"m:form:{tail}:{page - 1}"), (tr("стр. {p0}/{p1}", p0=page + 1, p1=len(pgs)), "noop"), ("▶", f"m:form:{tail}:{page + 1}")])
    buttons += [[(tr("✏️ Править ответ"), f"m:fedit:{tail}:{page}"), (tr("🔄 Заново"), f"m:fnew:{tail}")], back]
    return f"{head}\n\n{pgs[page]}{foot}", buttons


def menu_edit(msg: dict, text: str, buttons: list) -> None:
    try:
        telegram.api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


def menu_callback(cb: dict, action: str, key: str) -> None:
    msg = cb.get("message") or {}
    con = db()
    note = ""
    parts = key.split(":")
    if action in ("form", "fedit", "fnew"):   # черновик анкеты от HR
        rid, flt, pos = parts[0][1:], parts[1], int(parts[2] or 0)
        page = int(parts[3]) if len(parts) > 3 and parts[3].lstrip("-").isdigit() else 0
        if action == "fedit":
            telegram.expect(con, f"f:{rid}")
            note = tr("✏️ Пришлите сообщение вида «7: новый ответ». Для вариантов: текст варианта, несколько через точку с запятой.")
        slow = action == "fnew" or (action == "form" and hr_forms.get(con, rid) is None)
        if slow:
            note = tr("📝 Читаю анкету и пишу ответы, это около минуты. Черновик появится в этом сообщении.")
        try:
            telegram.api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=bool(note))
        except Exception as e:  # noqa: BLE001
            log.warning("menu answer: %s", e)
        if msg and slow:   # минута работы Claude: в фоне, чтобы бот отвечал на другие сообщения
            threading.Thread(target=lambda: menu_edit(msg, *form_view(rid, flt, pos, page, fresh=action == "fnew")),
                             daemon=True).start()
        elif msg:
            menu_edit(msg, *form_view(rid, flt, pos, page))
        return
    if action == "go":
        flt, pos = parts[0], int(parts[1] or 0)
    elif parts[0].startswith("c"):   # ответ работодателя в чате hh
        flt, pos = parts[1], int(parts[2] or 0)
        note = _menu_chat_action(con, action, parts[0][1:])
    else:
        rid, flt, pos = parts[0], parts[1], int(parts[2] or 0)
        row = vacancies.get(con, rid)
        if not row or row["status"] != "queued":
            note = tr("уже разобрано")
        elif action == "skip":
            set_status(con, row["id"], "skipped", "пропущено вручную")
            note = tr("⏭ пропущено")
        elif action == "done":
            set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
            note = tr("✅ отмечено как отправленное")
        elif action == "edit":
            telegram.expect(con, f"v:{rid}")
            note = tr("✏️ пришлите новый текст письма следующим сообщением")
        elif action == "dm":
            note = tg_dm.queue_dm(con, row)
            if note.startswith("✈️"):
                note += tr(". Сообщение уйдёт в рабочие часы (11-19 МСК), о доставке напишу.")
        elif action == "mail":
            note = mail.queue(con, row)
            if note.startswith("📧"):
                note += tr(". Письмо с резюме уйдёт в течение 15 минут, об отправке напишу.")
    try:
        telegram.api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=action in ("dm", "mail", "send"))
    except Exception as e:  # noqa: BLE001
        log.warning("menu answer: %s", e)
    if not msg:
        return
    text, buttons = menu_view(flt, pos)
    try:
        telegram.api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


