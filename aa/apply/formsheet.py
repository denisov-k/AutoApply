"""Лист ответов на поля формы до открытия браузера.

1. Поля формы: от самой карьерной системы (Greenhouse отдаёт их в API, aa/platforms form_schema), иначе общий
   разбор страницы в чистом браузере (browser/form_schema.mjs: подписи, типы, варианты, обязательность).
2. Ответы: файлы и почта сразу, остальное одним вызовом модели (prompts/form_answers.md) по facts.md, criteria.md,
   answers.md и правилам владельца. Варианты списков сверяются с формой.
3. Обязательные поля без ответа сервер спрашивает у владельца ДО браузера (aa/apply/webforms), а браузерная сессия
   получает готовый лист и только заполняет.

Поля не прочитались (страница-посредник, защита от ботов, пустая форма): листа нет, форма идёт прежним путём —
браузерная сессия разбирается сама.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess

from aa import geo, llm, platforms, prompts
from aa.core import ROOT, now_iso
from aa.i18n import tr
from aa.scoring import brain, salary

log = logging.getLogger("aa.apply.formsheet")
MIN_FIELDS = 3          # меньше полей (без галочек) — это не форма отклика
SHEET_HOURS = 72        # лист без открытых вопросов годится повторно столько часов
EMAIL_RE = re.compile(r"e-?mail|почта", re.I)
LETTER_RE = re.compile(r"cover|motivation|anschreiben|lettre|сопровод", re.I)


def read_fields(url: str) -> tuple[str, list[dict]] | None:
    """(адрес формы, поля) или None, если формы не видно."""
    try:
        fields = platforms.form_schema(url)
    except Exception as e:  # noqa: BLE001 — API системы недоступен: разбираем страницу
        log.warning("form_schema %s: %s", url, e)
        fields = None
    if fields:
        return url, fields
    script = ROOT / "browser" / "form_schema.mjs"
    try:
        r = subprocess.run(["node", str(script), url], cwd=ROOT, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("form_schema.mjs %s: %s", url, e)
        return None
    if r.returncode != 0:
        log.info("form_schema.mjs %s: код %s %s", url, r.returncode, r.stderr.strip()[:200])
        return None
    try:
        data = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        log.warning("form_schema.mjs %s: не JSON: %s", url, r.stdout[:200])
        return None
    fields = [f for f in data.get("fields") or [] if f.get("id") and f.get("type")]
    if sum(f["type"] != "checkbox" for f in fields) < MIN_FIELDS:
        return None
    _unique_ids(fields)
    return data.get("url") or url, fields


def _unique_ids(fields: list[dict]) -> None:
    """У полей страницы бывают одинаковые name (Lever: cards[...][field0] в разных карточках)."""
    seen: dict[str, int] = {}
    for f in fields:
        n = seen.get(f["id"], 0)
        seen[f["id"]] = n + 1
        if n:
            f["id"] = f"{f['id']}#{n + 1}"


def _resume(files: dict[str, str], lang: str) -> str:
    code = (lang or "en")[:2].lower()
    return files.get(code) or files.get("en") or next(iter(files.values()), "")


def _direct(f: dict, files: dict[str, str], lang: str, letter_file: str) -> tuple[object, str] | None:
    """Ответы без модели: файлы резюме и письма, почта."""
    label = f"{f.get('label', '')} {f.get('id', '')}"
    if f["type"] == "file":
        if LETTER_RE.search(label):
            return (letter_file, "letter") if letter_file else ("", "skip")
        if re.search(r"autofill|автозаполн", label, re.I):
            return "", "skip"   # «заполнить из резюме» у Ashby: поля заполняем сами
        return _resume(files, lang), "resume"
    mail = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or ""
    if f["type"] == "text" and mail and EMAIL_RE.search(label) and not re.search(r"confirm|repeat|повтор", label, re.I):
        return mail, "contacts"
    return None


def _salary_note(r, fields: list[dict]) -> str:
    """Середина рынка для роли и страны, если в форме есть вопрос о зарплате (решение владельца: не спрашивать)."""
    if not any(salary.SALARY_Q.search(f.get("label") or "") for f in fields):
        return ""
    cc = sorted(geo.countries_in(r["location"] or ""))
    h = salary.hint_or_estimate(cc[0], r["title"] or "") if cc else None
    if not h:
        return tr("подсказки нет: оцени середину рынка для роли и страны сам")
    return tr("{p0} {p1} брутто в год (середина рынка, {p2})", p0=h["median"], p1=h["currency"], p2=h.get("region") or cc[0])


def _check(f: dict, value):
    """Значение под тип поля: вариант списка — точный текст из формы. None — не подходит."""
    opts = f.get("options") or []
    norm = {o.strip().lower(): o for o in opts}
    if f["type"] == "select" and opts:
        return norm.get(str(value).strip().lower()) if value not in (None, "") else None
    if f["type"] == "multiselect" and opts:
        vals = value if isinstance(value, list) else [value]
        got = [norm[str(v).strip().lower()] for v in vals if str(v).strip().lower() in norm]
        return got or None
    if f["type"] == "checkbox":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("true", "yes", "да", "1") if value is not None else None
    return value


def build(r, files: dict[str, str], letter_file: str = "") -> dict | None:
    """Лист ответов для вакансии r (строка vacancies). None — поля формы не прочитались."""
    from aa import answers as answers_db
    from aa.apply.webforms import contacts_text
    ex = json.loads(r["extra"] or "{}")
    got = read_fields(ex.get("apply_url") or r["url"])
    if not got:
        return None
    url, fields = got
    rest = []
    for f in fields:
        d = _direct(f, files, r["lang"] or "", letter_file)
        if d:
            f["value"], f["source"] = d
        else:
            rest.append(f)
    if rest:
        answers = answers_db.for_vacancy(r["company"], r["location"], r["title"])   # для этой страны и компании
        item = {"company": r["company"], "title": r["title"], "location": r["location"], "lang": r["lang"],
                "letter": r["letter"] or ""}
        prompt = (prompts.load("form_answers")
                  + "\n\n===== Вакансия =====\n" + json.dumps(item, ensure_ascii=False, indent=1)
                  + "\n\n===== Описание вакансии =====\n" + (r["description"] or "")[:3000]
                  + "\n\n===== Поля формы =====\n" + json.dumps(
                      [{k: f.get(k) for k in ("id", "label", "type", "required", "options")} for f in rest],
                      ensure_ascii=False, indent=1)
                  + "\n\n===== Подсказка о зарплате =====\n" + (_salary_note(r, rest) or "в форме нет вопроса о зарплате")
                  + "\n\n===== Контакты =====\n" + contacts_text()
                  + "\n\n===== answers.md =====\n" + answers + "\n\n" + brain.profile_text())
        res = llm.run(prompt, f"form_sheet_v{r['rowid']}", timeout=300, check=False)
        try:
            data = llm.extract_json(res.text or "") if res.ok else {}
        except llm.LLMError as e:
            log.warning("лист формы v%s: %s", r["rowid"], e)
            data = {}
        if not isinstance(data, dict) or not data.get("answers"):
            log.warning("лист формы v%s: модель не дала ответов (%s)", r["rowid"], res.error[:200])
            return None
        by_id = {a.get("id"): a for a in data["answers"] if isinstance(a, dict)}
        for f in rest:
            a = by_id.get(f["id"]) or {}
            src = a.get("source") or "unknown"
            val = _check(f, a.get("value")) if src not in ("unknown", "skip") else None
            if val is None and src != "skip" and a.get("value") not in ("", None):
                log.info("лист формы v%s: %r не подходит к полю %s", r["rowid"], a.get("value"), f["id"])
            if val in (None, "", []) and src != "skip":
                if f.get("required"):
                    f.update(value=None, source="unknown", ask=a.get("ask") or f.get("label"),
                             scope=a.get("scope") or tr("везде"))
                    continue
                val, src = "", "skip"
            f["value"], f["source"] = val, src
    return {"url": url, "src": ex.get("apply_url") or r["url"], "fields": fields, "at": now_iso()}


def unknown(sheet: dict) -> list[dict]:
    """Обязательные поля без ответа: их спрашивают у владельца."""
    return [f for f in sheet.get("fields") or [] if f.get("source") == "unknown"]


def owner_question(f: dict) -> str:
    q = f.get("ask") or f.get("label") or ""
    if f.get("options") and not any(o in q for o in f["options"][:2]):
        q += " (" + " / ".join(f["options"][:12]) + ")"
    return q


def set_answer(f: dict, answer: str) -> None:
    """Ответ владельца в поле: для списка — подходящий вариант формы, если владелец написал его словами."""
    v = _check(f, answer)
    if v in (None, []) and f.get("options"):
        low = answer.strip().lower()
        v = next((o for o in f["options"] if low and (low in o.lower() or o.lower() in low)), answer)
    f["value"], f["source"] = (v if v not in (None, []) else answer), "owner"
    f.pop("ask", None)


def fresh(sheet: dict | None, url: str) -> bool:
    """Сохранённый лист ещё годится: та же форма, без открытых вопросов, не старше SHEET_HOURS."""
    from datetime import datetime, timedelta
    if not sheet or sheet.get("src") != url or unknown(sheet):
        return False
    try:
        return datetime.fromisoformat(sheet["at"]) > datetime.now(datetime.fromisoformat(sheet["at"]).tzinfo) - timedelta(hours=SHEET_HOURS)
    except (KeyError, ValueError):
        return False


def as_text(sheet: dict) -> str:
    """Лист для задачи браузера: подпись поля → значение."""
    lines = []
    for f in sheet["fields"]:
        v = f.get("value")
        if f.get("source") == "skip":
            v = tr("(оставить пустым)")
        elif f.get("source") == "unknown":
            v = tr("(ответа нет)")
        elif isinstance(v, list):
            v = " | ".join(v)
        elif isinstance(v, bool):
            v = tr("отметить") if v else tr("не отмечать")
        lines.append(f"- [{f['type']}{', ' + tr('обязательное') if f.get('required') else ''}] {f.get('label') or f['id']} → {v}")
    return tr("Форма: {p0}\n", p0=sheet["url"]) + "\n".join(lines)
