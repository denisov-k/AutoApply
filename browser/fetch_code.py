"""Код или ссылка для входа на сайт из почты владельца (IMAP). Печатает только код или ссылку.

  python browser/fetch_code.py getmatch --since 1765400000          код из 4-8 цифр
  python browser/fetch_code.py example.com --link --since ...       ссылка для входа на этот сайт
  python browser/fetch_code.py greenhouse --alnum --since ...       код из букв и цифр (подтверждение отклика)

Почта единственный канал для входов: сайт получает ваш адрес из форм, письмо читает сервер.
IMAP с тем же адресом и паролем приложения, что SMTP (IMAP_HOST в .env, по умолчанию smtp.* → imap.*).
Смотрит только письма после --since, где сайт упомянут в отправителе или теме. Папки: входящие и спам.
Ждёт до 3 минут.
"""
import argparse
import email
import email.utils
import imaplib
import re
import sys
import time
from datetime import datetime, timezone
from email.header import decode_header, make_header
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import load_env  # noqa: E402
from aa.apply.mail import folders, imap, msg_text  # noqa: E402

CODE_RE = re.compile(r"(?<![\d#])(\d{4,8})(?!\d)")
NEAR_RE = re.compile(r"(?:код|code|пароль|password|pin)\D{0,40}?(?<!\d)(\d{4,8})(?!\d)", re.I)
LINK_RE = re.compile(r"https://[^\s\"'<>]+")
# Коды из букв и цифр (Greenhouse: 8 символов): токен 6-10 знаков, где есть и буква, и цифра, рядом со словом «code»
ALNUM_NEAR_RE = re.compile(r"(?:код|code)[^\n]{0,120}?(?<![A-Za-z0-9])(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])"
                           r"([A-Za-z0-9]{6,10})(?![A-Za-z0-9])", re.I | re.S)


def _pick(site: str, msg, link: bool, alnum: bool = False) -> str | None:
    subject = str(make_header(decode_header(msg.get("Subject", ""))))
    text = f"{subject}\n{msg_text(msg)}"
    if link:
        dom = site.lower()
        return next((u.rstrip(".,)") for u in LINK_RE.findall(text) if dom in u.lower()), None)
    m = (ALNUM_NEAR_RE.search(text) if alnum else None) or NEAR_RE.search(text) or CODE_RE.search(text)
    return m.group(1) if m else None


def from_mail(site: str, since: float, link: bool, alnum: bool = False) -> str | None:
    day = datetime.fromtimestamp(since, timezone.utc).strftime("%d-%b-%Y")
    with imap() as im:
        for folder in folders(im):
            try:
                if im.select(folder, readonly=True)[0] != "OK":
                    continue
            except imaplib.IMAP4.error:
                continue
            _, ids = im.search(None, f'(SINCE "{day}")')
            for i in reversed(((ids or [b""])[0] or b"").split()[-20:]):
                _, data = im.fetch(i, "(RFC822)")
                msg = email.message_from_bytes(data[0][1])
                when = email.utils.parsedate_to_datetime(msg["Date"]) if msg.get("Date") else None
                if when and when.timestamp() < since:
                    continue
                head = f"{make_header(decode_header(msg.get('From', '')))} {make_header(decode_header(msg.get('Subject', '')))}"
                if site.lower().split(".")[0] not in head.lower():
                    continue
                found = _pick(site, msg, link, alnum)
                if found:
                    return found
    return None


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("site", help="имя или домен сайта, как он подписывает письма (getmatch, example.com)")
    p.add_argument("--since", type=float, default=time.time() - 300)
    p.add_argument("--wait", type=int, default=180)
    p.add_argument("--link", action="store_true", help="искать ссылку для входа, а не код")
    p.add_argument("--check", action="store_true", help="только проверить вход в почту")
    p.add_argument("--alnum", action="store_true", help="код из букв и цифр (Greenhouse и т.п.)")
    a = p.parse_args()
    load_env()
    if a.check:
        from_mail("проверка-входа", time.time(), False)
        print("почта: вход по IMAP работает")
        return
    deadline = time.time() + a.wait
    while time.time() < deadline:
        try:
            found = from_mail(a.site, a.since, a.link, a.alnum)
        except Exception as e:  # noqa: BLE001
            print(f"почта: {type(e).__name__}: {e}"[:200], file=sys.stderr)
            found = None
        if found:
            print(found)
            return
        time.sleep(10)
    sys.exit(1)


if __name__ == "__main__":
    main()
