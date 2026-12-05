"""Вход в ваш аккаунт Telegram (для писем рекрутерам). QR-код рисуется прямо в терминале.

Запуск: .venv/bin/python scripts/tg_login.py
Telegram на телефоне: Настройки > Устройства > Подключить устройство > отсканировать QR.
Сессия сохраняется в secrets/tg_user.session. Не запускайте одну сессию в двух местах одновременно.
"""
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import load_env  # noqa: E402

load_env()
from aa import tg_dm  # noqa: E402
from telethon import errors  # noqa: E402

if not tg_dm.configured():
    sys.exit("Нет TG_API_ID / TG_API_HASH в .env (получить на https://my.telegram.org)")

import qrcode  # noqa: E402

with tg_dm.client() as c:
    if not c.is_user_authorized():
        while True:
            qr = c.qr_login()
            q = qrcode.QRCode(border=1)
            q.add_data(qr.url)
            q.print_ascii(invert=True)
            print("\nTelegram на телефоне: Настройки > Устройства > Подключить устройство, отсканируйте код.\n")
            try:
                qr.wait(timeout=110)
                break
            except errors.SessionPasswordNeededError:
                c.sign_in(password=getpass.getpass("Пароль двухэтапной проверки: "))
                break
            except TimeoutError:
                print("Код устарел, показываю новый...")
    me = c.get_me()
    print(f"Готово: вошли как {me.first_name} (@{me.username})")
