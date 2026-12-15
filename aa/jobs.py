"""Очередь задач: прогон поиска, формы и проверка очереди — короткими задачами в таблице jobs, по одной за раз.

Зачем: прогон поиска шёл одним процессом по часу под work/run.lock. Рестарт посреди него (деплой, сбой) терял всё,
деплой ждал конца, а длинные записи в базу мешали боту. Теперь прогон — цепочка коротких задач (сбор по каждому
источнику, предфильтр, оценка, отклики, чаты hh, отправка, отчёт), общий счёт цепочки хранится в runs.

Задачи выполняет обработчик (`run.py worker`, в контейнере рядом с ботом) строго по одной, в порядке постановки:
профили переключаются копированием файлов (aa/profiles), параллельно это нельзя. Задача помнит свой профиль; когда
очередь пуста, обработчик возвращает профиль, который был активен при постановке.

Рестарт посреди задачи: при запуске обработчик возвращает задачи «running» в очередь, цепочка продолжается с того
же этапа. Небезопасные задачи (отклики, отправка, формы: прерывание может оставить отправку незаписанной) на время
работы держат work/critical.lock — деплой ждёт только его.

Нет обработчика (systemd без aa-worker, Windows): `run.py run` ставит цепочку и сам выполняет её до конца (drain).
"""
from __future__ import annotations

import json
import logging
import os
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from aa.core import ROOT, db, log_incident, now_iso

log = logging.getLogger("aa.jobs")
CRITICAL = ROOT / "work" / "critical.lock"
ALIVE = ROOT / "work" / "worker.pid"       # обработчик очереди: его PID
DRAIN = ROOT / "work" / "drain.pid"        # выполнение без обработчика (run.py run сам): его PID
MAX_ATTEMPTS = 2                           # задача упала дважды — ошибка в отчёт цепочки, цепочка идёт дальше
IDLE_SLEEP = 5


@dataclass
class Ctx:
    """Что видит обработчик задачи: её данные, общий счёт цепочки (stats, errors) и режим."""
    job: dict
    payload: dict
    stats: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)

    @property
    def dry(self) -> bool:
        from aa.core import load_config
        return bool(self.payload.get("dry")) or not load_config().get("mode", {}).get("live", False)

    def hh(self):
        """Клиент hh, если вход проверен в начале цепочки (run_start), иначе None."""
        if not self.stats.get("_hh"):
            return None
        from aa import hh
        return hh.tool()


@dataclass
class Kind:
    fn: Callable[[Ctx], None]
    safe: bool          # можно прервать и повторить без вреда (без отправок наружу)


KINDS: dict[str, Kind] = {}


def kind(name: str, safe: bool = True):
    def deco(fn):
        KINDS[name] = Kind(fn, safe)
        return fn
    return deco


# ---------------------------------------------------------------- очередь

def enqueue(con, name: str, payload: dict | None = None, profile: str | None = None, chain: int | None = None,
            delay: int = 0) -> int:
    if name not in KINDS:
        raise ValueError(f"неизвестная задача {name}")
    from aa import profiles
    after = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
    jid = con.execute("INSERT INTO jobs(kind, profile, chain, payload, status, attempts, run_after, created_at) "
                      "VALUES (?,?,?,?, 'queued', 0, ?, ?)",
                      (name, profile or profiles.active(con), chain, json.dumps(payload or {}, ensure_ascii=False),
                       after, now_iso())).lastrowid
    con.commit()
    return jid


def pending(con, kinds: tuple[str, ...] | None = None) -> list:
    q = "SELECT * FROM jobs WHERE status IN ('queued','running')"
    args: tuple = ()
    if kinds:
        q += f" AND kind IN ({','.join('?' * len(kinds))})"
        args = kinds
    return con.execute(q + " ORDER BY id", args).fetchall()


def run_started(con=None) -> str:
    """Начало идущего прогона поиска (ISO) или "": есть невыполненные задачи цепочки прогона."""
    con = con or db()
    r = con.execute("SELECT min(r.started_at) FROM jobs j JOIN runs r ON r.id=j.chain "
                    "WHERE j.status IN ('queued','running') AND j.chain IS NOT NULL").fetchone()
    return r[0] or ""


def busy(con=None) -> bool:
    """Обработчик сейчас занят или в очереди есть задачи: профиль переключать нельзя."""
    return bool(pending(con or db()))


def _pid_file_alive(p) -> bool:
    from aa.core import pid_alive
    try:
        return p.exists() and pid_alive(p.read_text().strip())
    except OSError:
        return False


def worker_alive() -> bool:
    return _pid_file_alive(ALIVE)


