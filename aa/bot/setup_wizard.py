"""Мастер настройки в боте: вход в hh.ru, почта для откликов и личный аккаунт Telegram (письма рекрутерам).

Токен бота и владельца задаёт `python run.py setup` в терминале (без токена бот не может спросить сам). Дальше бот
сам предлагает подключить остальное: /setup или сразу после первого /start. Сообщения с паролями и ключами бот
удаляет из чата, значения пишет в .env. Пароли и коды вводит только владелец.
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys

from aa.core import ROOT, SECRETS, db, kv_get, kv_set, set_env
from aa.i18n import N_, tr
from aa import telegram

HOSTS = {"icloud.com": "smtp.mail.me.com", "me.com": "smtp.mail.me.com", "mac.com": "smtp.mail.me.com",
         "gmail.com": "smtp.gmail.com", "googlemail.com": "smtp.gmail.com", "yandex.ru": "smtp.yandex.ru",
         "ya.ru": "smtp.yandex.ru", "yandex.com": "smtp.yandex.ru", "mail.ru": "smtp.mail.ru", "bk.ru": "smtp.mail.ru",
         "inbox.ru": "smtp.mail.ru", "list.ru": "smtp.mail.ru", "outlook.com": "smtp-mail.outlook.com",
         "hotmail.com": "smtp-mail.outlook.com"}
APP_PW = {"smtp.mail.me.com": N_("account.apple.com → Вход и безопасность → Пароли приложений"),
          "smtp.gmail.com": N_("myaccount.google.com/apppasswords (нужна включённая двухэтапная проверка)"),
          "smtp.yandex.ru": N_("id.yandex.ru → Безопасность → Пароли приложений → Почта"),
          "smtp.mail.ru": N_("account.mail.ru → Безопасность → Пароли для внешних приложений"),
          "smtp-mail.outlook.com": N_("account.microsoft.com → Безопасность → Пароли приложений")}
IMAP = {"smtp-mail.outlook.com": "outlook.office365.com"}
SECRET_STEPS = {"mail_pass", "tg_keys", "tg_2fa", "hh_code"}   # и все key_<сервис> (aa/keys.py)   # сообщения на этих шагах бот удаляет из чата


def _send(text: str, buttons=None):
    return telegram.send(text, buttons)


def _ask(step: str, text: str) -> None:
    kv_set(db(), "await_edit", f"w:{step}")
    _send(text + tr("\n\nОтменить: /setup"))


def _skipped(con) -> set:
    return set(json.loads(kv_get(con, "setup_skipped", "") or "[]"))


def steps(force: bool = False) -> tuple[list[str], list]:
    """Шаги установки, которые ещё не сделаны: (описания, кнопки). force: и пропущенные раньше."""
    con = db()
    skipped = set() if force else _skipped(con)
    rows, lines = [], []
    from aa.profiles.facts_wizard import facts_is_example
    from aa.profiles.profile_wizard import criteria_is_example
    if facts_is_example() and "facts" not in skipped:
        lines.append(tr("👤 <b>О себе</b>: пришлите резюме (PDF или текстом), бот составит из него факты для писем работодателям. Без этого письма писать не из чего."))
        rows.append([(tr("👤 Прислать резюме"), "w:facts:"), (tr("Пропустить"), "w:skip:facts")])
    from aa.profiles import subscribe
    if not subscribe.consent() and "subs" not in skipped and os.environ.get("SMTP_PASSWORD"):
        lines.append(tr("📬 <b>Подписки на рассылки вакансий</b>: разрешите боту оформлять рассылки вакансий на ваш адрес на "
                        "подобранных площадках (/alerts find), вводя в форму почту и, если форма требует, имя и "
                        "фамилию. Бот не создаёт аккаунты и пароли, не проходит капчу, не "
                        "отмечает маркетинг и передачу данных партнёрам; политику конфиденциальности принимает, если без "
                        "неё рассылку не оформить; подтверждает подписку по ссылке из письма. Выключить: /alerts off."))
        rows.append([(tr("✅ Разрешаю"), "w:subs_on:"), (tr("Пропустить"), "w:skip:subs")])
    if criteria_is_example() and "profile" not in skipped:
        lines.append(tr("📝 <b>Что ищем</b>: шесть вопросов о работе, которую ищете. Из ответов бот составит критерии, по которым оценивает вакансии, и подскажет, где подписаться на рассылки вакансий."))
        rows.append([(tr("📝 Заполнить"), "w:profile:"), (tr("Пропустить"), "w:skip:profile")])
    if not _hh_ok() and "hh" not in skipped:
        lines.append(tr("🔑 <b>hh.ru</b>: поиск, отклики и ответы HR. Вход по номеру телефона и коду из SMS, если hh покажет капчу, пришлю её сюда."))
        rows.append([(tr("🔑 Войти в hh"), "w:hh:"), (tr("Пропустить"), "w:skip:hh")])
    if not os.environ.get("SMTP_PASSWORD") and "mail" not in skipped:
        lines.append(tr("📧 <b>Почта</b>: отклики на вакансии, где просят прислать резюме письмом, и чтение ответов работодателей. Нужен пароль приложения (не основной пароль), я подскажу, где его взять."))
        rows.append([(tr("📧 Подключить почту"), "w:mail:"), (tr("Пропустить"), "w:skip:mail")])
    tg_ready = (SECRETS / "tg_user.session").exists()
    if not tg_ready and "tg" not in skipped:
        lines.append(tr("✈️ <b>Ваш аккаунт Telegram</b>: писать рекрутерам из каналов с вакансиями от вашего имени (только по вашей кнопке или с auto_dm в config.toml). Нужны ключи с my.telegram.org и вход по QR."))
        rows.append([(tr("✈️ Подключить Telegram"), "w:tg:"), (tr("Пропустить"), "w:skip:tg")])
    from aa.profiles.facts_wizard import facts_is_example as _fe
    from aa.profiles.profile_wizard import criteria_is_example as _ce
    from aa.core import load_config
    if not _fe() and not _ce() and not load_config().get("mode", {}).get("live", False) and "live" not in skipped:
        lines.append(tr("🧪 <b>Пробный режим</b>: бот ищет, оценивает и пишет письма, но ничего не отправляет. "
                        "Посмотрите сводки и письма после первых поисков, затем включите боевой режим."))
        rows.append([(tr("🚀 Включить боевой режим"), "lv:ask:"), (tr("Позже"), "w:skip:live")])
    return lines, rows


def start(force: bool = False) -> None:
    """Установка: что ещё не подключено, по шагам."""
    lines, rows = steps(force)
    if not rows:
        _send(tr("🧰 <b>Установка завершена</b>: всё подключено. Пропущенное раньше: /setup all. Изменить язык, режим, "
                 "профиль и входы: «Настройка»."), [[(tr("⚙️ Настройка"), "mn:go:settings")]])
        return
    _send(tr("🧰 <b>Установка</b>\n\n") + "\n\n".join(lines), rows)


def settings() -> tuple[str, list]:
    """Настройка: то, что меняют после установки."""
    from aa.profiles import subscribe
    from aa.core import load_config
    live = bool(load_config().get("mode", {}).get("live", False))
    text = tr("⚙️ <b>Настройка</b>\nРежим: {p0} · подписки на рассылки ботом: {p1}",
              p0=tr("🚀 боевой") if live else tr("🧪 пробный"),
              p1=tr("разрешены") if subscribe.consent() else tr("не разрешены"))
    from aa.bot.screens import back
    from aa import llm
    rows = [[(tr("🌐 Язык"), "mn:lang:"), (tr("🚀 Режим"), "mn:live:")],
            [(tr("🧠 ИИ: {p0}", p0=llm.PROVIDER_NAMES[llm.provider()]), "mn:go:ai"), (tr("🔑 Аккаунты"), "mn:go:accounts")],
            back()]
    return text, rows


def accounts() -> tuple[str, list]:
    """Аккаунты и ключи: строка статуса и кнопка на каждый, в одном виде."""
    from aa import keys
    from aa.apply import mail
    from aa.apply import webforms
    from aa.scoring.salary import adzuna_key

    def site(name: str) -> bool | None:
        st = webforms.login_status(name)
        return st["ok"] if st else None

    # (название, назначение, подключено: True/False/None=не проверялось, кнопка, способ входа)
    items = [
        ("hh.ru", N_("отклики и ответы работодателей"), _hh_ok(), "w:hh:", N_("телефон и код из SMS")),
        (tr("Почта"), N_("письма работодателям, ответы, рассылки вакансий"), mail.configured(), "w:mail:",
         N_("адрес и пароль приложения")),
        ("Telegram", N_("сообщения рекрутёрам с вашего аккаунта"), (SECRETS / "tg_user.session").exists(), "w:tg:",
         N_("ключи my.telegram.org и QR")),
        ("SuperJob", N_("вакансии SuperJob"), bool(keys.get("superjob")), "w:key:superjob", N_("ключ API")),
        ("Adzuna", N_("вакансии за рубежом, платный"), bool(adzuna_key()), "w:adzuna:", N_("ключ API")),
        ("OpenAI", N_("ИИ вместо Claude, экспериментально"), bool(keys.get("openai")), "w:key:openai", N_("ключ API")),
        ("Gemini", N_("ИИ вместо Claude, экспериментально"), bool(keys.get("gemini")), "w:key:gemini", N_("ключ API")),
        (tr("Хабр Карьера"), N_("вакансии и отклики на Хабре"), site("habr"), "w:cookies:habr", N_("файл cookies")),
        ("getmatch", N_("вакансии и отклики на getmatch"), site("getmatch"), "w:gm_login:", N_("код из почты, бот входит сам")),
    ]
    lines = [tr("🔑 <b>Аккаунты</b>")]
    rows = []
    for name, purpose, ok, data, how in items:
        mark = "✅" if ok else ("❔" if ok is None else "—")
        extra = f" ({html.escape(os.environ.get('SMTP_USER', ''))})" if data == "w:mail:" and ok else ""
        lines.append(tr("{p0} <b>{p1}</b>: {p2}{p3}", p0=mark, p1=name, p2=tr(purpose), p3=extra))
        rows.append([(tr("{p0}: {p1}", p0=name, p1=tr("войти заново") if ok else tr("подключить ({p0})", p0=tr(how))), data)])
    lines.append(tr("\n✅ подключено · — не подключено · ❔ не проверялось"))
    rows.append([(tr("🔄 Проверить входы на сайты"), "w:sites_check:")])
    rows.append([(tr("◀ Назад"), "mn:go:settings")])
    return "\n".join(lines), rows


def _hh_ok() -> bool:
    try:
        from aa.apply import hh
        return hh.is_logged_in(hh.tool())
    except Exception:  # noqa: BLE001
        return False


def on_button(action: str, key: str) -> str:
    con = db()
    if action == "skip":
        kv_set(con, "setup_skipped", json.dumps(sorted(_skipped(con) | {key})))
        start()
        return tr("пропущено, подключить позже: /setup all")
    if action == "subs_on":
        import threading
        from aa.profiles import subscribe
        subscribe.set_consent(True)
        threading.Thread(target=subscribe.tick, daemon=True).start()
        return tr("✅ разрешено")
    if action == "profile":
        from aa.profiles import profile_wizard
        profile_wizard.start()
        return ""
    if action == "pre":   # профиль в работе или нет: плановый поиск и формы по нему
        from aa import profiles
        from aa.bot import screens
        profiles.set_enabled(key, key not in profiles.enabled(db()), db())
        text, rows = screens.profiles_view(db())
        _send(text, rows)
        return tr("готово")
    if action == "prs":   # переключить профиль (aa/profiles/__init__.py)
        from aa import profiles
        err = profiles.switch(key)
        if err:
            return err
        n = kv_get(db(), "profile_requeued", "0") or "0"
        _send(tr("👥 Активный профиль: <b>{p0}</b>. Со следующего поиска бот ищет и пишет письма по нему.", p0=html.escape(key))
              + (tr(" Вакансий за 30 дней, которые этот профиль ещё не оценивал: {p0}, их оценит ближайший запуск.", p0=n) if n != "0" else ""))
        return tr("переключено")
    if action == "prn":
        kv_set(db(), "await_edit", "w:pr_name")
        _send(tr("➕ Название нового профиля, например «сезонная работа». Он начнётся с ваших текущих фактов и стиля писем, а критерии и настройки поиска заполнит анкета."))
        return ""
    if action == "facts":
        from aa.profiles import facts_wizard
        facts_wizard.start()
        return ""
    if action.startswith("fx_"):
        from aa.profiles import facts_wizard
        return facts_wizard.on_button(action)
    if action.startswith("pf_"):
        from aa.profiles import profile_wizard
        return profile_wizard.on_button(action)
    if action == "cookies":   # вход на сайт через cookies (aa/bot/site_accounts.py)
        from aa.bot import site_accounts
        site_accounts.ask_cookies(key)
        return ""
    if action in ("gm_login", "sites_check"):
        import threading
        from aa.bot import site_accounts
        fn = site_accounts.login_getmatch if action == "gm_login" else site_accounts.check_all
        threading.Thread(target=fn, daemon=True).start()
        return tr("⏳ проверяю, до пары минут")
    if action == "adzuna":   # ключ Adzuna (платный): страны берутся из профиля
        from aa.scoring import salary
        from aa.core import load_config
        salary.ask_key([c for c in salary.targets(load_config(), db()) if c in salary.ADZUNA])
        return ""
    if action == "key":   # новый ключ API (aa/keys.py)
        from aa import keys
        keys.ask(key)
        return ""
    if action == "hh":
        _ask("hh_phone", tr("🔑 Пришлите номер телефона от аккаунта hh.ru (или почту, если входите по ней). hh пришлёт код, я попрошу его следующим сообщением."))
        return ""
    if action == "mail":
        _ask("mail_user", tr("📧 Пришлите адрес почты, с которой отправлять отклики."))
        return ""
    if action == "tg":
        _ask("tg_keys", tr("✈️ Ключи для входа в ваш аккаунт:\n1. Откройте my.telegram.org, войдите по номеру телефона (код придёт в Telegram).\n2. API development tools → создайте приложение (название любое, платформа Desktop).\n3. Пришлите сюда App api_id и App api_hash через пробел: «1234567 0123456789abcdef0123456789abcdef».\nСообщение с ключами я удалю из чата."))
        return ""
    if action == "qr":
        login_tg()
        return tr("показываю QR")
    return ""


def on_text(step: str, text: str) -> None:
    con = db()
    st = json.loads(kv_get(con, "setup_mail", "") or "{}")
    if step == "mail_user":
        user = text.strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", user):
            return _ask("mail_user", tr("Не похоже на адрес. Пришлите адрес вида name@example.com."))
        host = HOSTS.get(user.split("@")[1].lower(), "")
        kv_set(con, "setup_mail", json.dumps({"user": user, "host": host, "port": "587"}))
        if not host:
            return _ask("mail_host", tr("Не знаю SMTP-сервер этой почты. Пришлите его, как в настройках почты: «smtp.example.com» или «smtp.example.com:465»."))
        return _ask_password(host)
    if step == "mail_host":
        m = re.fullmatch(r"\s*([\w.-]+\.\w+)(?::(\d+))?\s*", text)
        if not m:
            return _ask("mail_host", tr("Не похоже на сервер. Пример: «smtp.example.com» или «smtp.example.com:465»."))
        st.update(host=m.group(1), port=m.group(2) or "587")
        kv_set(con, "setup_mail", json.dumps(st))
        return _ask_password(st["host"])
    if step == "mail_pass":
        return _check_mail(st, text.strip())
    if step == "mail_names":
        parts = [p.strip() for p in text.split("/")]
        set_env("SMTP_NAME_RU", parts[0])
        set_env("SMTP_NAME_EN", parts[1] if len(parts) > 1 and parts[1] else parts[0])
        _test_mail(st["user"])
        return start()
    if step == "tg_keys":
        m = re.fullmatch(r"\s*(\d{4,12})\s+([0-9a-fA-F]{32})\s*", text)
        if not m:
            return _ask("tg_keys", tr("Нужны два значения через пробел: api_id (цифры) и api_hash (32 символа)."))
        set_env("TG_API_ID", m.group(1))
        set_env("TG_API_HASH", m.group(2).lower())
        _send(tr("🔑 Ключи сохранены. Теперь вход в аккаунт по QR-коду: его нужно отсканировать телефоном, поэтому откройте этот чат на компьютере (или покажите QR на другом экране).\nTelegram на телефоне: Настройки → Устройства → Подключить устройство."),
              [[(tr("Показать QR"), "w:qr:")]])
        return None
    if step == "pr_name":
        from aa.profiles import profile_wizard
        from aa import profiles
        err = profiles.create(text)
        if err:
            _ask("pr_name", err)
            return None
        _send(tr("👥 Профиль «{p0}» создан и активен. Теперь анкета: что ищем в нём.", p0=html.escape(text.strip())))
        profile_wizard.start()
        return None
    if step.startswith("key_"):   # ключ бесплатного API (aa/keys.py)
        from aa import keys
        _send(keys.on_text(step[4:], text))
        return None
    if step.startswith("fx_"):   # факты о себе из резюме (aa/profiles/facts_wizard.py)
        from aa.profiles import facts_wizard
        return facts_wizard.on_text(step, text)
    if step.startswith("pf_"):   # анкета «что ищем» (aa/profiles/profile_wizard.py)
        from aa.profiles import profile_wizard
        return profile_wizard.on_answer(step, text)
    if step == "hh_phone":
        who = text.strip()
        digits = re.sub(r"\D", "", who)
        if "@" not in who and not 10 <= len(digits) <= 15:
            return _ask("hh_phone", tr("Не похоже на телефон или почту. Пример: «+7 999 123-45-67»."))
        subprocess.Popen([sys.executable, str(ROOT / "scripts" / "hh_login.py"), "--bot", who if "@" in who else digits],
                         cwd=ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return None
    if step == "hh_code":
        kv_set(con, "setup_hh_code", re.sub(r"\s", "", text))   # ждёт scripts/hh_login.py
        return None
    if step == "tg_2fa":
        kv_set(con, "setup_tg_2fa", text.strip())   # ждёт процесс входа (scripts/tg_login.py --bot)
        return None
    return None


def _ask_password(host: str) -> None:
    where = tr(APP_PW.get(host) or N_("в настройках безопасности вашей почты (раздел «Пароли приложений»)"))
    _ask("mail_pass", tr("🔑 Пришлите пароль приложения для почты. Где взять: {p0}.\nОсновной пароль от почты не подойдёт. Сообщение с паролем я удалю из чата.", p0=where))


def _check_mail(st: dict, password: str) -> None:
    from aa.apply import mail
    keys = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "IMAP_HOST")
    old = {k: os.environ.get(k) for k in keys}
    os.environ.update(SMTP_HOST=st["host"], SMTP_PORT=st["port"], SMTP_USER=st["user"], SMTP_PASSWORD=password)
    if st["host"] in IMAP:
        os.environ["IMAP_HOST"] = IMAP[st["host"]]
    try:
        mail.check_login()
    except Exception as e:  # noqa: BLE001
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return _ask("mail_pass", tr("Вход не удался ({p0}). Проверьте, что это пароль приложения, а не основной пароль, и пришлите ещё раз.", p0=type(e).__name__))
    for k in keys:
        if os.environ.get(k):
            set_env(k, os.environ[k])
    _ask("mail_names", tr("✅ Вход в почту работает. Как подписывать письма? Пришлите имя по-русски и латиницей через «/»: «Иван Петров / Ivan Petrov»."))
    return None


def _test_mail(user: str) -> None:
    from email.message import EmailMessage

    from aa.apply import mail
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = user, user, tr("AutoApply: почта подключена")
        msg.set_content(tr("Тестовое письмо. Отклики на почту и ответы работодателей теперь идут через бота."))
        s = mail.connect()
        s.send_message(msg)
        s.quit()
        _send(tr("📧 Почта подключена, тестовое письмо отправлено на {p0}.", p0=user))
    except Exception as e:  # noqa: BLE001
        _send(tr("📧 Почта сохранена, но тестовое письмо не ушло: {p0}.", p0=type(e).__name__))


def login_tg() -> None:
    """Вход в аккаунт Telegram по QR отдельным процессом: QR приходит в бот, пароль 2FA спрашивает бот."""
    subprocess.Popen([sys.executable, str(ROOT / "scripts" / "tg_login.py"), "--bot"], cwd=ROOT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def terminal() -> None:
    """python run.py setup: токен бота и владелец. Дальше настройка продолжается в боте."""
    import getpass
    import time

    import httpx
    print(tr("Шаг 1. Создайте бота: в Telegram откройте @BotFather, команда /newbot, имя любое.\nBotFather пришлёт токен вида 123456789:AA... (ввод не отображается)."))
    while True:
        token = getpass.getpass(tr("Токен бота: ")).strip()
        r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=30).json()
        if r.get("ok"):
            break
        print(tr("Telegram не принял токен, проверьте и введите ещё раз."))
    name = r["result"]["username"]
    set_env("TG_BOT_TOKEN", token)
    print(tr("\nШаг 2. Откройте @{p0} в Telegram и отправьте /start. Жду до 5 минут...", p0=name))
    offset, deadline = 0, time.time() + 300
    while time.time() < deadline:
        res = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates",
                        params={"offset": offset, "timeout": 30}, timeout=40).json()
        if res.get("error_code") == 409:   # бот уже запущен и сам забирает сообщения: /start он обработает сам
            print(tr("Бот уже запущен. Отправьте ему /start: первый написавший станет владельцем, дальше бот сам спросит про остальное."))
            return
        for u in res.get("result") or []:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            if (m.get("text") or "").startswith("/start") and m.get("chat", {}).get("type") == "private":
                set_env("TG_CHAT_ID", str(m["chat"]["id"]))
                httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": offset}, timeout=30)
                print(tr("Готово: владелец бота {p0} (id {p1}). Остальное бот спросит сам в чате.", p0=m['from'].get('first_name', ''), p1=m['chat']['id']))
                start(force=True)
                return
    print(tr("Сообщение /start не пришло. Запустите `python run.py setup` ещё раз."))
