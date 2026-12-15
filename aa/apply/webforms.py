"""Отклики через формы на сайтах с сервера: Claude Code + headless Chromium (Playwright MCP).

Берёт вакансии из очереди форм (/forms), по одной запускает `claude -p` с браузером и инструкцией
prompts/server_forms.md. Неизвестные вопросы Claude задаёт владельцу через бот (scripts/ask_owner.py),
ответы копятся в profile/answers.md. Входы на сайты делает browser/site_login.mjs (Claude паролей не видит).
Что сервер сделать не может (капча без картинки, Cloudflare, нет входа), остаётся в очереди для Chrome владельца.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse


from aa.apply import owner
from aa.apply import mail
from aa.core import ROOT, db, kv_get, kv_set, load_config, now_iso, set_status
from aa.texttools import clip
from aa.apply.route import EMAIL_RE
from aa.i18n import N_, tr
from aa import telegram
from aa.apply.tg_dm import resume_files, resume_for
from aa import platforms
from aa.scoring import brain
from aa import llm
from aa.apply.formqueue import forms_list
from aa.apply import formsheet
from aa import web

log = logging.getLogger("aa.apply.webforms")
SHOTS = ROOT / "work" / "forms"
UPLOAD = SHOTS / "upload"
LOCK = ROOT / "work" / "forms.lock"
MAX_TRIES = 3
# Сайты, где нужен вход. Хост → имя сайта для browser/site_login.mjs
LOGIN_SITES = {"getmatch.ru": "getmatch", "career.habr.com": "habr", "u.habr.com": "habr"}
AUTO_LOGIN = {"getmatch"}   # входит сам по коду из письма; остальные — владелец через remote_login.mjs
# Финальные статусы: вакансия уходит из очереди сервера
CHROME = {"captcha", "blocked", "login", "no_form", "unclear"}   # остаётся владельцу (Chrome / вручную)
# unclear: скрипт нажал Submit, а подтверждения не видно — повторно не отправлять, владелец проверяет почту / сайт
DIRECT_STOP = {"submitted", "captcha", "blocked", "unclear"}   # итог скрипта окончательный, модель не нужна


def config() -> dict:
    return load_config().get("forms", {})


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").removeprefix("www.")


def _extra(r) -> dict:
    return json.loads(r["extra"] or "{}")


def _save_extra(con, vid: str, extra: dict) -> None:
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), vid))
    con.commit()


def _uploads() -> dict[str, str]:
    """Резюме под именами, которые увидит работодатель (имя файла = имя при загрузке)."""
    UPLOAD.mkdir(parents=True, exist_ok=True)
    out = {}
    for lang in sorted(resume_files()):
        path, name = resume_for(lang)
        if path:
            dst = UPLOAD / name
            if not dst.exists() or dst.stat().st_mtime < path.stat().st_mtime:
                shutil.copy2(path, dst)
            out[lang] = str(dst)
    return out


def contacts_text() -> str:
    lines = []
    for k, label in (("SMTP_NAME_EN", tr("Имя латиницей")), ("SMTP_NAME_RU", tr("Имя кириллицей"))):
        if os.environ.get(k):
            lines.append(f"{label}: {os.environ[k]}")
    mail = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    if mail:
        lines.append(tr("Почта: {p0}", p0=mail))
    return "\n".join(lines) or tr("нет (спросить владельца)")


def record_login(site: str, ok: bool) -> None:
    kv_set(db(), f"site_login:{site}", json.dumps({"ok": ok, "at": time.time()}))


def login_status(site: str) -> dict | None:
    try:
        return json.loads(kv_get(db(), f"site_login:{site}", "") or "null")
    except ValueError:
        return None


def site_login(cmd: str, site: str) -> bool:
    try:
        r = subprocess.run(["node", str(ROOT / "browser" / "site_login.mjs"), cmd, site], cwd=ROOT,
                           capture_output=True, text=True, timeout=400)
        log.info("site_login %s %s: %s %s", cmd, site, r.returncode, (r.stdout + r.stderr).strip()[:300])
        if cmd in ("check", "login"):
            record_login(site, r.returncode == 0)
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.warning("site_login %s %s: %s", cmd, site, e)
        return False


def _ensure_login(site: str, cache: dict, dry: bool = False) -> bool:
    if site in cache:
        return cache[site]
    ok = site_login("check", site) or (not dry and site in AUTO_LOGIN and site_login("login", site))
    cache[site] = ok
    if dry:
        return ok
    if ok:
        telegram.alert_clear(f"login_{site}")
    elif site in AUTO_LOGIN:
        telegram.alert_once(f"login_{site}", tr("🔑 Не получилось войти в {p0} с сервера (вход по коду). Формы {p1} пока остаются для Chrome. Проверьте почту в .env (scripts/mail_setup.py) или напишите Claude.", p0=site, p1=site), hours=24)
    else:
        telegram.alert_once(f"login_{site}", tr("🔑 Нет входа в {p0} в браузере сервера, эти формы остаются для Chrome. Войти: скажите Claude «войди в Хабр на сервере».", p0=site), hours=72)
    return ok


def _letter_file(r) -> str:
    """Письмо файлом для форм, где его просят загрузить (Personio, Greenhouse): готовит сервер, у модели в браузере
    нет права писать файлы."""
    if not r["letter"]:
        return ""
    UPLOAD.mkdir(parents=True, exist_ok=True)
    name = os.environ.get("SMTP_NAME_EN") or "Cover letter"
    safe = re.sub(r"[^\w .-]+", "", f"{name} - Cover Letter {r['company'] or ''}")[:80].strip()
    p = UPLOAD / f"{safe}.txt"
    p.write_text(r["letter"], encoding="utf-8")
    return str(p)


def _platform_notes(url: str) -> str:
    """Подсказки карьерной системы этой формы (aa/platforms): только для её площадки."""
    notes = platforms.forms_notes(url)
    return tr("\n===== Особенности площадки =====\n{p0}\n", p0=notes) if notes else ""


def _sheet(con, r, files: dict[str, str], dry: bool) -> tuple[dict | None, dict | None]:
    """Лист ответов до браузера (aa/apply/formsheet): (лист, результат-стоп). Обязательные поля без ответа спрашиваются
    у владельца сейчас, пока браузер не открыт; нет ответа — форма ждёт (need_owner) без браузерной сессии."""
    ex = _extra(r)
    url = ex.get("apply_url") or r["url"]
    sheet = ex.get("form_sheet")
    if not formsheet.fresh(sheet, url):
        sheet = formsheet.build(r, files, _letter_file(r))
    if not sheet:
        return None, None
    stop = None
    if not dry:
        form = f"{r['company'] or ''}, {r['title'] or ''}"
        prev = os.environ.get("AA_FORM_ID")
        os.environ["AA_FORM_ID"] = f"v{r['rowid']}"   # поздний «пропусти» знает свою вакансию
        try:
            for f in formsheet.unknown(sheet):
                q = formsheet.owner_question(f)
                ans = owner.ask(q, form, scope=f.get("scope") or tr("везде"))
                if ans is None:
                    stop = {"status": "need_owner", "reason": tr("жду ответ на вопрос формы"), "questions": [q]}
                    break
                if ans == "SKIP":
                    stop = {"status": "unsuitable", "reason": tr("владелец пропустил")}
                    break
                formsheet.set_answer(f, ans)
        finally:
            if prev is None:
                os.environ.pop("AA_FORM_ID", None)
            else:
                os.environ["AA_FORM_ID"] = prev
    ex["form_sheet"] = sheet
    _save_extra(con, r["id"], ex)
    return sheet, stop


def fill_direct(r, sheet: dict, dry: bool) -> dict | None:
    """Заполнить форму скриптом по листу (browser/form_fill.mjs) без модели, если система это умеет (DIRECT_FILL).
    None — скрипт не запускался или упал; иначе его итог (status, reason, failed, screenshot)."""
    if not config().get("direct", True) or not platforms.direct_fill(sheet["url"]):
        return None
    job = {"url": sheet["url"], "id": f"v{r['rowid']}", "dry": dry, "fields": sheet["fields"]}
    try:
        p = subprocess.run(["node", str(ROOT / "browser" / "form_fill.mjs")], input=json.dumps(job, ensure_ascii=False),
                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("form_fill v%s: %s", r["rowid"], e)
        return None
    try:
        res = json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        log.warning("form_fill v%s: не JSON: %s %s", r["rowid"], p.stdout[-300:], p.stderr[-300:])
        return None
    log.info("form_fill v%s: %s %s", r["rowid"], res.get("status"), (res.get("reason") or "")[:200])
    return res if isinstance(res, dict) and res.get("status") else None


def _confirm_note(url: str | None) -> str:
    """Отклик начат, но сайт ждёт перехода по ссылке из письма: сеанс открывает её вместо формы с начала."""
    if not url:
        return ""
    return tr("\n===== Завершить отклик =====\nФорма уже отправлялась, но сайт прислал письмо: отклик не создан, пока не "
              "перейти по ссылке и не дописать форму. Открой эту ссылку (не apply_url): {p0}\nДопиши и отправь форму. "
              "Ссылка может быть одноразовой: не открывай её повторно без нужды. Если сайт просит придумать пароль или "
              "создать аккаунт, ничего не создавай: status login.\n", p0=url)


def _direct_note(d: dict | None) -> str:
    """Что скрипт по листу не смог: подсказка браузерной сессии, которая доделывает форму."""
    if not d:
        return ""
    lines = [f"- {(x.get('label') or x.get('id') or '')[:120]}: {x.get('why')}" for x in d.get("failed") or []]
    return tr("\n===== Скрипт по листу не справился ({p0}) =====\nФорма НЕ отправлена. Заполни её заново целиком, особенно:\n{p1}\n",
              p0=d.get("reason") or d.get("status"), p1="\n".join(lines[:20]) or "-")


def _prompt(r, dry: bool, files: dict[str, str], sheet: dict | None = None, note: str = "") -> str:
    from aa import answers as answers_db
    ex = _extra(r)
    answers = answers_db.for_vacancy(r["company"], r["location"], r["title"])   # только ответы для этой страны и компании
    item = {"id": f"v{r['rowid']}", "company": r["company"], "title": r["title"], "url": r["url"],
            "apply_url": ex.get("apply_url") or r["url"], "lang": r["lang"], "location": r["location"],
            "source": r["source"], "letter": r["letter"] or ""}
    return (
        (ROOT / "prompts" / "server_forms.md").read_text(encoding="utf-8")
        + tr("\n\n===== Режим =====\n{p0}\n", p0='ПРОБНЫЙ: форму НЕ отправлять, владельца не спрашивать' if dry else 'БОЕВОЙ: отправить форму')
        + (tr("ПРОВЕРКА ЗАПОЛНЕНИЯ: пункт 3 (подходит ли вакансия) пропусти, заполни форму целиком.\n")
           if dry and os.environ.get("AA_FORMS_FORCE") else "")
        + tr("\n===== Вакансия =====\n{p0}\n", p0=json.dumps(item, ensure_ascii=False, indent=1))
        + _platform_notes(item["apply_url"])
        + (tr("\n===== Лист ответов (поля формы разобраны заранее) =====\n{p0}\n", p0=formsheet.as_text(sheet)) if sheet else "")
        + note
        + tr("\n===== Описание вакансии (из базы, может быть неполным) =====\n{p0}\n", p0=(r['description'] or '')[:3000])
        + tr("\n===== Контакты =====\n{p0}\n", p0=contacts_text())
        + tr("\n===== Файлы =====\n") + "".join(tr("резюме, язык {p0}: {p1}\n", p0=k, p1=v) for k, v in files.items())
        + (tr("сопроводительное письмо файлом (если форма просит файл, а не текст): {p0}\n", p0=lf) if (lf := _letter_file(r)) else "")
        + tr("\n===== answers.md (ответы владельца) =====\n{p0}\n\n{p1}\n", p0=answers, p1=brain.profile_text()))


def mcp_config() -> str:
    """Настройки браузера для Claude. Пути /app/ (Docker) заменяются на папку проекта. [forms] headed = true:
    браузер с окном (для домашнего компьютера), [forms] browser = "chrome": установленный Chrome вместо Chromium."""
    cfg = json.loads((ROOT / "browser" / "forms_mcp.json").read_text(encoding="utf-8"))
    srv = cfg["mcpServers"]["browser"]
    root = str(ROOT).replace("\\", "/").rstrip("/") + "/"
    args = [a.replace("/app/", root) if a.startswith("/app/") else a for a in srv["args"]]
    f = config()
    if f.get("headed"):
        out, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a == "--executable-path":   # headless-shell не умеет окно
                skip = True
            elif a != "--headless":
                out.append(a)
        args = out
    if f.get("browser") and "--browser" in args:
        args[args.index("--browser") + 1] = f["browser"]
    srv["args"] = args
    path = ROOT / "work" / "forms_mcp.json"
    path.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return str(path)


def run_form(prompt: str, tag: str, timeout: int) -> dict:
    """tag — вакансия формы (v<rowid>): по нему вопрос владельцу знает, к чему он (AA_FORM_ID для scripts/ask_owner.py)."""
    r = llm.run(prompt, f"form_{tag}", timeout=timeout, mcp_config=mcp_config(), model=config().get("model"),
                tools=["mcp__browser__*", "Bash(python scripts/ask_owner.py:*)", "Bash(python browser/fetch_code.py:*)",
                       "Bash(python run.py salary-hint:*)", "Bash(python run.py platform-notes:*)"], check=False,
                env={"BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000", "AA_FORM_ID": tag})
    if not r.ok:
        return {"status": "error", "reason": f"claude: {r.error[:200]}"}
    try:
        res = llm.extract_json(r.text)
    except Exception:  # noqa: BLE001 — ошибка уходит в отчёт формы
        return {"status": "error", "reason": tr("в ответе Claude нет JSON")}
    if not isinstance(res, dict):
        return {"status": "error", "reason": tr("ответ не объект")}
    res["cost"] = r.cost
    return res


def _items(only: str = "") -> list:
    con = db()
    out = []
    if only.startswith("v"):   # одна вакансия по id, даже не из очереди (проверка на конкретной форме)
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (only[1:],)).fetchone()
        return [r] if r else []
    for it in forms_list():
        if it["kind"] != "vacancy" or (only and it["id"] != only):
            continue
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (it["id"][1:],)).fetchone()
        ex = _extra(r)
        if not only and (ex.get("form_route") == "chrome" or ex.get("form_tries", 0) >= MAX_TRIES):
            continue
        out.append(r)
    return out


def _cleanup() -> None:
    """Снимки страниц и логи браузера: день; скриншоты форм: две недели."""
    now = time.time()
    for f in SHOTS.glob("*"):
        if f.is_file():
            keep = 14 * 86400 if f.suffix == ".png" else 86400
            if now - f.stat().st_mtime > keep:
                f.unlink(missing_ok=True)


def busy() -> bool:
    """Браузер сервера занят формами (идёт проход очереди форм)."""
    return LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600


BLOCK_LIMIT = 2          # столько блокировок защитой от ботов за BLOCK_DAYS — и сайт пропускается сразу
BLOCK_DAYS = 7


def _blocked_hosts(con) -> dict:
    """{host: [время блокировки, ...]} за BLOCK_DAYS: сайты, которые не пускают браузер сервера."""
    try:
        data = json.loads(kv_get(con, "blocked_hosts", "") or "{}")
    except ValueError:
        data = {}
    edge = time.time() - BLOCK_DAYS * 86400
    return {h: [t for t in ts if t > edge] for h, ts in data.items() if any(t > edge for t in ts)}


def _note_block(con, host: str) -> None:
    data = _blocked_hosts(con)
    data.setdefault(host, []).append(time.time())
    kv_set(con, "blocked_hosts", json.dumps(data))


def site_blocked(con, url: str) -> bool:
    """Сайт уже не раз закрывался защитой от ботов за последнюю неделю: не тратить попытку и время."""
    return len(_blocked_hosts(con).get(_host(url), [])) >= BLOCK_LIMIT


def run(dry: bool = False, limit: int | None = None, only: str = "") -> list[dict]:
    """Пройти очередь форм. Возвращает результаты (для отчёта и проверки)."""
    cfg = load_config()
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600:
        log.info("forms: уже идёт")
        return []
    LOCK.write_text(str(os.getpid()))
    results: list[dict] = []
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        _cleanup()
        files = _uploads()
        logins: dict[str, bool] = {}
        limit = limit or int(config().get("per_run", 5))
        con = db()
        owner.apply_form_skips(con)   # «пропусти», пришедшее после конца прошлой попытки
        for r in _items(only)[:limit]:
            ex = _extra(r)
            url = ex.get("apply_url") or r["url"]
            plat = ex.get("platform_apply") or web.platform_of(url)
            if plat:   # отклик внутри площадки: правила запрещают автоматизацию, отправляет владелец
                ex.update(platform_apply=plat, form_route="chrome",
                          form_last={"status": "platform", "reason": plat, "at": now_iso()})
                _save_extra(con, r["id"], ex)
                results.append({"id": f"v{r['rowid']}", "status": "platform", "reason": plat,
                                "company": r["company"], "title": r["title"]})
                continue
            if site_blocked(con, url):   # сайт уже дважды за неделю закрылся в браузере: сразу в очередь Chrome
                reason = tr("{p0} закрывается защитой от ботов, сервер его не обходит", p0=_host(url))
                ex.update(form_route="chrome", form_last={"status": "blocked", "reason": reason, "at": now_iso()})
                _save_extra(con, r["id"], ex)
                results.append({"id": f"v{r['rowid']}", "status": "blocked", "reason": reason,
                                "company": r["company"], "title": r["title"]})
                continue
            site = LOGIN_SITES.get(_host(url)) or LOGIN_SITES.get(_host(r["url"]))
            if site and not _ensure_login(site, logins, dry):
                results.append({"id": f"v{r['rowid']}", "status": "login", "reason": tr("нет входа в {p0}", p0=site),
                                "company": r["company"], "title": r["title"]})
                continue
            t0 = time.time()
            sheet = None
            confirm = ex.get("confirm_url")   # письмо «завершите отклик»: ссылка одноразовая, без разбора и скрипта
            if config().get("sheet", True) and not confirm:
                sheet, stop = _sheet(con, r, files, dry)
                r = con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (r["id"],)).fetchone()   # с листом в extra
                if stop:
                    stop.update(id=f"v{r['rowid']}", company=r["company"], title=r["title"], took=int(time.time() - t0))
                    results.append(stop)
                    if not dry:
                        _apply(con, r, stop, cfg)
                    continue
            direct = fill_direct(r, sheet, dry) if sheet and not confirm else None
            if direct and (direct["status"] in DIRECT_STOP or (dry and direct["status"] == "ready")):
                res = {"status": direct["status"], "reason": direct.get("reason") or "", "form_url": sheet["url"],
                       "screenshot": direct.get("screenshot") or "", "filled": tr("скрипт по листу"), "cost": 0,
                       "questions": [x.get("label") for x in direct.get("failed") or []]}
            else:
                try:
                    res = run_form(_prompt(r, dry, files, sheet, _confirm_note(confirm) or _direct_note(direct)), f"v{r['rowid']}",
                                   timeout=int(config().get("timeout", 1500)))
                except subprocess.TimeoutExpired:
                    res = {"status": "error", "reason": tr("не уложился по времени")}
            res.update(id=f"v{r['rowid']}", company=r["company"], title=r["title"], took=int(time.time() - t0))
            results.append(res)
            if not dry:
                _apply(con, r, res, cfg)
        if not dry:
            _report(results)
    finally:
        LOCK.unlink(missing_ok=True)
    return results


def _apply(con, r, res: dict, cfg: dict) -> None:
    st, reason = res.get("status"), (res.get("reason") or "")[:300]
    ex = _extra(r)
    ex["form_last"] = {"status": st, "reason": reason, "at": now_iso()}
    if res.get("form_url"):
        ex["form_url"] = res["form_url"]
    if st in ("submitted", "already", "closed", "unsuitable"):
        ex.pop("confirm_url", None)   # ссылка из письма использована
    elif ex.pop("confirm_url", None):   # по ссылке не вышло (устарела): следующая попытка — форма заново, новое письмо
        ex["confirm_n"] = 0
    if st == "submitted":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "форма отправлена с сервера", applied_at=now_iso())
    elif st == "already":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "отклик уже был (сайт так показывает)")
    elif st == "email" and EMAIL_RE.fullmatch((res.get("email") or "").strip()) and mail.auto_send(cfg):
        _save_extra(con, r["id"], ex)
        res["reason"] = mail.queue(con, con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (r["id"],)).fetchone(),
                                   to=res["email"].strip())
    elif st in ("closed", "unsuitable"):
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "skipped", f"форма: {reason or st}")
    elif st in CHROME or st == "email":   # email сюда, если почта не настроена или auto_send выключен
        if st == "blocked":
            _note_block(con, _host(_extra(r).get("apply_url") or r["url"]))
        ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)
    else:   # need_owner, error, ready: попробуем ещё
        ex["form_tries"] = ex.get("form_tries", 0) + 1
        if ex["form_tries"] >= MAX_TRIES:
            ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)


LABEL = {"platform": N_("🏢 отклик на площадке, отправьте сами"), "submitted": N_("📨 отправлено"), "already": N_("✔️ отклик уже был"), "closed": N_("🚫 закрыта"), "unsuitable": N_("⏭ не подошла"),
         "captcha": N_("🧩 капча, в Chrome"), "blocked": N_("🛡 защита от ботов, в Chrome"), "login": N_("🔑 нужен вход, в Chrome"),
         "no_form": N_("✉️ без формы, вручную"),
         "unclear": N_("❔ отправил, но подтверждения не видно: проверьте почту, повторно не отправлял"), "email": N_("📧 по почте"), "need_owner": N_("❓ жду ваш ответ"), "error": N_("⚠️ ошибка")}


REMIND_H = 24   # тот же исход формы повторно в сводке не чаще раза в сутки (вход на сайт, капча)
SEEN_KEEP = 600


def _report(results: list[dict]) -> None:
    """Исходы форм в сводку (aa/digest): отправленные всегда, остальные — только если исход изменился или прошли сутки."""
    from aa import digest
    con = db()
    seen = json.loads(kv_get(con, "forms_seen", "") or "{}")
    now = time.time()
    for res in results:
        st, vid = res.get("status") or "", res.get("id") or ""
        if st == "submitted":
            shot = SHOTS / Path(res.get("screenshot") or "").name if res.get("screenshot") else None
            digest.add("sent", {"title": res.get("title") or "", "company": res.get("company") or "",
                                "shot": str(shot) if shot and shot.is_file() else ""}, con)
        else:
            prev = seen.get(vid) or ["", 0]
            if prev[0] == st and now - prev[1] < REMIND_H * 3600:
                continue
            digest.add("forms", {"id": vid, "title": res.get("title") or "", "company": res.get("company") or "",
                                 "status": st, "reason": res.get("reason") or ""}, con)
        seen[vid] = [st, now]
    seen = dict(sorted(seen.items(), key=lambda kv: kv[1][1])[-SEEN_KEEP:])
    kv_set(con, "forms_seen", json.dumps(seen, ensure_ascii=False))


def digest_text(sent: list[dict], forms: list[dict], con=None) -> tuple[str, list]:
    """Одно сообщение о формах: что отправлено (скриншоты кнопкой) и что изменилось. Вход на сайт — одной строкой на сайт."""
    from aa import digest
    if not sent and not forms:
        return "", []
    lines, buttons = [], []
    if sent:
        lines.append(tr("📨 <b>Отправил форм: {p0}</b>", p0=len(sent)))
        lines += [f"• {telegram.esc(clip(x['title'], 60))} — {telegram.esc(x['company'])}" for x in sent]
        paths = [x["shot"] for x in sent if x.get("shot")]
        if paths:
            buttons.append([(tr("📷 Скриншоты ({p0})", p0=len(paths)), f"dg:shots:{digest.save_shots(paths, con)}")])
    logins: dict[str, list[str]] = {}
    rest = []
    for x in forms:
        if x["status"] == "login":
            logins.setdefault(x["reason"] or "?", []).append(x["company"] or x["title"])
        else:
            rest.append(x)
    if logins or rest:
        lines.append(("\n" if lines else "") + tr("📝 <b>Формы: что изменилось</b>"))
    for reason, who in logins.items():
        lines.append(tr("• 🔑 {p0}: форм {p1} ({p2})", p0=telegram.esc(reason), p1=len(who),
                        p2=telegram.esc(clip(", ".join(dict.fromkeys(who)), 80))))
    for x in rest:
        why = f" ({telegram.esc(clip(x['reason'], 100))})" if x["status"] == "error" and x.get("reason") else ""
        lines.append(f"• {tr(LABEL.get(x['status']) or x['status'])}: {telegram.esc(clip(x['title'], 60))} — "
                     f"{telegram.esc(x['company'])}{why}")
    if logins or any(x["status"] in CHROME for x in rest):
        lines.append(tr("<i>Для Chrome: /forms</i>"))
    return "\n".join(lines), buttons