def _claim(con):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # по порядку; задача цепочки ждёт, пока не закончены предыдущие этапы той же цепочки (повтор упавшего этапа)
    r = con.execute("SELECT * FROM jobs j WHERE status='queued' AND run_after<=? AND NOT EXISTS (SELECT 1 FROM jobs p "
                    "WHERE p.chain=j.chain AND p.id<j.id AND p.status IN ('queued','running')) ORDER BY id LIMIT 1",
                    (now,)).fetchone()
    if not r:
        return None
    n = con.execute("UPDATE jobs SET status='running', started_at=?, attempts=attempts+1 WHERE id=? AND status='queued'",
                    (now_iso(), r["id"])).rowcount
    con.commit()
    return con.execute("SELECT * FROM jobs WHERE id=?", (r["id"],)).fetchone() if n else None


def recover(con) -> int:
    """Задачи, прерванные рестартом (running): снова в очередь, цепочка продолжится с того же этапа."""
    n = con.execute("UPDATE jobs SET status='queued', run_after=? WHERE status='running'", (now_iso(),)).rowcount
    con.commit()
    CRITICAL.unlink(missing_ok=True)
    if n:
        log.warning("jobs: вернул в очередь прерванных задач: %s", n)
    return n


def _chain_state(con, chain: int | None) -> tuple[dict, list]:
    if not chain:
        return {}, []
    r = con.execute("SELECT stats, errors FROM runs WHERE id=?", (chain,)).fetchone()
    if not r:
        return {}, []
    return json.loads(r["stats"] or "{}"), json.loads(r["errors"] or "[]")


def _save_chain(con, chain: int | None, stats: dict, errors: list) -> None:
    if chain:
        con.execute("UPDATE runs SET stats=?, errors=? WHERE id=?",
                    (json.dumps(stats, ensure_ascii=False), json.dumps(errors, ensure_ascii=False), chain))
        con.commit()


def _ensure_profile(con, name: str) -> bool:
    from aa import profiles
    if not name or name == profiles.active(con):
        return True
    res = profiles.switch(name, con, internal=True)
    if res:
        log.warning("jobs: профиль %s не включился: %s", name, res)
    return not res


def run_one(con, job) -> str:
    """Выполнить задачу. Возвращает итоговый статус: done, queued (повтор), failed."""
    k = KINDS.get(job["kind"])
    payload = json.loads(job["payload"] or "{}")
    stats, errors = _chain_state(con, job["chain"])
    if k is None:
        con.execute("UPDATE jobs SET status='failed', finished_at=?, error=? WHERE id=?",
                    (now_iso(), "неизвестная задача", job["id"]))
        con.commit()
        return "failed"
    if not _ensure_profile(con, job["profile"]):
        errors.append(f"профиль {job['profile']}: не переключился, задача {job['kind']} пропущена")
        _save_chain(con, job["chain"], stats, errors)
        con.execute("UPDATE jobs SET status='failed', finished_at=?, error=? WHERE id=?",
                    (now_iso(), "профиль не переключился", job["id"]))
        con.commit()
        return "failed"
    ctx = Ctx(job=dict(job), payload=payload, stats=stats, errors=errors)
    if not k.safe:
        CRITICAL.write_text(f"{os.getpid()} {job['kind']} {job['id']}")
    t0 = time.time()
    try:
        k.fn(ctx)
        status, err = "done", None
    except Exception as e:  # noqa: BLE001 — ошибка задачи: повтор или в отчёт цепочки
        tb = traceback.format_exc()
        log.error("job %s %s: %s", job["id"], job["kind"], tb)
        err = f"{type(e).__name__}: {str(e)[:300]}"
        if job["attempts"] < MAX_ATTEMPTS:
            status = "queued"
        else:
            status = "failed"
            ctx.errors.append(f"этап {job['kind']}: {err}")
            try:
                log_incident(con, f"этап {job['kind']}: {err}", run_id=job["chain"], context=tb)
            except Exception:  # noqa: BLE001
                log.exception("log_incident")
    finally:
        if not k.safe:
            CRITICAL.unlink(missing_ok=True)
    con = db()   # обработчик задачи мог держать своё соединение: пишем итог свежим
    _save_chain(con, job["chain"], ctx.stats, ctx.errors)
    after = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(timespec="seconds")
    con.execute("UPDATE jobs SET status=?, finished_at=?, error=?, run_after=CASE WHEN ?='queued' THEN ? ELSE run_after END "
                "WHERE id=?", (status, now_iso() if status != "queued" else None, err, status, after, job["id"]))
    con.commit()
    log.info("job %s %s [%s]: %s за %.0f с", job["id"], job["kind"], job["profile"], status, time.time() - t0)
    return status


