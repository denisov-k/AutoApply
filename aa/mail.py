"""Отклики на почту: письмо из карточки с PDF-резюме, с почтового ящика владельца (SMTP).

Настройка: scripts/mail_setup.py (спрашивает адрес и пароль приложения, пишет в .env).
Письмо уходит только после кнопки «Отправить письмо» в меню бота, в любое время суток (в течение 15 минут).
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .core import EMAIL_RE, db, now_iso, set_status

log = logging.getLogger("aa.mail")
MAX_PER_TICK = 3  # писем за один проход watch (каждые 15 минут)


def configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"))


def _connect() -> smtplib.SMTP:
    host, port = os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=40)
    else:
        s = smtplib.SMTP(host, port, timeout=40)
        s.starttls(context=ctx)
    s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    return s


def check_login() -> None:
    """Проверка адреса и пароля без отправки письма. Бросает исключение, если вход не удался."""
    _connect().quit()


def recipient(row) -> str | None:
    """Адрес из поста: первый e-mail в контактах вакансии."""
    brain = json.loads(row["brain"] or "{}")
    m = EMAIL_RE.search(f"{row['contact'] or ''} {brain.get('contact') or ''}")
    return m.group(0).rstrip(".,;") if m else None


def build(row, to: str) -> EmailMessage:
    from .tg_dm import resume_for
    en = (row["lang"] or "").lower().startswith("en")
    brain = json.loads(row["brain"] or "{}")
    title = (brain.get("title") or row["title"] or "").strip()[:120]
    sender = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    name = os.environ.get("SMTP_NAME_EN" if en else "SMTP_NAME_RU") or ""
    msg = EmailMessage()
    msg["From"] = formataddr((name, sender))
    msg["To"] = to
    msg["Bcc"] = sender  # копия себе: SMTP не кладёт письмо в «Отправленные»
    msg["Subject"] = (f"Application: {title}" if en else f"Отклик на вакансию: {title}") if title else ("Job application" if en else "Отклик на вакансию")
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(row["letter"] or "")
    pdf, pdf_name = resume_for(row["lang"])
    if pdf:
        msg.add_attachment(pdf.read_bytes(), maintype="application", subtype="pdf", filename=pdf_name)
    return msg


def queue(con, row) -> str:
    """Кнопка «Отправить письмо» в меню: ставит вакансию в очередь на отправку почтой."""
    if not configured():
        return "❌ почта не настроена (scripts/mail_setup.py)"
    to = recipient(row)
    if not to:
        return "❌ в посте нет адреса почты"
    if not (row["letter"] or "").strip():
        return "❌ у вакансии нет письма"
    extra = json.loads(row["extra"] or "{}")
    extra["mail_to"] = to
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), row["id"]))
    set_status(con, row["id"], "mail_auto", f"в очереди на письмо {to}")
    con.commit()
    return f"📧 в очереди: {to}"


def send_pending(cfg: dict, stats: dict, errors: list[str]) -> None:
    """Отправляет письма из очереди 'mail_auto' (вызывается из watch и run). Часы не ограничены: почта никого не будит."""
    if not configured():
        return
    con = db()
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='mail_auto' ORDER BY score DESC LIMIT ?", (MAX_PER_TICK,)).fetchall()
    if not rows:
        return
    from . import bot
    try:
        smtp = _connect()
    except Exception as e:  # noqa: BLE001
        errors.append(f"почта: вход не удался ({type(e).__name__})")
        bot.alert_once("smtp_login", "⚠️ Не удалось войти в почту для отправки откликов. Проверьте пароль приложения: scripts/mail_setup.py")
        return
    bot.alert_clear("smtp_login")
    sent = 0
    try:
        for r in rows:
            to = json.loads(r["extra"] or "{}").get("mail_to") or recipient(r)
            # захват строки: watch и run могут идти одновременно
            cur = con.execute("UPDATE vacancies SET status='mail_sending' WHERE id=? AND status='mail_auto'", (r["id"],))
            con.commit()
            if cur.rowcount == 0 or not to:
                continue
            try:
                smtp.send_message(build(r, to))
            except Exception as e:  # noqa: BLE001
                set_status(con, r["id"], "queued", f"письмо на {to} не ушло: {type(e).__name__}: {e}"[:300])
                errors.append(f"почта {to}: {type(e).__name__}")
                continue
            set_status(con, r["id"], "applied", f"написал на почту {to}", applied_at=now_iso())
            sent += 1
            title = (json.loads(r["brain"] or "{}").get("title") or r["title"] or "")[:100]
            bot.send(f"📧 Отправил письмо на {bot._e(to)}: {bot._e(title)}")
            time.sleep(5)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass
    stats["mail_sent"] = stats.get("mail_sent", 0) + sent
