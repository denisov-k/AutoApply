"""Сводки: отчёт запуска и статистика воронки."""
from __future__ import annotations

import sqlite3


CHANNELS = (("hh", "hh"), ("Telegram", "tg"), ("Сайты", None))   # None = все остальные источники
GOOD = "('queued','scored','applied','tg_auto','tg_sending','mail_auto','mail_sending','done')"


def stats_text(con: sqlite3.Connection, days: int = 7) -> str:
    """Воронка за N дней в том же виде, что отчёт о прогоне: таблица по каналам, что ждёт владельца, ответы."""
    week = f"found_at > datetime('now','-{int(days)} days')"
    rows = []
    for name, src in CHANNELS:
        cond, arg = ("source=?", (src,)) if src else ("source NOT IN ('hh','tg')", ())

        def one(extra: str) -> int:
            return con.execute(f"SELECT count(*) FROM vacancies WHERE {cond} AND {extra}", arg).fetchone()[0]

        rows.append((name, one(week), one(f"{week} AND status IN {GOOD}"),
                     one(f"applied_at > datetime('now','-{int(days)} days') AND status IN ('applied','done')"),
                     one("status IN ('queued','scored','tg_auto','mail_auto')")))
    table = ["Канал     Найдено Подошло Ушло Ждёт   "]
    table += [f"{n:<9}{a:>8}{b:>8}{c:>5}{d:>5}" for n, a, b, c, d in rows]
    table.append(f"{'Итого':<9}" + "".join(f"{sum(r[i] for r in rows):>{w}}" for i, w in ((1, 8), (2, 8), (3, 5), (4, 5))))
    st = dict(con.execute("SELECT hh_state, count(*) FROM vacancies WHERE hh_state IS NOT NULL GROUP BY 1").fetchall())
    inv = st.get("invitation", 0) + st.get("interview", 0)
    fast = con.execute("SELECT count(*) FROM vacancies WHERE hh_state='discard' "
                       "AND (julianday(hh_state_at)-julianday(applied_at))*24 < 2").fetchone()[0]
    drafts = con.execute("SELECT count(*) FROM chat_replies WHERE status='pending'").fetchone()[0]
    lines = [f"📊 <b>Статистика за {days} дней</b>", "<pre>" + "\n".join(table) + "</pre>",
             "Найдено: все новые вакансии. Подошло: прошли оценку. Ушло: отклик отправлен. Ждёт: в очереди сейчас.",
             "\n<b>Ответы на hh</b>",
             f"Без ответа {st.get('response', 0)} · приглашений {inv} · отказов {st.get('discard', 0)}"
             + (f" (из них автоотказ в первые 2 часа: {fast})" if fast else "")]
    if drafts:
        lines.append(f"Ответов HR ждут вашего подтверждения: {drafts}")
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
