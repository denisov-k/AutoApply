"""Запись вакансий в базу: новая вакансия, дубль из другого источника, вакансия, найденная раньше другим профилем
(её забирает активный профиль). Профиль переписки hh."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

from aa.core import Vacancy, now_iso
from aa.profiles import OTHER_PROFILE, active


def chat_profile(con: sqlite3.Connection, vacancy: str, company: str) -> str:
    """Профиль переписки hh: чей поиск нашёл вакансию с этим названием и компанией; не нашли — активный."""
    r = con.execute("SELECT profile FROM vacancies WHERE source='hh' AND lower(title)=lower(?) AND lower(coalesce(company,''))=lower(?) "
                    "AND profile IS NOT NULL ORDER BY applied_at IS NULL, applied_at DESC LIMIT 1", (vacancy, company)).fetchone()
    return r[0] if r else active(con)


def claim(con: sqlite3.Connection, vid: str) -> bool:
    """Вакансию нашёл другой профиль, а теперь её нашёл поиск активного: поставить на оценку."""
    r = con.execute("SELECT status, status_reason FROM vacancies WHERE id=?", (vid,)).fetchone()
    if r and r[0] == "filtered" and r[1] == OTHER_PROFILE:
        con.execute("UPDATE vacancies SET status='new', status_reason=NULL, profile=? WHERE id=?", (active(con), vid))
        return True
    return False


def upsert_vacancy(con: sqlite3.Connection, v: Vacancy) -> bool:
    """Добавляет вакансию, если её ещё нет. Возвращает True для новой (и для найденной раньше другим профилем)."""
    exists = con.execute("SELECT 1 FROM vacancies WHERE id=?", (v.id,)).fetchone()
    if exists:
        return claim(con, v.id)
    # Дедуп между источниками: та же компания + то же название за последние 14 дней
    if v.company:
        dup = con.execute(
            "SELECT id FROM vacancies WHERE lower(company)=lower(?) AND lower(title)=lower(?) "
            "AND found_at > datetime('now','-14 days')",
            (v.company, v.title),
        ).fetchone()
        if dup:
            return claim(con, dup[0])
    d = asdict(v)
    d["extra"] = json.dumps(d["extra"], ensure_ascii=False)
    d["remote"] = None if v.remote is None else int(v.remote)
    d["found_at"] = now_iso()
    d["profile"] = active(con)
    cols = ",".join(d)
    con.execute(f"INSERT INTO vacancies({cols}) VALUES({','.join('?' * len(d))})", list(d.values()))
    return True
