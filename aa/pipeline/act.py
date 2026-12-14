"""Этап 4: отклики — hh бот отправляет сам в пределах лимита, остальное в очередь владельца; hh-копии вакансий из Telegram; карточки новых в бот."""
from __future__ import annotations

import json
import logging
from aa.scoring import brain
from aa.core import ROOT, Vacancy, db, in_work_hours, now_iso, set_status
from aa.apply.route import hh_link_id
from aa.i18n import tr
from aa.bot import queue as bot_queue
from aa.apply import original
from aa import hh
from aa.apply import tg_dm
from aa.vacancies import row_to_vac

log = logging.getLogger("aa.pipeline.act")


def apply_with_test(hh_tool, v: Vacancy, resume_id: str, letter: str, errors: list[str]) -> str:
    """Отклик на вакансию с тестом: вопросы → ИИ отвечает по профилю → отправка."""
    try:
        payload, questions, referer = hh.get_test(hh_tool, v.extra["hh_id"], resume_id, letter)
        answers = brain.answer_test(v.title, questions)
        (ROOT / "work" / f"test_{v.extra['hh_id']}.json").write_text(
            json.dumps({"questions": questions, "answers": answers}, ensure_ascii=False, indent=1), encoding="utf-8")
        return hh.submit_test(hh_tool, payload, questions, answers, referer)
    except Exception as e:  # noqa: BLE001
        log.warning("test %s: %s", v.id, e)
        return tr("error:тест: {p0}", p0=str(e)[:150])


