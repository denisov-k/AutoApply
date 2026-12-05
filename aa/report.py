"""Сводки: отчёт запуска и статистика воронки."""
from __future__ import annotations

import sqlite3


def stats_text(con: sqlite3.Connection) -> str:
    def one(sql: str, *a) -> int:
        return con.execute(sql, a).fetchone()[0]

    week = "found_at > datetime('now','-7 days')"
    lines = ["📊 <b>Статистика за 7 дней</b>"]
    lines.append(f"Найдено: {one(f'SELECT count(*) FROM vacancies WHERE {week}')}")
    lines.append(f"Прошли ИИ-оценку (≥ порога): {one(f'SELECT count(*) FROM vacancies WHERE {week} AND status IN (\"queued\",\"applied\",\"done\")')}")
    lines.append(f"Откликов на hh: {one(f'SELECT count(*) FROM vacancies WHERE {week} AND status=\"applied\"')}")
    lines.append(f"Отправлено вручную (TG/LinkedIn/борды): {one(f'SELECT count(*) FROM vacancies WHERE {week} AND status=\"done\"')}")
    lines.append(f"В очереди на подтверждение: {one('SELECT count(*) FROM vacancies WHERE status=\"queued\"')}")
    inv = one(f"SELECT count(*) FROM vacancies WHERE {week} AND hh_state IN ('invitation','interview')")
    disc = one(f"SELECT count(*) FROM vacancies WHERE {week} AND hh_state='discard'")
    fast = one(f"SELECT count(*) FROM vacancies WHERE {week} AND hh_state='discard' "
               "AND (julianday(hh_state_at)-julianday(applied_at))*24 < 2")
    lines.append(f"hh: приглашений {inv}, отказов {disc} (из них автоотказ фильтра ≤2 ч: {fast})")
    by_src = con.execute(f"SELECT source, count(*) c FROM vacancies WHERE {week} GROUP BY source ORDER BY c DESC").fetchall()
    lines.append("Источники: " + ", ".join(f"{r['source']} {r['c']}" for r in by_src))
    return "\n".join(lines)


def incidents_text(con: sqlite3.Connection, days: int = 7, limit: int = 15) -> str:
    """Журнал инцидентов за N дней: сводка по категориям + последние записи. Для периодического разбора."""
    window = f"ts > datetime('now','-{int(days)} days')"
    total = con.execute(f"SELECT count(*) FROM incidents WHERE {window}").fetchone()[0]
    lines = [f"🧯 <b>Инциденты за {days} дн.</b> (всего {total})"]
    if not total:
        lines.append("Чисто — ни одного инцидента 🎉")
        return "\n".join(lines)
    by_cat = con.execute(
        f"SELECT category, severity, count(*) c, max(ts) last FROM incidents WHERE {window} "
        "GROUP BY category ORDER BY c DESC"
    ).fetchall()
    sev_icon = {"high": "🔴", "medium": "🟡", "low": "⚪"}
    lines.append("\n<b>По категориям:</b>")
    for r in by_cat:
        lines.append(f"{sev_icon.get(r['severity'], '•')} {r['category']}: {r['c']} (посл. {r['last'][:16]})")
    recent = con.execute(
        f"SELECT ts, category, source, message FROM incidents WHERE {window} ORDER BY ts DESC LIMIT {int(limit)}"
    ).fetchall()
    lines.append("\n<b>Последние:</b>")
    for r in recent:
        lines.append(f"{r['ts'][:16]} [{r['category']}/{r['source']}] {r['message'][:120]}")
    return "\n".join(lines)
