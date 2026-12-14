"""Конвейер поиска: сбор → предфильтр и детали → ИИ-оценка → отклики и очередь → чаты hh → статусы → отчёт.

Запуск из командной строки: run.py run / collect / watch (aa/pipeline.cmd_run, cmd_watch). Каждый включённый
профиль проходит конвейер по очереди (profiles.for_each_enabled).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import traceback

from aa.scoring import brain, filters
from aa.core import ROOT, pid_alive, Vacancy, db, in_work_hours, load_config, log_incident, now_iso, set_status
from aa.apply.route import hh_link_id
from aa.vacancies import upsert_vacancy
from aa.i18n import tr
from aa.collectors.registry import NAMES as ALL_SOURCES   # порядок сбора из реестра источников
from aa import telegram
from aa.bot import queue as bot_queue
from aa.collectors import registry
from aa.collectors import by_country
from aa.apply import original
from aa.scoring import triage
from aa.apply import hh
from aa.apply import tg_dm
from aa.core import kv_get, kv_set
from aa.bot import router as bot_router
from aa.apply import hh_chats
from aa import report

log = logging.getLogger("aa")
LOCK = ROOT / "work" / "run.lock"


def row_to_vac(r) -> Vacancy:
    return Vacancy(id=r["id"], source=r["source"], url=r["url"], title=r["title"], company=r["company"] or "",
                   salary_from=r["salary_from"], salary_to=r["salary_to"], currency=r["currency"],
                   salary_period=r["salary_period"] or "month", location=r["location"] or "",
                   remote=None if r["remote"] is None else bool(r["remote"]), description=r["description"] or "",
                   posted_at=r["posted_at"] or "", contact=r["contact"] or "", extra=json.loads(r["extra"] or "{}"))


# ---------------------------------------------------------------- 1. сбор

def collect(cfg: dict, sources: list[str], stats: dict, errors: list[str], hh_tool) -> None:
    """Сбор по реестру источников (aa/collectors/registry.py)."""
    con = db()
    b = dict(cfg["boards"])
    for src in by_country.auto(cfg, con):   # источники по стране пользователя, если не выключены явно
        b.setdefault(src, True)
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=b, hh_tool=hh_tool)
    for name in sources:
        s = registry.get(name)
        if not s or not s.collect or not registry.enabled(s, ctx):
            continue   # выключенные источники не попадают в отчёт
        if name == "hh" and hh_tool is None:
            errors.append("hh: нет авторизации — войдите заново: /setup → «Войти в hh»")
            continue
        fetched = new = 0
        try:
            for v in s.collect(ctx):
                fetched += 1
                if upsert_vacancy(con, v):
                    new += 1
            con.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:200]}")
            log.exception("collect %s", name)
        stats.setdefault("fetched", {})[name] = fetched
        stats.setdefault("new", {})[name] = new
        if fetched == 0 and registry.has_key(s) and not s.filters_inside:   # без ключа или всё отсеяно фильтром ролей: не поломка
            errors.append(f"{name}: 0 вакансий — возможно, источник сломался")


# ---------------------------------------------------------------- 2. предфильтр + детали

def _to_original(con, v) -> bool:
    """Ссылка агрегатора или закрытого сайта: найти оригинал у работодателя (aa/apply/original.py). False: не нашёлся,
    вакансия снята (у работодателя её нет, скорее всего закрыта или только у агентства)."""
    if not original.needed(v):
        return True
    url = original.resolve(v)
    if url is None:   # проверить не удалось: форму откроет браузер владельца (Claude in Chrome), там видно, жива ли
        v.extra["form_route"] = "chrome"
        con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
        return True
    if not url:
        set_status(con, v.id, "skipped", "у работодателя этой вакансии нет: скорее всего закрыта или только у агентства")
        return False
    v.extra.update(apply_url=url, original_from=v.extra.get("apply_url") or v.url)
    for k in ("form_route", "form_last", "form_tries", "platform_apply"):
        v.extra.pop(k, None)
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
    return True


def prefilter_and_enrich(cfg: dict, stats: dict, hh_tool) -> None:
    con = db()
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=cfg.get("boards", {}), hh_tool=hh_tool)
    rows = con.execute("SELECT * FROM vacancies WHERE status='new' ORDER BY found_at DESC").fetchall()
    use_triage = triage.enabled(cfg)
    passed, cands = 0, []
    for r in rows:   # бесплатные проверки: работодатели, стоп-слова, вилка (и регулярка, если разбор выключен)
        v = row_to_vac(r)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        cands.append(v)
    if use_triage and cands:   # названия смотрит модель (aa/scoring/triage.py); не ответила: регулярка title_include
        kept = triage.keep(cands)
        if kept is None:
            kept = {v.id for v in cands if filters.prefilter(v, cfg)[0]}
            stats["triage"] = tr("регулярка (модель не ответила)")
        for v in cands:
            if v.id not in kept:
                set_status(con, v.id, "filtered", "роль не подходит (по названию)")
        stats["triage_kept"] = tr("{p0} из {p1}", p0=len(kept), p1=len(cands))
        cands = [v for v in cands if v.id in kept]
    for v in cands:
        try:
            v = registry.details(v, ctx)   # дочитать вакансию (aa/collectors/registry.py)
            if v.source == "hh":
                if v.extra.get("archived"):
                    set_status(con, v.id, "filtered", "архивная")
                    continue
                if "got_response" in (v.extra.get("relations") or []):
                    set_status(con, v.id, "filtered", "уже откликались")
                    continue
        except Exception as e:  # noqa: BLE001
            log.warning("enrich %s: %s", v.id, e)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)  # вилка могла появиться в деталях
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        con.execute("UPDATE vacancies SET description=?, salary_from=?, salary_to=?, currency=?, salary_period=?, extra=?, "
                    "status='ready' WHERE id=?",
                    (v.description, v.salary_from, v.salary_to, v.currency, v.salary_period,
                     json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        passed += 1
    stats["prefilter_passed"] = passed
    stats["prefilter_total"] = len(rows)


# ---------------------------------------------------------------- 3. ИИ-оценка

def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", (s or "").lower().replace("ё", "е"))


def _find_duplicate(con, vid: str, company: str, title: str) -> str | None:
    """Та же компания и то же название среди уже одобренных за 14 дней (вакансию часто репостят несколько каналов)."""
    c, t = _norm(company), _norm(title)
    if not c or not t:
        return None
    rows = con.execute(
        "SELECT id, company, title FROM vacancies WHERE id<>? AND company<>'' "
        "AND status IN ('scored','queued','applied','tg_auto','tg_sent','done') AND found_at > datetime('now','-14 days')",
        (vid,)).fetchall()
    for r in rows:
        if _norm(r["company"]) == c and _norm(r["title"]) == t:
            return r["id"]
    return None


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
            # Компания и название от ИИ: у постов из Telegram при сборе их нет, поэтому дедуп в upsert их не ловит
            company = (res.get("company") or "").strip()[:200]
            title = (res.get("title") or "").strip()[:200]
            if v.source != "hh" and company and title:
                con.execute("UPDATE vacancies SET company=?, title=? WHERE id=?", (company, title, v.id))
            dup = _find_duplicate(con, v.id, company or v.company, title or v.title) if good else None
            if dup:
                con.execute("UPDATE vacancies SET score=?, verdict='no', letter=?, brain=?, status='rejected', status_reason=? WHERE id=?",
                            (s, res.get("letter") or "", json.dumps(res, ensure_ascii=False), f"дубль {dup}", v.id))
                stats["duplicates"] = stats.get("duplicates", 0) + 1
                scored += 1
                continue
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
            if not _to_original(con, v):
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


# ---------------------------------------------------------------- 5. чаты hh


# ---------------------------------------------------------------- 6. статусы откликов hh


# ---------------------------------------------------------------- запуск

def hh_login_ok(t) -> bool:
    """Проверка входа в hh. Два провала подряд (не сетевой сбой) → предупреждение владельцу."""
    ok = hh.is_logged_in(t)
    con = db()
    if ok:
        kv_set(con, "hh_login_fails", "0")
        telegram.alert_clear("hh_login")
        return True
    n = int(kv_get(con, "hh_login_fails", "0") or 0) + 1
    kv_set(con, "hh_login_fails", str(n))
    if n >= 2:
        telegram.alert_once("hh_login", tr("🔑 <b>Слетел вход в hh.ru</b>. Отклики, ответы HR и напоминания на hh остановлены. Войти заново: /setup → «Войти в hh», код из SMS пришлёте сюда."))
    return False


def cmd_run(args) -> None:
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600 and pid_alive(LOCK.read_text().strip()):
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
            bot_router.process_updates()
        except Exception as e:  # noqa: BLE001
            log.warning("bot updates: %s", e)
        hh_tool = None
        if "hh" in sources:
            t = hh.tool()
            hh_tool = t if hh_login_ok(t) else None
        collect(cfg, sources, stats, errors, hh_tool)
        if args.cmd == "run":
            prefilter_and_enrich(cfg, stats, hh_tool)
            score(cfg, stats, errors)
            act(cfg, stats, errors, hh_tool, args.dry_run)
            crossmatch_hh(cfg, stats, errors, hh_tool, args.dry_run)
            push_queue(cfg, stats)
            hh_chats.chats(stats, errors, hh_tool, args.dry_run)
            if not args.dry_run:
                from aa.apply import mail, tg_dm
                tg_dm.send_pending(cfg, stats, errors)
                mail.send_pending(cfg, stats, errors)
            hh_chats.track(stats, errors, hh_tool)
            try:
                from aa import rates
                err = rates.update()   # курсы валют раз в сутки (open.er-api.com)
                if err:
                    errors.append(err)
            except Exception as e:  # noqa: BLE001
                errors.append(f"курсы валют: {e}")
            try:
                from aa.scoring import salary_dialog
                salary_dialog.tick(load_config())   # пороги зарплаты по рынку: раз в 30 дней предложение в бот
            except Exception as e:  # noqa: BLE001
                errors.append(f"пороги зарплаты: {e}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"сбой запуска: {e}")
        crash_tb = traceback.format_exc()
        log.error(crash_tb)
    finally:
        took = time.time() - t0
        text = report.summary(stats, errors, args.dry_run, took)
        print(text)
        if args.cmd == "run":
            telegram.send(text)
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
        try:
            from aa.apply import inbox
            inbox.poll(cfg, stats, errors)   # ответы работодателей на почту (не зависит от входа в hh)
            try:
                from aa.profiles import subscribe
                subscribe.tick(cfg)   # подписки на рассылки вакансий, если владелец разрешил (aa/profiles/subscribe.py)
            except Exception as e:  # noqa: BLE001
                errors.append(f"подписки на рассылки: {e}")
            try:
                from aa import insights
                from aa.apply import interview
                interview.remind()    # напоминания о собеседованиях
                insights.weekly()     # по понедельникам: что работает
            except Exception as e:  # noqa: BLE001
                errors.append(f"собеседования и разбор: {e}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"почта: ответы: {e}")
        t = hh.tool()
        if not hh_login_ok(t):
            return
        hh_chats.chats(stats, errors, t, dry)
        hh_chats.track(stats, errors, t)
        if not dry:
            try:
                from aa.apply import followups
                followups.run_hh(cfg, stats, errors, t, dry)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: напоминания: {e}")
            try:
                n = hh.touch_resumes(t)
                if n:
                    log.info("watch: подняли резюме в поиске: %s", n)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: поднять резюме: {e}")
            from aa.apply import mail, tg_dm
            tg_dm.send_pending(cfg, stats, errors)
            mail.send_pending(cfg, stats, errors)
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