def act(cfg: dict, stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    con = db()
    lim = cfg["limits"]
    resumes = {}
    if hh_tool is not None:
        try:
            resumes = hh.resume_map(hh_tool, cfg)
        except Exception as e:  # noqa: BLE001
            errors.append(f"hh резюме: {e}")
    applied = queued = with_test = 0
    hh_limit_hit = False
    rows = con.execute("SELECT * FROM vacancies WHERE status='scored' ORDER BY score DESC").fetchall()
    for r in rows:
        v = row_to_vac(r)
        if v.source == "tg":
            tgc = cfg["telegram"]
            user = tg_dm.recruiter_username(v.contact or (json.loads(r["brain"] or "{}").get("contact") or ""), v.extra.get("channel", ""))
            if tgc.get("auto_dm") and tg_dm.configured() and user and (r["score"] or 0) >= tgc.get("auto_dm_min_score", 65) and not dry:
                v.extra["dm_user"] = user
                con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
                set_status(con, v.id, "tg_auto", f"в очереди на сообщение @{user}")
                stats["tg_auto_queued"] = stats.get("tg_auto_queued", 0) + 1
            else:
                set_status(con, v.id, "queued", "")  # карточка в бот
                queued += 1
            continue
        if v.source != "hh":
            if not original.ensure_original(con, v):
                continue
            set_status(con, v.id, "queued", "")
            queued += 1
            continue
        # hh: всё отправляем сами. Не влезло в лимит запуска — остаётся 'scored' до следующего запуска.
        # Вне рабочих часов (МСК) не отправляем — ждёт запуска 11:00/16:00.
        if not in_work_hours(cfg):
            stats["hh_wait_hours"] = True
            continue
        if hh_tool is None or not resumes or hh_limit_hit or applied >= lim["max_auto_applies_per_run"]:
            continue
        if dry:
            continue
        resume_id = resumes.get(r["resume_variant"] or "B") or next(iter(resumes.values()))
        if v.extra.get("has_test"):
            res = apply_with_test(hh_tool, v, resume_id, r["letter"], errors)
        else:
            res = hh.apply(hh_tool, v.extra["hh_id"], resume_id, r["letter"])
            if res == "test":
                res = apply_with_test(hh_tool, v, resume_id, r["letter"], errors)
        if res == "ok":
            set_status(con, v.id, "applied", f"резюме {r['resume_variant']}" + (" + тест" if v.extra.get("has_test") else ""),
                       applied_at=now_iso())
            applied += 1
            with_test += bool(v.extra.get("has_test"))
        elif res == "limit":
            errors.append("hh: лимит откликов или капча без ответа, остальные уйдут в следующий запуск")
            hh_limit_hit = True
        elif res == "already":
            set_status(con, v.id, "filtered", "уже откликались")
        else:
            # Не смогли сами (например, анкета на внешнем сайте) — тогда уже карточка в бот
            set_status(con, v.id, "queued", f"автоотклик не прошёл: {res[:150]}")
            queued += 1
    stats["applied_with_test"] = with_test
    stats["applied"] = applied
    stats["queued"] = queued


def crossmatch_hh(cfg: dict, stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    """Вакансии из Telegram: ищем копию на hh и откликаемся там тоже.
    Есть личный рекрутер — пишем ему в TG (tg_dm) И откликаемся на hh-копию: два касания.
    Нет контакта — hh-копия единственный канал, вакансия становится 'applied'."""
    if hh_tool is None or dry or not in_work_hours(cfg):
        return
    con = db()
    resumes = hh.resume_map(hh_tool, cfg)
    done = 0
    rows = con.execute("SELECT * FROM vacancies WHERE source='tg' AND status IN ('queued','tg_auto','applied') "
                       "AND (extra NOT LIKE '%hh_checked%') AND found_at >= date('now','-14 day') "
                       "ORDER BY score DESC LIMIT 40").fetchall()
    for r in rows:
        v = row_to_vac(r)
        b = json.loads(r["brain"] or "{}")
        v.extra["hh_checked"] = True
        con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        it = None
        linked = hh_link_id(r)  # пост прямо ссылается на hh.ru/vacancy/<id>: копию искать не нужно
        if linked:
            try:
                it = hh.details(hh_tool, linked)
            except Exception as e:  # noqa: BLE001
                log.warning("hh link %s: %s", linked, e)
            if it and it.get("archived"):
                if r["status"] == "queued":
                    set_status(con, v.id, "rejected", f"вакансия на hh в архиве: https://hh.ru/vacancy/{linked}")
                continue
        if not it:
            company = (b.get("company") or "").split("(")[0].strip()
            if not company or "не раскрыт" in company.lower():
                continue
            it = hh.find_copy(hh_tool, company, b.get("title") or v.title)
        if not it:
            continue
        hv = hh.to_vacancy(it)
        via_tg = r["status"] != "queued"  # рекрутеру пишем/написали в TG — статус не трогаем, только помечаем hh
        if con.execute("SELECT 1 FROM vacancies WHERE id=? AND status='applied'", (hv.id,)).fetchone():
            if not via_tg:
                set_status(con, v.id, "done", f"уже откликнулись на hh: {hv.url}")
            continue
        res = hh.apply(hh_tool, it["id"], resumes.get(r["resume_variant"] or "B"), r["letter"] or "")
        if res == "test":
            res = apply_with_test(hh_tool, hh.enrich(hh_tool, hv), resumes.get(r["resume_variant"] or "B"), r["letter"] or "", errors)
        if res == "limit":
            break   # лимит или капча без ответа: остальные копии в следующий прогон
        if res in ("ok", "already"):
            if via_tg:
                v.extra["hh_copy"] = hv.url
                con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
                con.commit()
            else:
                set_status(con, v.id, "applied", f"откликнулся на копию в hh: {hv.url}", applied_at=now_iso())
            done += 1
    stats["tg_via_hh"] = done


def push_queue(cfg: dict, stats: dict) -> None:
    con = db()
    # Вакансии не с hh (Telegram и сайты) не шлём по одной: одно меню на прогон, листается кнопками (/queue).
    new = con.execute("SELECT id FROM vacancies WHERE status='queued' AND source!='hh' AND tg_message_id IS NULL").fetchall()
    sent = 0
    if new:
        mid = bot_queue.send_menu(tr("🆕 Новых в очереди: {p0}\n", p0=len(new)))
        if mid:
            con.executemany("UPDATE vacancies SET tg_message_id=? WHERE id=?", [(mid, r["id"]) for r in new])
            con.commit()
            sent = len(new)
    stats["cards_sent"] = sent
    stats["manual_waiting"] = con.execute(
        "SELECT count(*) FROM vacancies WHERE status='queued' AND source!='hh'").fetchone()[0]
