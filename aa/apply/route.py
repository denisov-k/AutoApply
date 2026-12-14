"""Маршрут отклика на вакансию: hh (бот сам), dm (рекрутёру в Telegram), form (сайт), email, none."""
from __future__ import annotations

import json
import re

from aa.apply.tg_dm import recruiter_username


HH_LINK_RE = re.compile(r"hh\.ru/vacancy/(\d+)")


def hh_link_id(row) -> str | None:
    """Номер вакансии hh, если пост из Telegram ссылается на hh.ru/vacancy/<id>."""
    extra = json.loads(row["extra"] or "{}")
    m = HH_LINK_RE.search(f"{extra.get('apply_url') or ''} {row['contact'] or ''} {row['description'] or ''}")
    return m.group(1) if m else None


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def apply_route(row) -> str:
    """Как откликаться на вакансию: hh (сам бот), dm (рекрутёру в Telegram), form (сайт, очередь /forms),
    email (почта из поста), none (способ не найден, смотреть пост)."""
    if row["source"] == "hh":
        return "hh"
    if row["source"] != "tg":
        ex = json.loads(row["extra"] or "{}")
        return "email" if ex.get("apply_email") else "form"   # источник дал почту для отклика (trudvsem)
    extra = json.loads(row["extra"] or "{}")
    brain = json.loads(row["brain"] or "{}") if "brain" in row.keys() else {}
    contact = f"{row['contact'] or ''} {brain.get('contact') or ''}"
    if recruiter_username(contact, extra.get("channel", "")):
        return "dm"
    if hh_link_id(row):
        return "hh"  # пост ведёт на hh.ru: бот откликнется сам через hh (crossmatch_hh)
    if extra.get("apply_url"):
        return "form"
    if EMAIL_RE.search(contact):
        return "email"
    return "none"
