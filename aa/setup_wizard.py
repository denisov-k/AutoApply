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

from .core import ROOT, SECRETS, db, kv_get, kv_set, set_env

HOSTS = {"icloud.com": "smtp.mail.me.com", "me.com": "smtp.mail.me.com", "mac.com": "smtp.mail.me.com",
         "gmail.com": "smtp.gmail.com", "googlemail.com": "smtp.gmail.com", "yandex.ru": "smtp.yandex.ru",
         "ya.ru": "smtp.yandex.ru", "yandex.com": "smtp.yandex.ru", "mail.ru": "smtp.mail.ru", "bk.ru": "smtp.mail.ru",
         "inbox.ru": "smtp.mail.ru", "list.ru": "smtp.mail.ru", "outlook.com": "smtp-mail.outlook.com",
         "hotmail.com": "smtp-mail.outlook.com"}
APP_PW = {"smtp.mail.me.com": "account.apple.com → Вход и безопасность → Пароли приложений",
          "smtp.gmail.com": "myaccount.google.com/apppasswords (нужна включённая двухэтапная проверка)",
          "smtp.yandex.ru": "id.yandex.ru → Безопасность → Пароли приложений → Почта",
          "smtp.mail.ru": "account.mail.ru → Безопасность → Пароли для внешних приложений",
          "smtp-mail.outlook.com": "account.microsoft.com → Безопасность → Пароли приложений"}
IMAP = {"smtp-mail.outlook.com": "outlook.office365.com"}
SECRET_STEPS = {"mail_pass", "tg_keys", "tg_2fa", "hh_code"}   # и все key_<сервис> (aa/keys.py)   # сообщения на этих шагах бот удаляет из чата


def _send(text: str, buttons=None):
    from . import bot
    return bot.send(text, buttons)


def _ask(step: str, text: str) -> None:
    kv_set(db(), "await_edit", f"w:{step}")
    _send(text + "\n\nОтменить: /setup")


def _skipped(con) -> set:
    return set(json.loads(kv_get(con, "setup_skipped", "") or "[]"))


def start(force: bool = False) -> None:
    """Что ещё не подключено, с кнопками. force: показать и пропущенное раньше."""
    con = db()
    skipped = set() if force else _skipped(con)
    rows, lines = [], []
    from .facts_wizard import facts_is_example
    from .profile_wizard import criteria_is_example
    if facts_is_example() and "facts" not in skipped:
        lines.append("👤 <b>О себе</b>: пришлите резюме (PDF или текстом), бот составит из него факты для писем "
                     "работодателям. Без этого письма писать не из чего.")
        rows.append([("👤 Прислать резюме", "w:facts:"), ("Пропустить", "w:skip:facts")])
    if criteria_is_example() and "profile" not in skipped:
        lines.append("📝 <b>Что ищем</b>: шесть вопросов о работе, которую ищете. Из ответов бот составит критерии, "
                     "по которым оценивает вакансии, и подскажет, где подписаться на рассылки вакансий.")
        rows.append([("📝 Заполнить", "w:profile:"), ("Пропустить", "w:skip:profile")])
    if not _hh_ok() and "hh" not in skipped:
        lines.append("🔑 <b>hh.ru</b>: поиск, отклики и ответы HR. Вход по номеру телефона и коду из SMS, "
                     "если hh покажет капчу, пришлю её сюда.")
        rows.append([("🔑 Войти в hh", "w:hh:"), ("Пропустить", "w:skip:hh")])
    if not os.environ.get("SMTP_PASSWORD") and "mail" not in skipped:
        lines.append("📧 <b>Почта</b>: отклики на вакансии, где просят прислать резюме письмом, и чтение ответов "
                     "работодателей. Нужен пароль приложения (не основной пароль), я подскажу, где его взять.")
        rows.append([("📧 Подключить почту", "w:mail:"), ("Пропустить", "w:skip:mail")])
    tg_ready = (SECRETS / "tg_user.session").exists()
    if not tg_ready and "tg" not in skipped:
        lines.append("✈️ <b>Ваш аккаунт Telegram</b>: писать рекрутерам из каналов с вакансиями от вашего имени "
                     "(только по вашей кнопке или с auto_dm в config.toml). Нужны ключи с my.telegram.org и вход по QR.")
        rows.append([("✈️ Подключить Telegram", "w:tg:"), ("Пропустить", "w:skip:tg")])
    if not rows:
        _send("⚙️ Всё подключено" + (" (пропущенное можно подключить: /setup all)" if skipped else "") + ".")
        return
    _send("⚙️ <b>Настройка</b>\n\n" + "\n\n".join(lines), rows)


