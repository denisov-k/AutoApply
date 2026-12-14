"""Конвейер поиска (этапы — модули пакета: collect, prefilter, score, act): сбор → предфильтр и детали → ИИ-оценка → отклики и очередь → чаты hh → статусы → отчёт.

Запуск из командной строки: run.py run / collect / watch (aa/pipeline.cmd_run, cmd_watch). Каждый включённый
профиль проходит конвейер по очереди (profiles.for_each_enabled).
"""
from __future__ import annotations

import json
import logging
import os
import time
import traceback

from aa.core import ROOT, pid_alive, db, load_config, log_incident, now_iso
from aa.i18n import tr
from aa.collectors.registry import NAMES as ALL_SOURCES   # порядок сбора из реестра источников
from aa import telegram
from aa import hh
from aa.core import kv_get, kv_set
from aa.bot import router as bot_router
from aa.replies import hh_chats
from aa import report
from aa.pipeline import act, collect, prefilter, score

log = logging.getLogger("aa")
LOCK = ROOT / "work" / "run.lock"


# ---------------------------------------------------------------- 1. сбор


# ---------------------------------------------------------------- 2. предфильтр + детали


# ---------------------------------------------------------------- 3. ИИ-оценка


# ---------------------------------------------------------------- 4. отклики и очередь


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
        collect.collect(cfg, sources, stats, errors, hh_tool)
        if args.cmd == "run":
            prefilter.prefilter_and_enrich(cfg, stats, hh_tool)
            score.score(cfg, stats, errors)
            act.act(cfg, stats, errors, hh_tool, args.dry_run)
            act.crossmatch_hh(cfg, stats, errors, hh_tool, args.dry_run)
            act.push_queue(cfg, stats)
            hh_chats.chats(stats, errors, hh_tool, args.dry_run, cfg)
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
            from aa.replies import inbox
            inbox.poll(cfg, stats, errors)   # ответы работодателей на почту (не зависит от входа в hh)
            try:
                from aa.apply import subscribe
                subscribe.tick(cfg)   # подписки на рассылки вакансий, если владелец разрешил (aa/apply/subscribe.py)
            except Exception as e:  # noqa: BLE001
                errors.append(f"подписки на рассылки: {e}")
            try:
                from aa.replies import interview
                interview.remind()    # напоминания о собеседованиях
                report.weekly()     # по понедельникам: что работает
            except Exception as e:  # noqa: BLE001
                errors.append(f"собеседования и разбор: {e}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"почта: ответы: {e}")
        t = hh.tool()
        if not hh_login_ok(t):
            return
        hh_chats.chats(stats, errors, t, dry, cfg)
        hh_chats.track(stats, errors, t)
        if not dry:
            try:
                from aa.replies import followups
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
