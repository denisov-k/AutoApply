"""Команды, кнопки и ответы владельца в боте: маршрутизация (@command, @callback, awaiting), главное меню,
режимы, язык, разговор с ИИ, цикл getUpdates (process_updates, serve_forever)."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import threading
import time


from aa.core import ROOT, kv_get, kv_set, load_config, now_iso, set_status
from aa.i18n import N_, tr
from aa.apply.cards import chat_card, forms_howto, vacancy_card
from aa.bot.queue import menu_callback, menu_edit, menu_items, menu_view, send_menu
from aa import telegram

log = logging.getLogger("aa.bot")

# ------------------------------------------------------------------ маршрутизация: команды, ожидания ответа, кнопки
#
# COMMANDS: префикс команды -> обработчик (m, text, con). Порядок важен: длинные префиксы раньше (/profiles до /profile).
# AWAITS: вид ожидания ответа (первая часть kv await_edit «вид:ключ») -> Await(обработчик(m, key, text, con), ...).
# CALLBACKS: вид кнопки (первая часть callback_data «вид:действие:ключ») -> обработчик(cb, action, key, con) -> заметка.
# Новая команда, анкета или кнопка: функция и одна запись в таблице, без правки handle_text/handle_callback.

from aa import hh
from aa.bot import setup_wizard
from aa.scoring import salary_dialog
from aa.replies import inbox
from aa.scoring import brain
from aa import profiles
from aa.bot.screens import view
from aa.insights import MIN_INVITES, outcomes
from aa import insights
from aa.replies import interview
from aa.apply import linkadd
from aa.bot import facts_wizard
from aa.bot.screens import profile_view
from aa.bot import profile_wizard
from aa import keys, llm
from aa.bot.screens import ai_view
from aa import i18n
from aa.bot.router import callback, command
from aa.llm import translate
from aa import vacancies
from aa.replies import hh_chats
from aa import report


# ------------------------------------------------------------------ кнопки

@callback("m")
def _cb_menu(cb, action, key, con):
    menu_callback(cb, action, key)
    return None   # меню отвечает само


@callback("v")
def _cb_vacancy(cb, action, key, con):
    row = vacancies.get(con, key)
    if not row:
        return tr("не найдено")
    if action == "skip":
        set_status(con, row["id"], "skipped", "пропущено вручную")
        return tr("⏭ пропущено")
    if action == "done":
        set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
        return tr("✅ отмечено как отправленное")
    if action == "edit":
        telegram.expect(con, f"v:{key}")
        return tr("✏️ пришлите новый текст письма следующим сообщением")
    if action == "send":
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
    return setup_wizard.on_button(action, key)


@callback("s")
def _cb_salary(cb, action, key, con):   # пороги зарплаты (aa/scoring/salary.py)
    return salary_dialog.on_button(con, action)


@callback("e")
def _cb_mail(cb, action, key, con):   # ответ работодателю на почту (aa/replies/inbox.py)
    row = inbox.mail_get(con, key)
    if not row:
        return tr("не найдено")
    if action == "skip":
        inbox.mail_update(con, key, status="skipped")
        return tr("⏭ пропущено")
    if action == "edit":
        telegram.expect(con, f"e:{key}")
        return tr("✏️ пришлите текст ответа следующим сообщением")
    if action == "send" and row["status"] != "sent":
        inbox.reply(row)
        inbox.mail_update(con, key, status="sent")
        return tr("✅ ответ отправлен на {p0}", p0=row['from_addr'])
    return tr("уже отправлено")


@callback("c")
def _cb_chat(cb, action, key, con):   # ответ работодателю в чате hh
    chat_s, msg_s = key.split(":")
    where = (chat_s, msg_s)
    row = hh_chats.chat_get(con, *where)
    if not row:
        return tr("не найдено")
    if action == "skip":
        hh_chats.chat_update(con, *where, status="skipped")
        return tr("⏭ пропущено")
    if action == "edit":
        telegram.expect(con, f"c:{key}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        res = brain.answer_chats([{"chat_id": int(chat_s), "message_id": int(msg_s), "is_bot": False,
                                   "vacancy": vac, "company": comp, "history": row["question"]}])
        answer = ((res or [{}])[0].get("answer") or "").strip()
        hh_chats.chat_update(con, *where, status="pending", answer=answer)
        body, buttons = chat_card(hh_chats.chat_get(con, *where))
        telegram.send(body, buttons)
        return tr("✍️ черновик готов")
    if action == "send":
        hh.send_chat(hh.tool(), chat_s if str(chat_s).startswith("n") else int(chat_s), row["answer"])
        hh_chats.chat_update(con, *where, status="sent")
        return tr("✅ ответ отправлен в чат hh")
    return ""


# ------------------------------------------------------------------ команды

def run_in_progress() -> str:
    """Время начала идущего прогона (ЧЧ:ММ по Москве) или "": в очереди задач есть невыполненная цепочка (aa/jobs.py)."""
    from datetime import datetime, timedelta
    from aa import jobs
    started = jobs.run_started()
    if not started:
        return ""
    try:
        return (datetime.fromisoformat(started) + timedelta(hours=3)).strftime("%H:%M")
    except ValueError:
        return "?"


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
    telegram.send(*setup_wizard.accounts())


@command("/settings")
def _cmd_settings(m, text, con):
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
    return len(menu_items(con, "a"))


def main_view(con) -> tuple[str, list]:
    """Главный экран: режим, профиль, последний поиск, что ждёт владельца, основные действия."""
    from datetime import datetime, timezone

    live = bool(load_config().get("mode", {}).get("live", False))
    lines = ["🏠 <b>AutoApply</b>",
             tr("Профиль: <b>{p0}</b> · режим: {p1}", p0=telegram.esc(profiles.active(con)),
                p1=tr("🚀 боевой") if live else tr("🧪 пробный"))]
    run = report.last_run(con)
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
    left = len(setup_wizard.steps()[1])
    if left:   # установка не закончена: отдельная кнопка, пока есть шаги
        buttons.insert(0, [(tr("🧰 Установка: осталось шагов {p0}", p0=left), "mn:setup:")])
    return "\n".join(lines), buttons


@callback("mn")
def _cb_main(cb, action, key, con):
    """Кнопки меню: «go:<экран>» меняет сообщение на месте (aa/bot/screens.py), остальные открывают то же, что команды."""
    if action == "go":
        v = view(key, con)
        if v and cb.get("message"):
            menu_edit(cb["message"], *v)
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
    codes = [c.upper() for c in re.findall(r"\b[A-Za-z]{2}\b", text[7:])]
    if codes:
        telegram.send(tr("💰 Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(codes)))
        threading.Thread(target=salary_dialog.set_countries, args=(load_config(), codes), daemon=True).start()
        return
    if telegram.expected(con).startswith("k:"):
        telegram.clear_expected(con)
    txt = salary_dialog.propose(load_config(), con, force=True)
    if not kv_get(con, "salary_pending"):
        telegram.send(txt)


@command("/manual")
def _cmd_manual(m, text, con):
    """Ручные отклики: та же очередь (раньше отдельный список)."""
    send_menu()


@command("/letter_")
def _cmd_letter(m, text, con):
    rid = text.split("_", 1)[1].split("@")[0]
    row = vacancies.get(con, rid)
    if row:
        body, buttons = vacancy_card(row)
        telegram.send(body, buttons)


def stats_view(con, days: int = 7) -> tuple[str, list]:
    """Общая статистика: воронка и исходы откликов; период переключается кнопками в том же сообщении."""
    from aa.report import stats_text
    rows = [[((("✅ " if d == days else "") + tr("{p0} дней", p0=d)), f"st:{d}:") for d in (7, 30, 60)]]
    extra = [(tr("📊 Воронка"), "st:funnel:"), (tr("🎯 Собеседования"), "mn:prep:")]
    if sum(x["result"] == "invite" for x in outcomes(con, days)) >= MIN_INVITES:
        extra.insert(0, (tr("💡 Что поправить"), f"st:advice:{days}"))
    return stats_text(con, days), rows + [extra]


@command("/stats", "/insights")   # /insights: прежняя отдельная команда, теперь та же статистика
def _cmd_stats(m, text, con):
    telegram.send(*stats_view(con, 60 if text.startswith("/insights") else 7))


@command("/funnel")
def _cmd_funnel(m, text, con):
    from aa import funnel
    telegram.send(funnel.text())


@callback("dg")
def _cb_digest(cb, action, key, con):   # кнопки общей сводки (aa/digest): скриншоты отправленных форм
    from pathlib import Path
    from aa import digest
    if action != "shots":
        return ""
    sent = 0
    for p in digest.shots(key, con)[:10]:
        f = Path(p)
        if f.is_file():
            sent += telegram.send_photo(f.read_bytes(), f.stem.split("_")[0]) is not None
    return tr("📷 отправил: {p0}", p0=sent) if sent else tr("скриншоты уже удалены")


@callback("oq")
def _cb_owner_question(cb, action, key, con):   # кнопки под «❓ Вопрос из формы» (aa/apply/owner.ask)
    from aa.apply import owner
    return owner.button(con, key, action)


@callback("st")
def _cb_stats(cb, action, key, con):
    if action == "funnel":
        from aa import funnel
        telegram.send(funnel.text())
        return ""
    if action == "advice":
        threading.Thread(target=lambda: telegram.send(insights.advice(con=None, days=int(key or 60)) or
                                             tr("Советов пока нет: мало приглашений.")), daemon=True).start()
        return tr("⏳ смотрю, что поправить, до минуты")
    if action.isdigit() and cb.get("message"):
        menu_edit(cb["message"], *stats_view(con, int(action)))
    return ""


@command("/prep")
def _cmd_prep(m, text, con):
    """Подготовка к собеседованию: список приглашений, справка по кнопке."""
    rows = interview.invited(con)
    if not rows:
        telegram.send(tr("🎯 Приглашений пока нет. Когда придёт приглашение (hh или письмо), бот сам пришлёт справку к собеседованию."))
        return
    telegram.send(tr("🎯 <b>Приглашения</b>: выберите, к какому собеседованию подготовиться."),
         [[(f"{r['title'][:40]} — {(r['company'] or '')[:20]}", f"ip:go:{r['rowid']}")] for r in rows[:10]])


@callback("lk")
def _cb_link(cb, action, key, con):
    return linkadd.force_queue(key) if action == "queue" else ""


@callback("ip")
def _cb_prep(cb, action, key, con):
    row = vacancies.get(con, key)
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
    facts_wizard.start()


@command("/profiles")
def _cmd_profiles(m, text, con):
    telegram.send(*profile_view(con))


@command("/profile")
def _cmd_profile(m, text, con):
    profile_wizard.start()


@command("/alerts")
def _cmd_alerts(m, text, con):
    from aa.bot import profile_wizard
    from aa.apply import subscribe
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
    if telegram.expected(con).startswith("w:"):
        telegram.clear_expected(con)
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
    if action not in llm.PROVIDER_NAMES:
        return ""
    kv_set(con, "llm_provider", action)
    if action != "claude" and not keys.get(action):
        keys.ask(action)   # ключ спросим сразу; пока его нет, вызовы модели вернут понятную ошибку
    if cb.get("message"):
        menu_edit(cb["message"], *ai_view(con))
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
    if not i18n.set_lang(action, con):
        return ""
    _lang_ready(action)
    return "✅ " + i18n.LANGS[action]


def _lang_ready(code: str) -> None:
    """Язык выбран. Если каталога ещё нет или он неполный, собрать его в фоне (один раз, дальше мгновенно)."""
    n = i18n.missing(code)
    if not n:
        set_commands()
        telegram.send(tr("✅ Язык интерфейса: {p0}", p0=i18n.LANGS[code]))
        return
    telegram.send(tr("🌐 Готовлю перевод интерфейса: {p0} строк, это несколько минут. Пока сообщения будут по-русски.", p0=n))

    def job():
        done, failed = translate.build(code)
        set_commands()
        telegram.send(tr("✅ Интерфейс переведён: {p0}. Строк: {p1}{p2}.", p0=i18n.LANGS[code], p1=done,
                p2=tr(", не удалось {p0} (останутся по-русски)", p0=failed) if failed else ""))
    threading.Thread(target=job, daemon=True).start()


@command("/start")
def _cmd_start(m, text, con):
    i18n.detect((m.get("from") or {}).get("language_code"), con)
    set_commands()
    telegram.send(tr(START_TEXT))
    telegram.send(*main_view(con))
    setup_wizard.start()


# ------------------------------------------------------------------ ожидания ответа


# ------------------------------------------------------------------ входящее сообщение