def _hh_ok() -> bool:
    try:
        from . import hh
        return hh.is_logged_in(hh.tool())
    except Exception:  # noqa: BLE001
        return False


def on_button(action: str, key: str) -> str:
    con = db()
    if action == "skip":
        kv_set(con, "setup_skipped", json.dumps(sorted(_skipped(con) | {key})))
        start()
        return "пропущено, подключить позже: /setup all"
    if action == "profile":
        from . import profile_wizard
        profile_wizard.start()
        return ""
    if action == "prs":   # переключить профиль (aa/profiles.py)
        from . import profiles
        err = profiles.switch(key)
        if err:
            return err
        n = kv_get(db(), "profile_requeued", "0") or "0"
        _send(f"👥 Активный профиль: <b>{html.escape(key)}</b>. Со следующего поиска бот ищет и пишет письма по нему."
              + (f" Вакансий за 30 дней, которые этот профиль ещё не оценивал: {n}, их оценит ближайший запуск." if n != "0" else ""))
        return "переключено"
    if action == "prn":
        kv_set(db(), "await_edit", "w:pr_name")
        _send("➕ Название нового профиля, например «сезонная работа». Он начнётся с ваших текущих фактов и стиля писем, "
              "а критерии и настройки поиска заполнит анкета.")
        return ""
    if action == "facts":
        from . import facts_wizard
        facts_wizard.start()
        return ""
    if action.startswith("fx_"):
        from . import facts_wizard
        return facts_wizard.on_button(action)
    if action.startswith("pf_"):
        from . import profile_wizard
        return profile_wizard.on_button(action)
    if action == "hh":
        _ask("hh_phone", "🔑 Пришлите номер телефона от аккаунта hh.ru (или почту, если входите по ней). "
             "hh пришлёт код, я попрошу его следующим сообщением.")
        return ""
    if action == "mail":
        _ask("mail_user", "📧 Пришлите адрес почты, с которой отправлять отклики.")
        return ""
    if action == "tg":
        _ask("tg_keys", "✈️ Ключи для входа в ваш аккаунт:\n"
             "1. Откройте my.telegram.org, войдите по номеру телефона (код придёт в Telegram).\n"
             "2. API development tools → создайте приложение (название любое, платформа Desktop).\n"
             "3. Пришлите сюда App api_id и App api_hash через пробел: «1234567 0123456789abcdef0123456789abcdef».\n"
             "Сообщение с ключами я удалю из чата.")
        return ""
    if action == "qr":
        login_tg()
        return "показываю QR"
    return ""


def on_text(step: str, text: str) -> None:
    con = db()
    st = json.loads(kv_get(con, "setup_mail", "") or "{}")
    if step == "mail_user":
        user = text.strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", user):
            return _ask("mail_user", "Не похоже на адрес. Пришлите адрес вида name@example.com.")
        host = HOSTS.get(user.split("@")[1].lower(), "")
        kv_set(con, "setup_mail", json.dumps({"user": user, "host": host, "port": "587"}))
        if not host:
            return _ask("mail_host", "Не знаю SMTP-сервер этой почты. Пришлите его, как в настройках почты: "
                                     "«smtp.example.com» или «smtp.example.com:465».")
        return _ask_password(host)
    if step == "mail_host":
        m = re.fullmatch(r"\s*([\w.-]+\.\w+)(?::(\d+))?\s*", text)
        if not m:
            return _ask("mail_host", "Не похоже на сервер. Пример: «smtp.example.com» или «smtp.example.com:465».")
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
            return _ask("tg_keys", "Нужны два значения через пробел: api_id (цифры) и api_hash (32 символа).")
        set_env("TG_API_ID", m.group(1))
        set_env("TG_API_HASH", m.group(2).lower())
        _send("🔑 Ключи сохранены. Теперь вход в аккаунт по QR-коду: его нужно отсканировать телефоном, поэтому "
              "откройте этот чат на компьютере (или покажите QR на другом экране).\n"
              "Telegram на телефоне: Настройки → Устройства → Подключить устройство.",
              [[("Показать QR", "w:qr:")]])
        return None
    if step == "pr_name":
        from . import profile_wizard, profiles
        err = profiles.create(text)
        if err:
            _ask("pr_name", err)
            return None
        _send(f"👥 Профиль «{html.escape(text.strip())}» создан и активен. Теперь анкета: что ищем в нём.")
        profile_wizard.start()
        return None
    if step.startswith("key_"):   # ключ бесплатного API (aa/keys.py)
        from . import keys
        _send(keys.on_text(step[4:], text))
        return None
    if step.startswith("fx_"):   # факты о себе из резюме (aa/facts_wizard.py)
        from . import facts_wizard
        return facts_wizard.on_text(step, text)
    if step.startswith("pf_"):   # анкета «что ищем» (aa/profile_wizard.py)
        from . import profile_wizard
        return profile_wizard.on_answer(step, text)
    if step == "hh_phone":
        who = text.strip()
        digits = re.sub(r"\D", "", who)
        if "@" not in who and not 10 <= len(digits) <= 15:
            return _ask("hh_phone", "Не похоже на телефон или почту. Пример: «+7 999 123-45-67».")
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
    where = APP_PW.get(host, "в настройках безопасности вашей почты (раздел «Пароли приложений»)")
    _ask("mail_pass", f"🔑 Пришлите пароль приложения для почты. Где взять: {where}.\n"
                      "Основной пароль от почты не подойдёт. Сообщение с паролем я удалю из чата.")


