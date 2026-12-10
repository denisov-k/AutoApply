"""Код входа на сайт из Telegram владельца или из его почты. Печатает только код.

  python scripts/fetch_code.py getmatch --since 1765400000

Ищет свежие (после --since) сообщения, где упоминается сайт, и берёт из них 4-8 цифр.
Telegram: через сессию аккаунта владельца (scripts/tg_login.py). Почта: IMAP с тем же адресом и паролем
приложения, что SMTP (IMAP_HOST в .env, по умолчанию smtp.* → imap.*). Ждёт до 3 минут.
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
from aa.core import ROOT, load_env  # noqa: E402

CODE_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")


def from_telegram(site: str, since: float) -> str | None:
    from aa import tg_dm
    if not tg_dm.configured():
        return None
    lock = ROOT / "work" / "tg_dm.lock"
    for _ in range(20):   # сессия Telethon одна на процесс: ждём, пока рассылка рекрутёрам освободит её
        if not lock.exists() or time.time() - lock.stat().st_mtime > 3600:
            break
        time.sleep(3)
    with tg_dm.client() as c:
        for d in c.iter_dialogs(limit=30):
            if d.date and d.date.timestamp() < since:
                break
            name = f"{d.name} {getattr(d.entity, 'username', '') or ''}"
            for m in c.iter_messages(d, limit=3):
                if not m.date or m.date.timestamp() < since or m.out:
                    continue
                text = m.message or ""
                if site.lower() in (name + text).lower():
                    found = CODE_RE.search(text)
                    if found:
                        return found.group(1)
    return None


def from_mail(site: str, since: float) -> str | None:
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    host = os.environ.get("IMAP_HOST") or re.sub(r"^smtp\.", "imap.", os.environ.get("SMTP_HOST", ""))
    if not (user and pw and host):
        return None
    with imaplib.IMAP4_SSL(host, 993, timeout=40) as im:
        im.login(user, pw)
        im.select("INBOX", readonly=True)
        day = datetime.fromtimestamp(since, timezone.utc).strftime("%d-%b-%Y")
        _, ids = im.search(None, f'(SINCE "{day}")')
        for i in reversed(ids[0].split()[-20:]):
            _, data = im.fetch(i, "(RFC822)")
            msg = email.message_from_bytes(data[0][1])
            when = email.utils.parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
            if when and when.timestamp() < since:
                continue
            head = f"{make_header(decode_header(msg.get('From', '')))} {make_header(decode_header(msg.get('Subject', '')))}"
            if site.lower() not in head.lower():
                continue
            parts = [p for p in msg.walk() if p.get_content_type() in ("text/plain", "text/html")]
            for p in parts:
                body = (p.get_payload(decode=True) or b"").decode(p.get_content_charset() or "utf-8", "replace")
                body = re.sub(r"<[^>]+>|#[0-9a-fA-F]{3,6}\b", " ", body)
                found = CODE_RE.search(f"{msg.get('Subject', '')} {body}")
                if found:
                    return found.group(1)
    return None


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("site")
    p.add_argument("--since", type=float, default=time.time() - 300)
    p.add_argument("--wait", type=int, default=180)
    a = p.parse_args()
    load_env()
    deadline = time.time() + a.wait
    while time.time() < deadline:
        for src in (from_telegram, from_mail):
            try:
                code = src(a.site, a.since)
            except Exception as e:  # noqa: BLE001
                print(f"{src.__name__}: {type(e).__name__}: {e}"[:200], file=sys.stderr)
                code = None
            if code:
                print(code)
                return
        time.sleep(10)
    sys.exit(1)


if __name__ == "__main__":
    main()