def _go_home(con, last) -> None:
    """Очередь пуста: вернуть профиль, активный при постановке последней задачи."""
    home = json.loads(last["payload"] or "{}").get("home") if last is not None else None
    if home:
        _ensure_profile(con, home)


def drain(stop_when_idle: bool = True) -> None:
    """Выполнять задачи по одной; stop_when_idle — пока очередь не опустеет (запуск без обработчика)."""
    con = db()
    last = None
    while True:
        job = _claim(con)
        if job is None:
            if last is not None:
                _go_home(con, last)
                last = None
            left = con.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if stop_when_idle and not left:
                return
            time.sleep(IDLE_SLEEP)
            continue
        run_one(con, job)
        last = job
        con = db()


def worker() -> None:
    """Обработчик очереди (run.py worker): живёт рядом с ботом, выполняет задачи по одной."""
    if worker_alive():
        log.warning("jobs: обработчик уже запущен (%s)", ALIVE.read_text().strip())
        return
    ALIVE.parent.mkdir(parents=True, exist_ok=True)
    ALIVE.write_text(str(os.getpid()))
    con = db()
    recover(con)
    log.info("jobs: обработчик запущен")
    try:
        drain(stop_when_idle=False)
    finally:
        ALIVE.unlink(missing_ok=True)


def run_now() -> None:
    """Без обработчика: выполнить очередь здесь же, до пустой. Если очередь уже выполняет другой процесс, он
    возьмёт и новые задачи."""
    if worker_alive() or _pid_file_alive(DRAIN):
        return
    DRAIN.parent.mkdir(parents=True, exist_ok=True)
    DRAIN.write_text(str(os.getpid()))
    try:
        drain(stop_when_idle=True)
    finally:
        DRAIN.unlink(missing_ok=True)


def submit() -> str:
    """После постановки задач: обработчик есть — он возьмёт сам; нет — выполнить здесь. Возвращает, как пошло."""
    if worker_alive():
        return "worker"
    run_now()
    return "inline"