def _check_mail(st: dict, password: str) -> None:
    from . import mail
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
        return _ask("mail_pass", f"Вход не удался ({type(e).__name__}). Проверьте, что это пароль приложения, "
                                 "а не основной пароль, и пришлите ещё раз.")
    for k in keys:
        if os.environ.get(k):
            set_env(k, os.environ[k])
    _ask("mail_names", "✅ Вход в почту работает. Как подписывать письма? Пришлите имя по-русски и латиницей "
                       "через «/»: «Иван Петров / Ivan Petrov».")
    return None


def _test_mail(user: str) -> None:
    from email.message import EmailMessage

    from . import mail
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = user, user, "AutoApply: почта подключена"
        msg.set_content("Тестовое письмо. Отклики на почту и ответы работодателей теперь идут через бота.")
        s = mail._connect()
        s.send_message(msg)
        s.quit()
        _send(f"📧 Почта подключена, тестовое письмо отправлено на {user}.")
    except Exception as e:  # noqa: BLE001
        _send(f"📧 Почта сохранена, но тестовое письмо не ушло: {type(e).__name__}.")


def login_tg() -> None:
    """Вход в аккаунт Telegram по QR отдельным процессом: QR приходит в бот, пароль 2FA спрашивает бот."""
    subprocess.Popen([sys.executable, str(ROOT / "scripts" / "tg_login.py"), "--bot"], cwd=ROOT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def terminal() -> None:
    """python run.py setup: токен бота и владелец. Дальше настройка продолжается в боте."""
    import getpass
    import time

    import httpx
    print("Шаг 1. Создайте бота: в Telegram откройте @BotFather, команда /newbot, имя любое.\n"
          "BotFather пришлёт токен вида 123456789:AA... (ввод не отображается).")
    while True:
        token = getpass.getpass("Токен бота: ").strip()
        r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=30).json()
        if r.get("ok"):
            break
        print("Telegram не принял токен, проверьте и введите ещё раз.")
    name = r["result"]["username"]
    set_env("TG_BOT_TOKEN", token)
    print(f"\nШаг 2. Откройте @{name} в Telegram и отправьте /start. Жду до 5 минут...")
    offset, deadline = 0, time.time() + 300
    while time.time() < deadline:
        res = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates",
                        params={"offset": offset, "timeout": 30}, timeout=40).json()
        if res.get("error_code") == 409:   # бот уже запущен и сам забирает сообщения: /start он обработает сам
            print("Бот уже запущен. Отправьте ему /start: первый написавший станет владельцем, "
                  "дальше бот сам спросит про остальное.")
            return
        for u in res.get("result") or []:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            if (m.get("text") or "").startswith("/start") and m.get("chat", {}).get("type") == "private":
                set_env("TG_CHAT_ID", str(m["chat"]["id"]))
                httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": offset}, timeout=30)
                print(f"Готово: владелец бота {m['from'].get('first_name', '')} (id {m['chat']['id']}). "
                      "Остальное бот спросит сам в чате.")
                start(force=True)
                return
    print("Сообщение /start не пришло. Запустите `python run.py setup` ещё раз.")
