"""Команды, кнопки и ответы владельца в боте: маршрутизация (@command, @callback, awaiting), главное меню,
режимы, язык, разговор с ИИ, цикл getUpdates (process_updates, serve_forever)."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time


from aa.core import ROOT, db, kv_get, kv_set, load_config, load_env, now_iso, set_env, set_status
from aa.i18n import N_, tr

from aa.bot.cards import chat_card, forms_howto, vacancy_card
from aa.bot.queue import _menu_callback, _menu_edit, _menu_items, menu_view, send_menu
from aa import telegram

log = logging.getLogger("aa.bot")

# ------------------------------------------------------------------ маршрутизация: команды, ожидания ответа, кнопки
#
# COMMANDS: префикс команды -> обработчик (m, text, con). Порядок важен: длинные префиксы раньше (/profiles до /profile).
# AWAITS: вид ожидания ответа (первая часть kv await_edit «вид:ключ») -> Await(обработчик(m, key, text, con), ...).
# CALLBACKS: вид кнопки (первая часть callback_data «вид:действие:ключ») -> обработчик(cb, action, key, con) -> заметка.
# Новая команда, анкета или кнопка: функция и одна запись в таблице, без правки handle_text/handle_callback.

from dataclasses import dataclass
from typing import Callable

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


# ------------------------------------------------------------------ кнопки

@callback("m")
def _cb_menu(cb, action, key, con):
    _menu_callback(cb, action, key)
    return None   # меню отвечает само


@callback("v")
def _cb_vacancy(cb, action, key, con):
    row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        set_status(con, row["id"], "skipped", "пропущено вручную")
        return tr("⏭ пропущено")
    if action == "done":
        set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
        return tr("✅ отмечено как отправленное")
    if action == "edit":
        kv_set(con, "await_edit", f"v:{key}")
        return tr("✏️ пришлите новый текст письма следующим сообщением")
    if action == "send":
        from aa.apply import hh
        t = hh.tool()
        resumes = hh.resume_map(t, load_config())
        res = hh.apply(t, row["id"].split(":", 1)[1], resumes.get(row["resume_variant"] or "B"), row["letter"] or "")
        if res == "ok":
            set_status(con, row["id"], "applied", "отклик по кнопке", applied_at=now_iso())
            return tr("✅ отклик отправлен")
        return tr("🧪 у вакансии тест — откликнитесь по ссылке вручную") if res == "test" else f"❌ {res}"
    return ""


@callback("w")
def _cb_wizard(cb, action, key, con):   # мастер настройки, анкеты, профили (aa/bot/setup_wizard.py)
    from aa.bot import setup_wizard
    return setup_wizard.on_button(action, key)


@callback("s")
def _cb_salary(cb, action, key, con):   # пороги зарплаты (aa/scoring/salary.py)
    from aa.scoring import salary
    return salary.on_button(con, action)


@callback("e")
def _cb_mail(cb, action, key, con):   # ответ работодателю на почту (aa/apply/inbox.py)
    from aa.apply import inbox
    con.execute(inbox.SCHEMA)
    row = con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        con.execute("UPDATE mail_replies SET status='skipped' WHERE key=?", (key,))
        con.commit()
        return tr("⏭ пропущено")
    if action == "edit":
        kv_set(con, "await_edit", f"e:{key}")
        return tr("✏️ пришлите текст ответа следующим сообщением")
    if action == "send" and row["status"] != "sent":
        inbox.reply(row)
        con.execute("UPDATE mail_replies SET status='sent' WHERE key=?", (key,))
        con.commit()
        return tr("✅ ответ отправлен на {p0}", p0=row['from_addr'])
    return tr("уже отправлено")


@callback("c")
def _cb_chat(cb, action, key, con):   # ответ работодателю в чате hh
    chat_s, msg_s = key.split(":")
    where = (chat_s, msg_s)
    row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", where).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        con.execute("UPDATE chat_replies SET status='skipped' WHERE chat_id=? AND message_id=?", where)
        con.commit()
        return tr("⏭ пропущено")
    if action == "edit":
        kv_set(con, "await_edit", f"c:{key}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        from aa.scoring import brain
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        res = brain.answer_chats([{"chat_id": int(chat_s), "message_id": int(msg_s), "is_bot": False,
                                   "vacancy": vac, "company": comp, "history": row["question"]}])
        answer = ((res or [{}])[0].get("answer") or "").strip()
        con.execute("UPDATE chat_replies SET answer=?, status='pending' WHERE chat_id=? AND message_id=?", (answer,) + where)
        con.commit()
        body, buttons = chat_card(con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", where).fetchone())
        telegram.send(body, buttons)
        return tr("✍️ черновик готов")
    if action == "send":
        from aa.apply import hh
        hh.send_chat(hh.tool(), chat_s if str(chat_s).startswith("n") else int(chat_s), row["answer"])
        con.execute("UPDATE chat_replies SET status='sent' WHERE chat_id=? AND message_id=?", where)
        con.commit()
        return tr("✅ ответ отправлен в чат hh")
    return ""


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


# ------------------------------------------------------------------ команды

def run_in_progress() -> str:
    """Время начала идущего прогона (ЧЧ:ММ по Москве) или "" (тот же lock, что в run.py)."""
    from datetime import datetime, timedelta, timezone
    lock = ROOT / "work" / "run.lock"
    if not lock.exists() or time.time() - lock.stat().st_mtime > 3 * 3600:
        return ""
    try:
        from aa.core import pid_alive
        if not pid_alive(lock.read_text().strip()):
            return ""
    except Exception:  # noqa: BLE001
        pass
    msk = datetime.fromtimestamp(lock.stat().st_mtime, timezone.utc) + timedelta(hours=3)
    return msk.strftime("%H:%M")


@command("/run")
def _cmd_run(m, text, con):
    started = run_in_progress()
    if started:
        telegram.send(tr("⏳ Поиск уже идёт, начат в {p0} МСК. Отчёт придёт по завершении.", p0=started))
        return
    subprocess.Popen([sys.executable, str(ROOT / "run.py"), "run"], cwd=ROOT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    telegram.send(tr("🚀 Запускаю поиск и отклики. Отчёт придёт по завершении."))


@command("/queue")
def _cmd_queue(m, text, con):
    send_menu()


@command("/forms")
def _cmd_forms(m, text, con):
    """Формы на сайтах: та же очередь с фильтром «Формы» и подсказкой, как заполнить их в Chrome."""
    text, buttons = menu_view("f", 0, tr("{p0}\n\n", p0=forms_howto()))
    telegram.send(text, buttons)


@command("/menu")
def _cmd_main(m, text, con):
    telegram.send(*main_view(con))


@command("/accounts")
def _cmd_accounts(m, text, con):
    from aa.bot import setup_wizard
    telegram.send(*setup_wizard.accounts())


@command("/settings")
def _cmd_settings(m, text, con):
    from aa.bot import setup_wizard
    telegram.send(*setup_wizard.settings())


MAIN_COMMANDS = (("menu", N_("Главное")), ("queue", N_("Очередь: что ждёт вас")), ("profiles", N_("Профиль: что ищем, о себе, рассылки")),
                 ("settings", N_("Настройка: язык, режим, аккаунты")))


def set_commands() -> None:
    """Список команд в меню Telegram (кнопка «Меню» и подсказки при наборе /). Остальные команды работают."""
    try:
        telegram.api("setMyCommands", commands=[{"command": c, "description": tr(d)} for c, d in MAIN_COMMANDS])
    except Exception as e:  # noqa: BLE001
        log.warning("setMyCommands: %s", e)


def _waiting(con) -> int:
    return len(_menu_items(con, "a"))


def main_view(con) -> tuple[str, list]:
    """Главный экран: режим, профиль, последний поиск, что ждёт владельца, основные действия."""
    from datetime import datetime, timezone

    from aa import profiles
    live = bool(load_config().get("mode", {}).get("live", False))
    lines = ["🏠 <b>AutoApply</b>",
             tr("Профиль: <b>{p0}</b> · режим: {p1}", p0=telegram.esc(profiles.active(con)),
                p1=tr("🚀 боевой") if live else tr("🧪 пробный"))]
    run = con.execute("SELECT started_at, stats, errors FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if run:
        st = json.loads(run["stats"] or "{}")
        new = sum((st.get("new") or {}).values())
        when = datetime.fromisoformat(run["started_at"]).astimezone(timezone.utc)
        msk = when.timestamp() + 3 * 3600
        lines.append(tr("Последний поиск: {p0} МСК · новых вакансий {p1} · откликов {p2}",
                        p0=datetime.fromtimestamp(msk, timezone.utc).strftime("%d.%m %H:%M"), p1=new,
                        p2=st.get("applied", 0)))
    else:
        lines.append(tr("Поиска ещё не было."))
    n = _waiting(con)
    lines.append(tr("Ждёт вас: <b>{p0}</b>", p0=n) if n else tr("Ждёт вас: ничего"))
    buttons = [[(tr("📥 Очередь ({p0})", p0=n), "mn:queue:"), (tr("🚀 Поиск сейчас"), "mn:run:")],
               [(tr("👤 Профиль"), "mn:go:profile"), (tr("📊 Статистика"), "mn:stats:"), (tr("⚙️ Настройка"), "mn:go:settings")]]
    from aa.bot import setup_wizard
    left = len(setup_wizard.steps()[1])
    if left:   # установка не закончена: отдельная кнопка, пока есть шаги
        buttons.insert(0, [(tr("🧰 Установка: осталось шагов {p0}", p0=left), "mn:setup:")])
    return "\n".join(lines), buttons


@callback("mn")
def _cb_main(cb, action, key, con):
    """Кнопки меню: «go:<экран>» меняет сообщение на месте (aa/bot/screens.py), остальные открывают то же, что команды."""
    if action == "go":
        from aa.bot.screens import view
        v = view(key, con)
        if v and cb.get("message"):
            _menu_edit(cb["message"], *v)
        return ""
    fn = {"queue": _cmd_queue, "run": _cmd_run, "setup": _cmd_setup, "profiles": _cmd_profiles,
          "stats": _cmd_stats, "lang": _cmd_lang, "live": _cmd_live, "alerts": _cmd_alerts,
          "settings": _cmd_settings, "salary": _cmd_salary, "accounts": _cmd_accounts,
          "insights": _cmd_stats, "prep": _cmd_prep}.get(action)
    if fn:
        fn({}, "/" + action, con)
    return ""


@command("/salary")
def _cmd_salary(m, text, con):
    # /salary: пороги сейчас и по рынку; /salary NL DE: страны поиска, сбор вакансий по ним и предложение
    from aa.scoring import salary
    codes = [c.upper() for c in re.findall(r"\b[A-Za-z]{2}\b", text[7:])]
    if codes:
        telegram.send(tr("💰 Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(codes)))
        threading.Thread(target=salary.set_countries, args=(load_config(), codes), daemon=True).start()
        return
    if (kv_get(con, "await_edit") or "").startswith("k:"):
        kv_set(con, "await_edit", "")
    txt = salary.propose(load_config(), con, force=True)
    if not kv_get(con, "salary_pending"):
        telegram.send(txt)


@command("/manual")
def _cmd_manual(m, text, con):
    """Ручные отклики: та же очередь (раньше отдельный список)."""
    send_menu()


@command("/letter_")
def _cmd_letter(m, text, con):
    rid = text.split("_", 1)[1].split("@")[0]
    row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rid,)).fetchone()
    if row:
        body, buttons = vacancy_card(row)
        telegram.send(body, buttons)


@command("/ai", "/claude", "/new")   # /claude: прежнее имя, работает как синоним
def _cmd_claude(m, text, con):
    task = text.split(maxsplit=1)[1] if " " in text else ""
    new = text.startswith(("/claude_new", "/ai_new", "/new"))
    if not task:
        telegram.send(tr("Напишите задачу: <code>/ai обнови список каналов</code>. Новый разговор — /new &lt;задача&gt;."))
        return
    start_claude(task, new)


def stats_view(con, days: int = 7) -> tuple[str, list]:
    """Общая статистика: воронка и исходы откликов; период переключается кнопками в том же сообщении."""
    from aa.insights import MIN_INVITES, outcomes
    from aa.report import stats_text
    rows = [[((("✅ " if d == days else "") + tr("{p0} дней", p0=d)), f"st:{d}:") for d in (7, 30, 60)]]
    extra = [(tr("🎯 Собеседования"), "mn:prep:")]
    if sum(x["result"] == "invite" for x in outcomes(con, days)) >= MIN_INVITES:
        extra.insert(0, (tr("💡 Что поправить"), f"st:advice:{days}"))
    return stats_text(con, days), rows + [extra]


@command("/stats", "/insights")   # /insights: прежняя отдельная команда, теперь та же статистика
def _cmd_stats(m, text, con):
    telegram.send(*stats_view(con, 60 if text.startswith("/insights") else 7))


@callback("st")
def _cb_stats(cb, action, key, con):
    if action == "advice":
        from aa import insights
        threading.Thread(target=lambda: telegram.send(insights.advice(con=None, days=int(key or 60)) or
                                             tr("Советов пока нет: мало приглашений.")), daemon=True).start()
        return tr("⏳ смотрю, что поправить, до минуты")
    if action.isdigit() and cb.get("message"):
        _menu_edit(cb["message"], *stats_view(con, int(action)))
    return ""


@command("/prep")
def _cmd_prep(m, text, con):
    """Подготовка к собеседованию: список приглашений, справка по кнопке."""
    from aa.apply import interview
    rows = interview.invited(con)
    if not rows:
        telegram.send(tr("🎯 Приглашений пока нет. Когда придёт приглашение (hh или письмо), бот сам пришлёт справку к собеседованию."))
        return
    telegram.send(tr("🎯 <b>Приглашения</b>: выберите, к какому собеседованию подготовиться."),
         [[(f"{r['title'][:40]} — {(r['company'] or '')[:20]}", f"ip:go:{r['rowid']}")] for r in rows[:10]])


@callback("lk")
def _cb_link(cb, action, key, con):
    from aa.apply import linkadd
    return linkadd.force_queue(key) if action == "queue" else ""


@callback("ip")
def _cb_prep(cb, action, key, con):
    from aa.apply import interview
    row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone()
    if not row:
        return tr("не найдено")
    old = kv_get(con, f"interview_prep:{row['id']}", "")
    if old and action == "go":
        telegram.send(interview.text(row, json.loads(old)), [[(tr("🔄 Обновить"), f"ip:new:{row['rowid']}")]])
        return ""
    threading.Thread(target=interview.prepare, args=(row["id"], True), daemon=True).start()
    return tr("⏳ готовлю справку, до пары минут")


@command("/facts")
def _cmd_facts(m, text, con):
    from aa.profiles import facts_wizard
    facts_wizard.start()


@command("/profiles")
def _cmd_profiles(m, text, con):
    from aa.bot.screens import profile_view
    telegram.send(*profile_view(con))


@command("/profile")
def _cmd_profile(m, text, con):
    from aa.profiles import profile_wizard
    profile_wizard.start()


@command("/alerts")
def _cmd_alerts(m, text, con):
    from aa.profiles import profile_wizard, subscribe
    arg = text[7:].strip().lower()
    if arg == "find":
        threading.Thread(target=profile_wizard.suggest_alerts, daemon=True).start()
    elif arg in ("on", "off"):
        subscribe.set_consent(arg == "on", con)
        telegram.send(tr("📬 Подписки на рассылки вакансий ботом разрешены: оформлю на подобранных площадках, где не нужен аккаунт. В форму ввожу почту и, если требуется, имя и фамилию.")
             if arg == "on" else tr("📬 Подписки ботом выключены. Оформленные рассылки остаются, отписаться можно по ссылке в письме."))
        if arg == "on":
            threading.Thread(target=subscribe.tick, daemon=True).start()
    else:
        telegram.send(profile_wizard.status())


@command("/setup")
def _cmd_setup(m, text, con):
    from aa.bot import setup_wizard
    if (kv_get(con, "await_edit") or "").startswith("w:"):
        kv_set(con, "await_edit", "")
    setup_wizard.start(force="all" in text)


START_TEXT = (N_("Бот AutoApply подключён. Сюда приходят сводки, вакансии из Telegram и с сайтов, ответы HR на подтверждение. Команды: /queue (очередь вакансий, листается кнопками), /run, /stats, /forms, /profile (что ищем), /profiles (переключить профиль), /facts (о себе, из резюме), /alerts (рассылки вакансий), /live (боевой или пробный режим), /lang (язык), /setup. Любое обычное сообщение уходит ИИ на сервере (разговор продолжается), /new &lt;задача&gt; начинает новый разговор."))


LIVE_WARNING = N_("🚀 <b>Боевой режим</b>: отклики начнут уходить по-настоящему.\n"
                  "• hh: отклики с письмом на вакансии с оценкой не ниже порога (min_score_apply);\n"
                  "• формы на сайтах: сервер заполняет и отправляет;\n"
                  "• почта: письма работодателям с резюме (не больше 3 за 15 минут);\n"
                  "• напоминания работодателям и рекрутёрам;\n"
                  "• Telegram: сообщения рекрутёрам, если включено auto_dm.\n"
                  "Капча, вопросы без ответа, черновики ответов HR и отклики внутри Indeed и LinkedIn по-прежнему ждут вас.\n"
                  "Вернуть пробный режим: /live.")


def live_text(con) -> tuple[str, list]:
    cfg = load_config()
    on = bool(cfg.get("mode", {}).get("live", False))
    forced = not on and kv_get(con, "mode_live", "") == "1"   # профиль сам запрещает (search.toml)
    if on:
        return tr("🚀 Сейчас <b>боевой режим</b>: отклики и письма уходят по-настоящему."), [[(tr("⏸ Перейти в пробный"), "lv:off:")]]
    if forced:
        return tr("🧪 Сейчас <b>пробный режим</b>: его задаёт активный профиль (search.toml, [mode] live = false)."), []
    return (tr("🧪 Сейчас <b>пробный режим</b>: бот ищет, оценивает и пишет письма, но ничего не отправляет. "
               "Посмотрите сводки и письма; когда всё устраивает, включите боевой."),
            [[(tr("🚀 Включить боевой режим"), "lv:ask:")]])


@command("/live")
def _cmd_live(m, text, con):
    telegram.send(*live_text(con))


@callback("ai")
def _cb_ai(cb, action, key, con):
    """Выбор языковой модели (aa/bot/screens.py, ai_view)."""
    from aa import keys, llm
    from aa.bot.screens import ai_view
    if action not in llm.PROVIDER_NAMES:
        return ""
    kv_set(con, "llm_provider", action)
    if action != "claude" and not keys.get(action):
        keys.ask(action)   # ключ спросим сразу; пока его нет, вызовы модели вернут понятную ошибку
    if cb.get("message"):
        _menu_edit(cb["message"], *ai_view(con))
    return tr("🧠 {p0}", p0=llm.PROVIDER_NAMES[action])


@callback("lv")
def _cb_live(cb, action, key, con):
    if action == "ask":
        telegram.send(tr(LIVE_WARNING), [[(tr("✅ Да, включить"), "lv:on:"), (tr("Отмена"), "lv:cancel:")]])
        return ""
    if action == "on":
        kv_set(con, "mode_live", "1")
        return tr("🚀 боевой режим включён")
    if action == "off":
        kv_set(con, "mode_live", "0")
        return tr("⏸ пробный режим")
    return tr("отменено")


@command("/lang")
def _cmd_lang(m, text, con):
    from aa import i18n
    code = text[5:].strip()
    if code and i18n.set_lang(code, con):
        _lang_ready(code.lower()[:2])
        return
    rows, row = [], []
    for c, name in i18n.LANGS.items():
        row.append(((("✅ " if c == i18n.lang(con) else "") + name), f"l:{c}:"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    telegram.send(tr("🌐 Язык интерфейса бота (письма работодателям пишутся на языке вакансии):"), rows)


@callback("l")
def _cb_lang(cb, action, key, con):
    from aa import i18n
    if not i18n.set_lang(action, con):
        return ""
    _lang_ready(action)
    return "✅ " + i18n.LANGS[action]


def _lang_ready(code: str) -> None:
    """Язык выбран. Если каталога ещё нет или он неполный, собрать его в фоне (один раз, дальше мгновенно)."""
    from aa import i18n
    n = i18n.missing(code)
    if not n:
        set_commands()
        telegram.send(tr("✅ Язык интерфейса: {p0}", p0=i18n.LANGS[code]))
        return
    telegram.send(tr("🌐 Готовлю перевод интерфейса: {p0} строк, это несколько минут. Пока сообщения будут по-русски.", p0=n))

    def job():
        done, failed = i18n.build(code)
        set_commands()
        telegram.send(tr("✅ Интерфейс переведён: {p0}. Строк: {p1}{p2}.", p0=i18n.LANGS[code], p1=done,
                p2=tr(", не удалось {p0} (останутся по-русски)", p0=failed) if failed else ""))
    threading.Thread(target=job, daemon=True).start()


@command("/start")
def _cmd_start(m, text, con):
    from aa import i18n
    from aa.bot import setup_wizard
    i18n.detect((m.get("from") or {}).get("language_code"), con)
    set_commands()
    telegram.send(tr(START_TEXT))
    telegram.send(*main_view(con))
    setup_wizard.start()


# ------------------------------------------------------------------ ожидания ответа

def _is_secret_step(key: str) -> bool:
    from aa.bot import setup_wizard
    return key in setup_wizard.SECRET_STEPS or key.startswith("key_")


_KEYLIKE = re.compile(r"[!-~]{16,256}")                         # ключ API: латиница без пробелов
_KEYPAIR = re.compile(r"\s*[!-~]{4,}\s+[!-~]{8,}\s*")      # «app_id app_key»


def _wizard_accepts(key: str, text: str) -> bool:
    return not key.startswith("key_") or bool(_KEYLIKE.fullmatch(text.strip()))


@awaiting("w", secret=_is_secret_step, exclusive=True, accepts=_wizard_accepts)
def _aw_wizard(m, key, text, con):   # мастер настройки и анкеты: пароли и ключи удаляются из чата, значения в .env
    from aa.bot import setup_wizard
    setup_wizard.on_text(key, text)


@awaiting("k", secret=lambda key: True, exclusive=True, accepts=lambda key, text: bool(_KEYPAIR.fullmatch(text)))
def _aw_adzuna_key(m, key, text, con):   # ключ Adzuna: сохранить в secrets/
    from aa.scoring import salary
    err = salary.on_key(text)
    if err:
        kv_set(con, "await_edit", f"k:{key}")
        telegram.send(err)
        return
    countries = [c for c in salary.targets(load_config(), con) if c in salary.ADZUNA] or [
        c for c in key.split(",") if c in salary.ADZUNA]
    if not countries:
        telegram.send(tr("🔑 Ключ Adzuna сохранён. У активного профиля нет зарубежных стран поиска, поэтому сейчас он не используется. "
                "Он включится сам для профиля со странами, где есть Adzuna, или после /salary NL DE."))
        return
    telegram.send(tr("🔑 Ключ Adzuna сохранён. Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(countries)))
    threading.Thread(target=salary.set_countries, args=(load_config(), countries), daemon=True).start()


@awaiting("f")
def _aw_form_answer(m, key, text, con):   # правка ответа в черновике анкеты: «7: новый ответ»
    mm = re.match(r"\s*№?\s*(\d+)\s*[:.)]\s*(.+)", text, re.S)
    if not mm:
        telegram.send(tr("Не похоже на правку анкеты, режим правки выключен. Формат: «7: новый ответ»."))
        return
    from aa.apply import hr_forms
    kv_set(con, "await_edit", f"f:{key}")   # режим остаётся: можно прислать следующую правку
    telegram.send(hr_forms.set_answer(con, key, int(mm.group(1)), mm.group(2))
         + tr(". Можно прислать следующую правку. Черновик целиком: /queue, чат, «Ответы на анкету»."))


@awaiting("s")
def _aw_salary(m, key, text, con):
    from aa.scoring import salary
    telegram.send(salary.on_text(con, text))


@awaiting("v")
def _aw_letter(m, key, text, con):
    con.execute("UPDATE vacancies SET letter=? WHERE rowid=?", (text, key))
    con.commit()
    body, buttons = vacancy_card(con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("e")
def _aw_mail(m, key, text, con):
    from aa.apply import inbox
    con.execute("UPDATE mail_replies SET answer=? WHERE key=?", (text, key))
    con.commit()
    body, buttons = inbox.card(con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("c")
def _aw_chat(m, key, text, con):
    chat_s, msg_s = key.split(":")
    con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (text, chat_s, msg_s))
    con.commit()
    body, buttons = chat_card(con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?",
                                          (chat_s, msg_s)).fetchone())
    telegram.send(tr("Текст обновлён:\n\n") + body, buttons)


# ------------------------------------------------------------------ входящее сообщение

def handle_text(m: dict) -> None:
    """Порядок: файл → команда → ответ на вопрос из формы → капча → ожидаемый ответ → задача для Claude."""
    text = (m.get("text") or "").strip()
    con = db()
    if m.get("document"):   # файл: резюме (/facts) или cookies сайта (/accounts)
        waiting = kv_get(con, "await_edit") or ""
        if waiting == "w:fx_cv":
            from aa.profiles import facts_wizard
            kv_set(con, "await_edit", "")
            facts_wizard.on_document(m)
        elif waiting.startswith("w:cookies_"):
            from aa.bot import site_accounts
            kv_set(con, "await_edit", "")
            site_accounts.on_cookies(m, waiting.split("_", 1)[1])
        else:
            telegram.send(tr("Файлы бот принимает, когда ждёт резюме (/facts) или cookies сайта (/accounts)."))
        return
    for prefix, fn in COMMANDS:
        if text.startswith(prefix):
            fn(m, text, con)
            return
    pending = kv_get(con, "await_edit") or ""
    kind, _, key = pending.partition(":")
    spec = AWAITS.get(kind)
    if spec and text and not text.startswith("/") and not spec.accepts(key, text):
        # ждали ключ, а пришло обычное сообщение: не удалять его и не принимать за ключ
        kv_set(con, "await_edit", "")
        telegram.send(tr("Это не похоже на ключ, поэтому ждать его перестал. Прислать ключ позже: /setup."))
        spec, pending = None, ""
    if text and not text.startswith("/") and not (spec and spec.exclusive):
        from aa.apply import owner   # вопрос из формы на сайте: ответ реплаем или пока сервер ждёт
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
        kv_set(con, "await_edit", "")
        if spec.secret(key):
            _delete_message(m)
        spec.handle(m, key, text, con)
        return
    if pending:
        kv_set(con, "await_edit", "")   # неизвестный вид ожидания: сбросить, чтобы не зависнуть
    from aa.apply.linkadd import is_link
    url = is_link(text)
    if url:   # ссылка на вакансию: прочитать, оценить, в очередь (aa/apply/linkadd.py)
        from aa.apply import linkadd
        telegram.send(tr("🔎 Смотрю вакансию по ссылке, это до минуты."))
        threading.Thread(target=linkadd.add, args=(url,), daemon=True).start()
        return
    if text and not text.startswith("/"):
        # обычное сообщение = задача для ИИ на сервере (продолжаем текущий разговор); реплай на сообщение бота:
        # ИИ видит, на что отвечают, иначе короткое «да» ему непонятно
        quoted = ((m.get("reply_to_message") or {}).get("text") or (m.get("reply_to_message") or {}).get("caption") or "")
        if quoted:
            text = tr("(Владелец отвечает на сообщение бота: «{p0}»)\n\n{p1}", p0=quoted[:1500], p1=text)
        start_claude(text, False)


# Чат владельца в боте: помощник по поиску работы, а не разработчик. Разработку ведут не здесь.
OWNER_ROLE = ("Ты отвечаешь владельцу в Telegram-боте автооткликов. Он ищет работу; помогай с этим: вакансии, отклики, "
              "ответы HR, письма, настройки поиска и профилей, что делает бот и почему. Отвечай коротко и по-русски, "
              "как в мессенджере. Не предлагай действий разработчика (git, коммиты, файлы .bak, правка кода, деплой, "
              "таймеры, live), если владелец сам об этом не просит: служебные и незакоммиченные файлы к его вопросам "
              "не относятся. Если сообщение начинается с цитаты сообщения бота, владелец отвечает на него.")
_CLAUDE_LOCK = None


def start_claude(task: str, new: bool) -> None:
    import threading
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
    from aa import llm
    r = llm.run(task, "owner_chat", timeout=60 * 60, cont=not new, check=False,
                tools=os.environ.get("AA_CLAUDE_TOOLS", "Read Grep Glob").split(), system=OWNER_ROLE)
    out = (r.text if r.ok else tr("ошибка: {p0}", p0=r.error)).strip() or tr("(пустой ответ)")
    for i in range(0, min(len(out), 16000), 3900):
        telegram.send(telegram.esc(out[i:i + 3900]))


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
            except Exception:  # noqa: BLE001
                pass
            telegram.send(tr("😕 Не получилось обработать это сообщение. Попробуйте ещё раз; если повторится, ошибка уже "
                    "записана в журнал. Главное: /menu"))
    return len(updates)


def serve_forever() -> None:
    load_env()
    log.info("бот запущен")
    set_commands()
    while True:
        try:
            process_updates(timeout=50)
        except Exception as e:  # noqa: BLE001
            log.warning("polling: %s", e)
            time.sleep(10)
