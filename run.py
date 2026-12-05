"""autoapply — точка входа.

  python run.py run [--dry-run] [--only hh,tg,...]   полный цикл: сбор → ИИ → отклики → чаты → отчёт
  python run.py collect [--only ...]                 только сбор (проверка источников)
  python run.py bot                                  бот: кнопки и команды (держать запущенным)
  python run.py stats                                статистика в консоль
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
import time

try:  # консоль Windows (cp1251) падает на эмодзи в сводке
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aa import boards, bot, brain, filters  # noqa: E402
from aa.core import (ROOT, Vacancy, db, in_work_hours, load_config, load_env, log_incident, now_iso,  # noqa: E402
                     set_status, setup_logging, upsert_vacancy)
from aa.report import incidents_text, stats_text  # noqa: E402

log = setup_logging()
LOCK = ROOT / "work" / "run.lock"


def _pid_alive(pid: str) -> bool:
    """Lock от упавшего процесса (обрыв сети, сон ноутбука) не должен блокировать следующие прогоны."""
    try:
        pid_i = int(pid)
    except ValueError:
        return False
    if os.name == "nt":
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid_i}", "/NH"], capture_output=True, text=True, errors="replace").stdout
        return str(pid_i) in out
    try:
        os.kill(pid_i, 0)
        return True
    except OSError:
        return False
ALL_SOURCES = ["hh", "remotive", "remoteok", "wwr", "himalayas", "habr", "linkedin", "tg"]


def row_to_vac(r) -> Vacancy:
    return Vacancy(id=r["id"], source=r["source"], url=r["url"], title=r["title"], company=r["company"] or "",
                   salary_from=r["salary_from"], salary_to=r["salary_to"], currency=r["currency"],
                   salary_period=r["salary_period"] or "month", location=r["location"] or "",
                   remote=None if r["remote"] is None else bool(r["remote"]), description=r["description"] or "",
                   posted_at=r["posted_at"] or "", contact=r["contact"] or "", extra=json.loads(r["extra"] or "{}"))


# ---------------------------------------------------------------- 1. сбор

def collect(cfg: dict, sources: list[str], stats: dict, errors: list[str], hh_tool) -> None:
    con = db()
    days = cfg["limits"]["lookback_days"]
    b = cfg["boards"]
    gens = {
        "remotive": lambda: boards.remotive(days) if b.get("remotive") else iter(()),
        "remoteok": lambda: boards.remoteok(days) if b.get("remoteok") else iter(()),
        "wwr": lambda: boards.weworkremotely(days) if b.get("weworkremotely") else iter(()),
        "himalayas": lambda: boards.himalayas(days) if b.get("himalayas") else iter(()),
        "habr": lambda: boards.habr(b.get("habr_queries", []), days) if b.get("habr") else iter(()),
        "linkedin": lambda: boards.linkedin(b.get("linkedin_queries", []), min(days, 2)) if b.get("linkedin") else iter(()),
        "tg": lambda: boards.telegram(boards.tg_channels(cfg), cfg["telegram"].get("lookback_days", days), cfg["telegram"]["max_posts_per_channel"]),
    }
    if "hh" in sources:
        from aa import hh
        if hh_tool is None:
            errors.append("hh: нет авторизации — выполните вход (см. README)")
        else:
            gens["hh"] = lambda: (hh.to_vacancy(it) for it in hh.search(hh_tool, cfg))
    for src in sources:
        if src not in gens:
            continue
        fetched = new = 0
        try:
            for v in gens[src]():
                fetched += 1
                if upsert_vacancy(con, v):
                    new += 1
            con.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{src}: {type(e).__name__}: {str(e)[:200]}")
            log.exception("collect %s", src)
        stats.setdefault("fetched", {})[src] = fetched
        stats.setdefault("new", {})[src] = new
        if fetched == 0 and not (src == "tg" and not boards.tg_channels(cfg)):
            errors.append(f"{src}: 0 вакансий — возможно, источник сломался")


# ---------------------------------------------------------------- 2. предфильтр + детали

def prefilter_and_enrich(cfg: dict, stats: dict, hh_tool) -> None:
    con = db()
    rows = con.execute("SELECT * FROM vacancies WHERE status='new' ORDER BY found_at DESC").fetchall()
    passed = 0
    for r in rows:
        v = row_to_vac(r)
        ok, reason = filters.prefilter(v, cfg)
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        try:
            if v.source == "hh" and hh_tool is not None:
                from aa import hh
                v = hh.enrich(hh_tool, v)
                if v.extra.get("archived"):
                    set_status(con, v.id, "filtered", "архивная")
                    continue
                if "got_response" in (v.extra.get("relations") or []):
                    set_status(con, v.id, "filtered", "уже откликались")
                    continue
            elif v.source == "linkedin" and v.extra.get("needs_details"):
                v = boards.linkedin_details(v)
            elif v.source == "habr" and v.extra.get("needs_details"):
                v = boards.habr_details(v)
        except Exception as e:  # noqa: BLE001
            log.warning("enrich %s: %s", v.id, e)
        ok, reason = filters.prefilter(v, cfg)  # вилка могла появиться в деталях
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        con.execute("UPDATE vacancies SET description=?, salary_from=?, salary_to=?, currency=?, extra=?, status='ready' WHERE id=?",
                    (v.description, v.salary_from, v.salary_to, v.currency, json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        passed += 1
    stats["prefilter_passed"] = passed
    stats["prefilter_total"] = len(rows)


# ---------------------------------------------------------------- 3. ИИ-оценка

def score(cfg: dict, stats: dict, errors: list[str]) -> None:
    con = db()
    lim = cfg["limits"]
    rows = con.execute("SELECT * FROM vacancies WHERE status='ready' ORDER BY "
                       "CASE source WHEN 'hh' THEN 0 WHEN 'tg' THEN 1 ELSE 2 END, found_at DESC").fetchall()
    rows = rows[: lim["brain_batch_size"] * lim["max_brain_batches"]]  # hh и tg идут первыми
    scored = 0
    for i in range(0, len(rows), lim["brain_batch_size"]):
        batch = [row_to_vac(r) for r in rows[i:i + lim["brain_batch_size"]]]
        try:
            results = brain.score_batch(batch, tag=f"score{i // lim['brain_batch_size']}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"ИИ-оценка: {type(e).__name__}: {str(e)[:200]}")
            log.exception("brain")
            break
        for v, res in zip(batch, results):
            s = int(res.get("score") or 0)
            need = lim["min_score_no_salary"] if res.get("salary_ok") == "unknown" else lim["min_score_apply"]
            if v.source == "tg":
                need = cfg["telegram"].get("min_score", need)
            good = bool(res.get("is_vacancy", True)) and s >= need and res.get("salary_ok") != "no" and (res.get("letter") or "").strip()
            con.execute("UPDATE vacancies SET score=?, verdict=?, resume_variant=?, lang=?, letter=?, brain=?, status=?, status_reason=? WHERE id=?",
                        (s, "go" if good else "no", res.get("resume_variant") or "B", res.get("lang") or "ru",
                         res.get("letter") or "", json.dumps(res, ensure_ascii=False),
                         "scored" if good else "rejected", "" if good else (res.get("reason") or "")[:300], v.id))
            scored += 1
        con.commit()
    stats["scored"] = scored


# ---------------------------------------------------------------- 4. отклики и очередь

def apply_with_test(hh_tool, v: Vacancy, resume_id: str, letter: str, errors: list[str]) -> str:
    """Отклик на вакансию с тестом: вопросы → ИИ отвечает по профилю → отправка."""
    from aa import hh
    try:
        payload, questions, referer = hh.get_test(hh_tool, v.extra["hh_id"], resume_id, letter)
        answers = brain.answer_test(v.title, questions)
        (ROOT / "work" / f"test_{v.extra['hh_id']}.json").write_text(
            json.dumps({"questions": questions, "answers": answers}, ensure_ascii=False, indent=1), encoding="utf-8")
        return hh.submit_test(hh_tool, payload, questions, answers, referer)
    except Exception as e:  # noqa: BLE001
        log.warning("test %s: %s", v.id, e)
        return f"error:тест: {str(e)[:150]}"


def act(cfg: dict, stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    con = db()
    lim = cfg["limits"]
    resumes = {}
    if hh_tool is not None:
        from aa import hh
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
            from aa import tg_dm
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
        from aa import hh
        resume_id =resumes.get(r["resume_variant"] or "B") or next(iter(resumes.values()))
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
    from aa import hh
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
    # В бот шлём карточки ТОЛЬКО по вакансиям из Telegram-каналов. Остальное — счётчиком в сводке и по /manual.
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source='tg' AND tg_message_id IS NULL "
                       "ORDER BY score DESC LIMIT ?", (cfg["limits"]["max_queue_per_run"],)).fetchall()
    sent = 0
    for r in rows:
        text, buttons = bot.vacancy_card(r)
        mid = bot.send(text, buttons)
        if mid:
            con.execute("UPDATE vacancies SET tg_message_id=? WHERE id=?", (mid, r["id"]))
            con.commit()
            sent += 1
        time.sleep(0.5)
    stats["cards_sent"] = sent
    stats["manual_waiting"] = con.execute(
        "SELECT count(*) FROM vacancies WHERE status='queued' AND source NOT IN ('tg')").fetchone()[0]


# ---------------------------------------------------------------- 5. чаты hh

def chats(stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    if hh_tool is None:
        return
    from aa import hh
    con = db()
    try:
        pending = hh.pending_chats(hh_tool)
    except Exception as e:  # noqa: BLE001
        errors.append(f"чаты hh: {type(e).__name__}: {str(e)[:200]}")
        # 23.11: этот шаг молча падал с 11.11 две недели. Теперь громкий алерт в бот, не чаще раза в 6 часов.
        from aa.core import kv_get, kv_set
        if time.time() - float(kv_get(con, "chats_fail_alert", "0") or 0) > 6 * 3600:
            kv_set(con, "chats_fail_alert", str(time.time()))
            bot.send("🚨 <b>Автоответы HR на hh не работают</b>: " + bot._e(str(e)[:300])
                     + ". Переписки копятся без ответа, напишите Claude в бот или в терминал.")
        return
    fresh = [c for c in pending if not con.execute(
        "SELECT 1 FROM chat_replies WHERE chat_id=? AND message_id=?", (c["chat_id"], c["message_id"])).fetchone()]
    stats["chats_new"] = len(fresh)
    if not fresh:
        return

    def save(c: dict, answer: str, status: str) -> None:
        con.execute("INSERT OR REPLACE INTO chat_replies VALUES(?,?,?,?,?,?,?,NULL)",
                    (c["chat_id"], c["message_id"], f"{c['vacancy']} — {c['company']}", c["history"], answer, status, now_iso()))
        con.commit()

    # Отвечаем сами и живым HR, и HR-ботам: владельцу уведомление, что ответили.
    # Человеку передаём только оффер, документы, большое тестовое (needs_human). Пишем только в рабочие часы.
    todo = fresh if in_work_hours(load_config(), "chat_hours_msk") else []
    stats["chats_human"] = len([c for c in fresh if not c["is_bot"]])
    if not todo:
        return
    try:
        answers = {a.get("chat_id"): a for a in brain.answer_chats(todo)}
    except Exception as e:  # noqa: BLE001
        errors.append(f"ИИ-ответы в чатах: {e}")
        return
    auto = 0
    for c in todo:
        a = answers.get(c["chat_id"]) or {}
        answer = (a.get("answer") or "").strip()
        if a.get("form_url"):
            queue_form(a["form_url"], f"{c['vacancy']} — {c['company']}")
        if bool(a.get("needs_human")) or dry:
            save(c, answer, "alerted")
            alert_chat(hh_tool, c, f"🙋 <b>Нужен ваш ответ</b>: {bot._e(a.get('why') or '')}")
            continue
        if not answer:
            save(c, "", "noreply")      # автоответ «изучим резюме» и т.п.
            continue
        try:
            hh.send_chat(hh_tool, c["chat_id"], answer)
            save(c, answer, "sent")
            auto += 1
            if not c["is_bot"]:
                last = c["history"].rsplit("\n", 1)[-1][-600:]
                bot.send(f"🤖 <b>Ответил HR</b>: {bot._e(c['vacancy'])} — {bot._e(c['company'])}\n\n"
                         f"<i>{bot._e(last)}</i>\n\n➡️ {bot._e(answer[:900])}")
        except Exception as e:  # noqa: BLE001
            if "no_invitation" in str(e) or "not_allowed" in str(e):
                save(c, answer, "noreply")   # после отказа hh не даёт писать: молча пропускаем
                continue
            save(c, answer, "alerted")
            errors.append(f"отправка в чат {c['chat_id']}: {e}")
    stats["chats_auto"] = auto


def queue_form(url: str, title: str) -> None:
    """Анкеты по ссылкам от HR — в очередь Chrome-пачки (work/forms_queue.json)."""
    import json
    p = ROOT / "work" / "forms_queue.json"
    q = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    if not any(x["url"] == url for x in q):
        q.append({"url": url, "title": title, "at": now_iso(), "done": False})
        p.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
        bot.send(f"📝 HR прислал анкету: {bot._e(title)}\nЗаполню через Chrome в ближайшую пачку.")


def alert_chat(hh_tool, c: dict, head: str) -> None:
    from aa import hh
    link = hh.chat_link(hh_tool, c["chat_id"])
    last = c["history"].rsplit("\n", 1)[-1] if c["history"] else ""
    text = (f"{head}\n<b>{bot._e(c['vacancy'])}</b> — {bot._e(c['company'])}\n\n"
            f"<i>{bot._e(last[-1200:])}</i>\n\n💬 <a href=\"{bot._e(link)}\">Открыть чат</a> · "
            f"<a href=\"https://hh.ru/applicant/negotiations\">Все отклики</a>")
    key = f"{c['chat_id']}:{c['message_id']}"
    bot.send(text, [[("✍️ Черновик ответа", f"c:draft:{key}"), ("👌 Отвечу сам", f"c:skip:{key}")]])


# ---------------------------------------------------------------- 6. статусы откликов hh

def track(stats: dict, errors: list[str], hh_tool) -> None:
    if hh_tool is None:
        return
    from aa import hh
    con = db()
    changed = {"invitation": 0, "discard": 0}
    try:
        for n in hh.negotiations(hh_tool):
            vid = f"hh:{(n.get('vacancy') or {}).get('id')}"
            state = (n.get("state") or {}).get("id", "")
            row = con.execute("SELECT hh_state FROM vacancies WHERE id=?", (vid,)).fetchone()
            if row is None or row["hh_state"] == state:
                continue
            con.execute("UPDATE vacancies SET hh_state=?, hh_state_at=? WHERE id=?", (state, n.get("updated_at") or now_iso(), vid))
            if state in changed:
                changed[state] += 1
            if state in ("invitation", "interview"):
                v = n.get("vacancy") or {}
                bot.send(f"🎉 <b>Приглашение на собеседование!</b>\n<b>{bot._e(v.get('name'))}</b> — "
                         f"{bot._e((v.get('employer') or {}).get('name'))}\n\n"
                         f"🔗 <a href=\"{bot._e(v.get('alternate_url'))}\">Вакансия</a> · "
                         f"<a href=\"https://hh.ru/applicant/negotiations\">Отклики и чат</a>\n"
                         "Ответ «готов в любое время, предложите слот» система отправит в чат сама, если HR спросит.")
        con.commit()
    except Exception as e:  # noqa: BLE001
        errors.append(f"статусы hh: {e}")
    stats["hh_new_invitations"] = changed["invitation"]
    stats["hh_new_discards"] = changed["discard"]


# ---------------------------------------------------------------- запуск

def summary(stats: dict, errors: list[str], dry: bool, took: float) -> str:
    new = stats.get("new", {})
    lines = [f"🤖 <b>autoapply{' (DRY-RUN)' if dry else ''}</b> — {int(took // 60)} мин",
             "Новые: " + (", ".join(f"{k} {v}" for k, v in new.items() if v) or "нет"),
             f"Прошли предфильтр: {stats.get('prefilter_passed', 0)} из {stats.get('prefilter_total', 0)} · оценено ИИ: {stats.get('scored', 0)}",
             f"✅ Откликов на hh: {stats.get('applied', 0)} (с тестом {stats.get('applied_with_test', 0)}) · 📥 на подтверждение: {stats.get('queued', 0)} · карточек TG: {stats.get('cards_sent', 0)}"]
    if stats.get("tg_auto_queued") or stats.get("dm_sent"):
        lines.append(f"✈️ Telegram: в очередь на автосообщение {stats.get('tg_auto_queued', 0)}, отправлено {stats.get('dm_sent', 0)}")
    if stats.get("tg_via_hh"):
        lines.append(f"🔁 Вакансии из Telegram, найденные и отправленные через hh: {stats['tg_via_hh']}")
    if stats.get("manual_waiting"):
        lines.append(f"🌍 LinkedIn/борды: подходящих {stats['manual_waiting']} — список по /manual")
    if stats.get("chats_need_you"):
        items = "\n".join(f"• {bot._e(x)}" for x in stats["chats_need_you"][:10])
        lines.append("🙋 <b>Ответьте сами в чатах hh</b> (https://hh.ru/applicant/negotiations):\n" + items)
    if stats.get("chats_new"):
        lines.append(f"💬 Чаты hh: новых {stats['chats_new']}, отвечено автоматически {stats.get('chats_auto', 0)}")
    if stats.get("hh_new_invitations") or stats.get("hh_new_discards"):
        lines.append(f"📨 hh: новых приглашений {stats.get('hh_new_invitations', 0)}, отказов {stats.get('hh_new_discards', 0)}")
    if errors:
        lines.append("\n⚠️ <b>Проблемы:</b>\n" + "\n".join(f"• {bot._e(e)}" for e in errors[:12]))
    return "\n".join(lines)


def cmd_run(args) -> None:
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600 and _pid_alive(LOCK.read_text().strip()):
        log.warning("уже идёт другой запуск (%s)", LOCK)
        return
    LOCK.write_text(str(os.getpid()))
    t0 = time.time()
    stats: dict = {}
    errors: list[str] = []
    cfg = load_config()
    if not cfg.get("mode", {}).get("live", False):
        args.dry_run = True
    sources = args.only.split(",") if args.only else ALL_SOURCES
    con = db()
    run_id = con.execute("INSERT INTO runs(started_at) VALUES(?)", (now_iso(),)).lastrowid
    con.commit()
    crash_tb: str | None = None
    try:
        try:
            bot.process_updates()
        except Exception as e:  # noqa: BLE001
            log.warning("bot updates: %s", e)
        hh_tool = None
        if "hh" in sources:
            from aa import hh
            t = hh.tool()
            hh_tool = t if hh.is_logged_in(t) else None
        collect(cfg, sources, stats, errors, hh_tool)
        if args.cmd == "run":
            prefilter_and_enrich(cfg, stats, hh_tool)
            score(cfg, stats, errors)
            act(cfg, stats, errors, hh_tool, args.dry_run)
            crossmatch_hh(cfg, stats, errors, hh_tool, args.dry_run)
            push_queue(cfg, stats)
            chats(stats, errors, hh_tool, args.dry_run)
            if not args.dry_run:
                from aa import tg_dm
                tg_dm.send_pending(cfg, stats, errors)
            track(stats, errors, hh_tool)
    except Exception as e:  # noqa: BLE001
        errors.append(f"сбой запуска: {e}")
        crash_tb = traceback.format_exc()
        log.error(crash_tb)
    finally:
        took = time.time() - t0
        text = summary(stats, errors, args.dry_run, took)
        print(text)
        if args.cmd == "run":
            bot.send(text)
        con.execute("UPDATE runs SET finished_at=?, stats=?, errors=? WHERE id=?",
                    (now_iso(), json.dumps(stats, ensure_ascii=False), json.dumps(errors, ensure_ascii=False), run_id))
        con.commit()
        for e in errors:  # структурированный журнал инцидентов для разбора и улучшений
            ctx = crash_tb if e.startswith("сбой запуска") else None
            try:
                log_incident(con, e, run_id=run_id, context=ctx)
            except Exception:  # noqa: BLE001
                log.exception("log_incident")
        LOCK.unlink(missing_ok=True)


def cmd_watch(args) -> None:
    """Быстрая проверка раз в 15 минут: приглашения и новые сообщения в чатах hh → сразу в Telegram."""
    lock = ROOT / "work" / "watch.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3600:
        return
    lock.write_text(str(os.getpid()))
    stats: dict = {}
    errors: list[str] = []
    try:
        cfg = load_config()
        dry = not cfg.get("mode", {}).get("live", False)
        from aa import hh
        t = hh.tool()
        if not hh.is_logged_in(t):
            return
        chats(stats, errors, t, dry)
        track(stats, errors, t)
        if not dry:
            try:
                from aa import followups
                followups.run_hh(cfg, stats, errors, t, dry)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: напоминания: {e}")
            try:
                n = hh.touch_resumes(t)
                if n:
                    log.info("watch: подняли резюме в поиске: %s", n)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: поднять резюме: {e}")
            from aa import tg_dm
            tg_dm.send_pending(cfg, stats, errors)
        if errors:
            log.warning("watch: %s", errors)
    finally:
        if errors:
            con = db()
            for e in errors:
                try:
                    log_incident(con, e, source="watch")
                except Exception:  # noqa: BLE001
                    log.exception("log_incident")
        lock.unlink(missing_ok=True)


def main() -> None:
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["run", "collect", "bot", "stats", "watch", "incidents"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--only", default="")
    args = p.parse_args()
    if args.cmd in ("run", "collect"):
        cmd_run(args)
    elif args.cmd == "watch":
        cmd_watch(args)
    elif args.cmd == "bot":
        bot.serve_forever()
    elif args.cmd == "stats":
        print(stats_text(db()))
    elif args.cmd == "incidents":
        print(incidents_text(db()))


if __name__ == "__main__":
    main()
