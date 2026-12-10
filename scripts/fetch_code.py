"""Код или ссылка для входа на сайт из почты владельца (IMAP). Печатает только код или ссылку.

  python scripts/fetch_code.py getmatch --since 1765400000          код из 4-8 цифр
  python scripts/fetch_code.py example.com --link --since ...       ссылка для входа на этот сайт

Почта единственный канал для входов: сайт получает ваш адрес из форм, письмо читает сервер.
IMAP с тем же адресом и паролем приложения, что SMTP (IMAP_HOST в .env, по умолчанию smtp.* → imap.*).
Смотрит только письма после --since, где сайт упомянут в отправителе или теме. Папки: входящие и спам.
Ждёт до 3 минут.
"""
import argparse
import email
import email.utils
import imaplib
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.header import decode_header, make_header
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import load_env  # noqa: E402

CODE_RE = re.compile(r"(?<![\d#])(\d{4,8})(?!\d)")
NEAR_RE = re.compile(r"(?:код|code|пароль|password|pin)\D{0,40}?(?<!\d)(\d{4,8})(?!\d)", re.I)
LINK_RE = re.compile(r"https://[^\s\"'<>]+")


def _text(msg) -> str:
    """Текст письма: сначала text/plain, иначе HTML без стилей, скриптов и тегов."""
    plain, html = [], []
    for p in msg.walk():
        ct = p.get_content_type()
        if ct not in ("text/plain", "text/html"):
            continue
        body = (p.get_payload(decode=True) or b"").decode(p.get_content_charset() or "utf-8", "replace")
        (plain if ct == "text/plain" else html).append(body)
    if plain:
        return "\n".join(plain)
    h = "\n".join(html)
    h = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", h)
    links = " ".join(re.findall(r'href="(https://[^"]+)"', h))   # ссылки из href, иначе теряются вместе с тегами
    return re.sub(r"<[^>]+>", " ", h) + " " + links


def _pick(site: str, msg, link: bool) -> str | None:
    subject = str(make_header(decode_header(msg.get("Subject", ""))))
    text = f"{subject}\n{_text(msg)}"
    if link:
        dom = site.lower()
        return next((u.rstrip(".,)") for u in LINK_RE.findall(text) if dom in u.lower()), None)
    m = NEAR_RE.search(text) or CODE_RE.search(text)
    return m.group(1) if m else None


def _folders(im) -> list[str]:
    """Входящие и спам: папка с флагом Junk (имя у каждого почтовика своё) или с именем Junk / Spam."""
    out = ["INBOX"]
    for line in im.list()[1] or []:
        line = line.decode(errors="replace")
        m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
        name = m.group(1) if m else ""
        if name and name != "INBOX" and (r"\Junk" in line or name.split("/")[-1].lower() in ("junk", "spam")):
            out.append(f'"{name}"')
    return out


def from_mail(site: str, since: float, link: bool) -> str | None:
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    host = os.environ.get("IMAP_HOST") or re.sub(r"^smtp\.", "imap.", os.environ.get("SMTP_HOST", ""))
    if not (user and pw and host):
        raise RuntimeError("нет почты: SMTP_USER / SMTP_PASSWORD / SMTP_HOST в .env (scripts/mail_setup.py)")
    day = datetime.fromtimestamp(since, timezone.utc).strftime("%d-%b-%Y")
    with imaplib.IMAP4_SSL(host, 993, timeout=40) as im:
        im.login(user, pw)
        for folder in _folders(im):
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
                found = _pick(site, msg, link)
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
    a = p.parse_args()
    load_env()
    if a.check:
        from_mail("проверка-входа", time.time(), False)
        print("почта: вход по IMAP работает")
        return
    deadline = time.time() + a.wait
    while time.time() < deadline:
        try:
            found = from_mail(a.site, a.since, a.link)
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