def cleanup(con, days: int = 30) -> None:
    con.execute("DELETE FROM jobs WHERE status IN ('done','failed') AND finished_at < ?",
                ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"),))
    con.commit()


# ---------------------------------------------------------------- цепочки

def plan_run(con, dry: bool = False, sources: list[str] | None = None, full: bool = True) -> list[int]:
    """Поставить прогон поиска: по цепочке на каждый профиль «в работе». Возвращает номера цепочек (runs.id)."""
    from aa import profiles
    from aa.collectors.registry import NAMES as ALL_SOURCES
    home = profiles.active(con)
    chains = []
    for prof in profiles.enabled(con):
        chain = con.execute("INSERT INTO runs(started_at, stats, errors) VALUES(?, '{}', '[]')", (now_iso(),)).lastrowid
        con.commit()
        base = {"dry": dry, "home": home, "full": full, "hh": "hh" in (sources or ALL_SOURCES)}
        enqueue(con, "run_start", base, prof, chain)
        for s in sources or ALL_SOURCES:
            enqueue(con, "collect", {**base, "source": s}, prof, chain)
        if full:
            for k in ("prefilter", "score", "act", "crossmatch", "push_queue", "hh_chats", "send", "track", "misc"):
                enqueue(con, k, base, prof, chain)
        enqueue(con, "report", base, prof, chain)
        chains.append(chain)
    if chains:   # итоги всех профилей одним сообщением; в последней цепочке — после её отчёта
        enqueue(con, "digest", {"home": home}, home, chains[-1])
    return chains


def plan_each_profile(con, name: str, payload: dict | None = None) -> list[int]:
    """Одна задача на каждый профиль «в работе» (формы, проверка очереди)."""
    from aa import profiles
    home = profiles.active(con)
    ids = [enqueue(con, name, {**(payload or {}), "home": home}, prof) for prof in profiles.enabled(con)]
    if name == "forms":
        enqueue(con, "digest", {"home": home}, home)   # исходы форм всех профилей одним сообщением
    return ids


# ---------------------------------------------------------------- задачи

@kind("run_start")
def _run_start(c: Ctx) -> None:
    from aa.bot import router as bot_router
    from aa.collectors.registry import NAMES as ALL_SOURCES
    try:
        bot_router.process_updates()
    except Exception as e:  # noqa: BLE001
        log.warning("bot updates: %s", e)
    c.stats["_hh"] = False
    if c.payload.get("hh", "hh" in ALL_SOURCES):
        from aa import hh
        from aa.pipeline import hh_login_ok
        c.stats["_hh"] = hh_login_ok(hh.tool())


@kind("collect")
def _collect(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import collect
    collect.collect(load_config(), [c.payload["source"]], c.stats, c.errors, c.hh())


@kind("prefilter")
def _prefilter(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import prefilter
    prefilter.prefilter_and_enrich(load_config(), c.stats, c.hh())


@kind("score")
def _score(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import score
    score.score(load_config(), c.stats, c.errors)


@kind("act", safe=False)
def _act(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import act
    act.act(load_config(), c.stats, c.errors, c.hh(), c.dry)


@kind("crossmatch", safe=False)
def _crossmatch(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import act
    act.crossmatch_hh(load_config(), c.stats, c.errors, c.hh(), c.dry)


@kind("push_queue", safe=False)
def _push_queue(c: Ctx) -> None:
    from aa.core import load_config
    from aa.pipeline import act
    act.push_queue(load_config(), c.stats)


@kind("hh_chats", safe=False)
def _hh_chats(c: Ctx) -> None:
    from aa.core import load_config
    from aa.replies import hh_chats
    hh_chats.chats(c.stats, c.errors, c.hh(), c.dry, load_config())


@kind("send", safe=False)
def _send(c: Ctx) -> None:
    if c.dry:
        return
    from aa.core import load_config
    from aa.apply import mail, tg_dm
    cfg = load_config()
    tg_dm.send_pending(cfg, c.stats, c.errors)
    mail.send_pending(cfg, c.stats, c.errors)


@kind("track")
def _track(c: Ctx) -> None:
    from aa.replies import hh_chats
    hh_chats.track(c.stats, c.errors, c.hh())


@kind("misc")
def _misc(c: Ctx) -> None:
    try:
        from aa import rates
        err = rates.update()   # курсы валют раз в сутки (open.er-api.com)
        if err:
            c.errors.append(err)
    except Exception as e:  # noqa: BLE001
        c.errors.append(f"курсы валют: {e}")
    try:
        from aa.core import load_config
        from aa.scoring import salary_dialog
        salary_dialog.tick(load_config())   # пороги зарплаты по рынку: раз в 30 дней предложение в бот
    except Exception as e:  # noqa: BLE001
        c.errors.append(f"пороги зарплаты: {e}")


@kind("report", safe=False)
def _report(c: Ctx) -> None:
    from aa import report
    con = db()
    chain = c.job["chain"]
    r = con.execute("SELECT started_at FROM runs WHERE id=?", (chain,)).fetchone()
    try:
        took = (datetime.now(timezone.utc) - datetime.fromisoformat(r["started_at"])).total_seconds()
    except (TypeError, ValueError):
        took = 0
    stats = {k: v for k, v in c.stats.items() if not k.startswith("_")}
    if c.payload.get("full", True):   # итог в общую сводку (задача digest в конце прогона)
        from aa import digest
        digest.add("run", report.run_item(stats, c.errors, c.dry, took), con)
    else:
        print(report.summary(stats, c.errors, c.dry, took))
    con.execute("UPDATE runs SET finished_at=? WHERE id=?", (now_iso(), chain))
    con.commit()
    for e in c.errors:   # структурированный журнал инцидентов для разбора и улучшений
        try:
            log_incident(con, e, run_id=chain)
        except Exception:  # noqa: BLE001
            log.exception("log_incident")
    cleanup(con)


@kind("forms", safe=False)
def _forms(c: Ctx) -> None:
    from aa.apply import webforms
    res = webforms.run(dry=c.dry, limit=c.payload.get("limit"), only=c.payload.get("only") or "")
    log.info("forms: %s", [(r.get("id"), r.get("status")) for r in res])


DIGEST_WAIT = ("report", "forms")   # сводка ждёт, пока эти задачи (с повторами упавших) не закончатся
DIGEST_MAX_WAIT = 3600


@kind("digest")
def _digest(c: Ctx) -> None:
    from aa import digest
    con = db()
    busy_jobs = con.execute(f"SELECT count(*) FROM jobs WHERE status IN ('queued','running') AND id!=? AND kind IN "
                            f"({','.join('?' * len(DIGEST_WAIT))})", (c.job["id"], *DIGEST_WAIT)).fetchone()[0]
    first = c.payload.get("since") or now_iso()
    waited = (datetime.now(timezone.utc) - datetime.fromisoformat(first)).total_seconds()
    if busy_jobs and waited < DIGEST_MAX_WAIT:
        enqueue(con, "digest", {**c.payload, "since": first}, c.job["profile"], delay=60)
        return
    digest.flush(con)


@kind("check_queue")
def _check_queue(c: Ctx) -> None:
    from aa.apply import original
    gone = original.check_queue(db())
    log.info("check_queue: снято закрытых %s", len(gone))
