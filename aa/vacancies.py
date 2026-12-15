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


# ---------------------------------------------------------------- чтение и правка для бота и очереди

def get(con: sqlite3.Connection, rowid) -> sqlite3.Row | None:
    """Вакансия по номеру строки (так её называют кнопки бота: v<rowid>)."""
    return con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rowid,)).fetchone()


def set_letter(con: sqlite3.Connection, rowid, text: str) -> None:
    con.execute("UPDATE vacancies SET letter=? WHERE rowid=?", (text, rowid))
    con.commit()


SERVER_TRIES = 3   # = aa/apply/webforms.MAX_TRIES: после стольких попыток форма уходит владельцу


def server_sends(row) -> bool:
    """Форму отправит сервер сам (forms-auto): владельцу она не задача, пока сервер не сдался."""
    from aa.apply.route import apply_route
    if apply_route(row) != "form":
        return False
    ex = json.loads(row["extra"] or "{}")
    return not (ex.get("platform_apply") or ex.get("form_route") == "chrome" or ex.get("form_tries", 0) >= SERVER_TRIES
                or (ex.get("form_last") or {}).get("status") == "need_owner")


def _queued(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC, rowid").fetchall()


def owner_queue(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Очередь владельца (кроме hh и форм, которые сервер отправит сам): лучшие по оценке первыми."""
    return [r for r in _queued(con) if not server_sends(r)]


def server_queue(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Формы, которые сервер ещё пробует отправить сам."""
    return [r for r in _queued(con) if server_sends(r)]


def alerts_by_sender(con: sqlite3.Connection, since: str) -> dict[str, int]:
    """Вакансии из почтовых рассылок с даты since: отправитель рассылки → сколько вакансий."""
    out: dict[str, int] = {}
    for r in con.execute("SELECT extra FROM vacancies WHERE source='alert' AND found_at>?", (since,)):
        dom = json.loads(r["extra"] or "{}").get("alert_from", "?")
        out[dom] = out.get(dom, 0) + 1
    return out


def row_to_vac(r) -> Vacancy:
    return Vacancy(id=r["id"], source=r["source"], url=r["url"], title=r["title"], company=r["company"] or "",
                   salary_from=r["salary_from"], salary_to=r["salary_to"], currency=r["currency"],
                   salary_period=r["salary_period"] or "month", location=r["location"] or "",
                   remote=None if r["remote"] is None else bool(r["remote"]), description=r["description"] or "",
                   posted_at=r["posted_at"] or "", contact=r["contact"] or "", extra=json.loads(r["extra"] or "{}"))
