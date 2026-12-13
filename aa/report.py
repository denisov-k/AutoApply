"""Сводки: отчёт запуска и статистика воронки."""
from __future__ import annotations

import sqlite3
from aa.i18n import N_, tr


CHANNELS = (("hh", "hh"), ("Telegram", "tg"), (N_("Сайты"), None))   # None = все остальные источники
GOOD = "('queued','scored','applied','tg_auto','tg_sending','mail_auto','mail_sending','done')"


def stats_text(con: sqlite3.Connection, days: int = 7) -> str:
    """Один отчёт за N дней: воронка и исходы откликов по каналам, исходы по оценке ИИ, что ждёт владельца."""
    from aa.insights import MIN_INVITES, outcomes
    from aa import profiles
    since = f"datetime('now','-{int(days)} days')"
    res = outcomes(con, days)
    pcond, parg = profiles.mine(con)
    rows = []
    for name, src in CHANNELS:
        name = tr(name)
        cond, arg = ("source=?", (src,)) if src else ("source NOT IN ('hh','tg')", ())
        cond, arg = f"{cond} AND {pcond}", (*arg, *parg)

        def one(extra: str) -> int:
            return con.execute(f"SELECT count(*) FROM vacancies WHERE {cond} AND {extra}", arg).fetchone()[0]

        mine = [x for x in res if (x["source"] == src if src else x["source"] not in ("hh", "tg"))]
        rows.append((name, one(f"found_at > {since}"), one(f"found_at > {since} AND status IN {GOOD}"), len(mine),
                     sum(x["result"] == "invite" for x in mine), sum(x["result"] == "reject" for x in mine),
                     one("status IN ('queued','scored','tg_auto','mail_auto')")))
    widths = (6, 6, 5, 6, 6, 5)
    table = [f"{tr('Канал'):<9}" + "".join(f"{h:>{w}}" for h, w in zip(
        (tr("Найд"), tr("Подош"), tr("Откл"), tr("Пригл"), tr("Отказ"), tr("Ждёт")), widths))]
    table += [f"{r[0][:8]:<9}" + "".join(f"{v:>{w}}" for v, w in zip(r[1:], widths)) for r in rows]
    table.append(f"{tr('Итого'):<9}" + "".join(f"{sum(r[i + 1] for r in rows):>{w}}" for i, w in enumerate(widths)))
    who = ""
    if len(set(profiles.names()) | {profiles.active(con)}) > 1:
        who = tr(" · профиль «{p0}»", p0=profiles.active(con).replace("<", "&lt;"))
    lines = [tr("📊 <b>Статистика за {p0} дней</b>", p0=days) + who, "<pre>" + "\n".join(table) + "</pre>",
             tr("Найд: новые вакансии. Подош: прошли оценку. Откл: отклик отправлен. Пригл / Отказ: ответы на эти "
                "отклики. Ждёт: в очереди сейчас.")]
    if res:
        buckets = {}
        for x in res:
            b = "80+" if x["score"] >= 80 else ("70-79" if x["score"] >= 70 else "60-69" if x["score"] >= 60 else "<60")
            g = buckets.setdefault(b, [0, 0, 0])
            g[0] += 1
            g[1] += x["result"] == "invite"
            g[2] += x["result"] == "reject"
        sc = [f"{tr('Оценка'):<9}{tr('Откл'):>5}{tr('Пригл'):>6}{tr('Отказ'):>6}"]
        sc += [f"{b:<9}{g[0]:>5}{g[1]:>6}{g[2]:>6}" for b, g in sorted(buckets.items(), key=lambda kv: "80+ 70-79 60-69 <60".split().index(kv[0]))]
        # «<» экранируется после выравнивания: иначе «&lt;» считался бы в ширину строки и сдвигал колонки
        lines += ["", tr("<b>По оценке ИИ</b>"), "<pre>" + "\n".join(sc).replace("<", "&lt;") + "</pre>"]
        unknown = sum(x["result"] == "unknown" for x in res)
        if unknown:
            lines.append(tr("Исход неизвестен у {p0} откликов: формы и Telegram редко сообщают результат.", p0=unknown))
        fast = con.execute("SELECT count(*) FROM vacancies WHERE hh_state='discard' AND applied_at > " + since +
                           f" AND (julianday(hh_state_at)-julianday(applied_at))*24 < 2 AND {pcond}", parg).fetchone()[0]
        if fast:
            lines.append(tr("Автоотказ на hh в первые 2 часа: {p0}.", p0=fast))
        invites = sum(x["result"] == "invite" for x in res)
        if invites < MIN_INVITES:
            lines.append(tr("Советы, что поправить в критериях, появятся с {p0} приглашений (сейчас {p1}).",
                            p0=MIN_INVITES, p1=invites))
    drafts = con.execute(f"SELECT count(*) FROM chat_replies WHERE status='pending' AND {pcond}", parg).fetchone()[0]
    if drafts:
        lines.append(tr("\nОтветов HR ждут вашего подтверждения: {p0}", p0=drafts))
    return "\n".join(lines)


def incidents_text(con: sqlite3.Connection, days: int = 7, limit: int = 15) -> str:
    """Журнал инцидентов за N дней: сводка по категориям + последние записи. Для периодического разбора."""
    window = f"ts > datetime('now','-{int(days)} days')"
    total = con.execute(f"SELECT count(*) FROM incidents WHERE {window}").fetchone()[0]
    lines = [tr("🧯 <b>Инциденты за {p0} дн.</b> (всего {p1})", p0=days, p1=total)]
    if not total:
        lines.append(tr("Чисто — ни одного инцидента 🎉"))
        return "\n".join(lines)
    by_cat = con.execute(
        f"SELECT category, severity, count(*) c, max(ts) last FROM incidents WHERE {window} "
        "GROUP BY category ORDER BY c DESC"
    ).fetchall()
    sev_icon = {"high": "🔴", "medium": "🟡", "low": "⚪"}
    lines.append(tr("\n<b>По категориям:</b>"))
    for r in by_cat:
        lines.append(tr("{p0} {p1}: {p2} (посл. {p3})", p0=sev_icon.get(r['severity'], '•'), p1=r['category'], p2=r['c'], p3=r['last'][:16]))
    recent = con.execute(
        f"SELECT ts, category, source, message FROM incidents WHERE {window} ORDER BY ts DESC LIMIT {int(limit)}"
    ).fetchall()
    lines.append(tr("\n<b>Последние:</b>"))
    for r in recent:
        lines.append(f"{r['ts'][:16]} [{r['category']}/{r['source']}] {r['message'][:120]}")
    return "\n".join(lines)
