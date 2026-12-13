"""Раз в неделю: новые компании для companies.txt (карьерные страницы Greenhouse, Lever, Ashby, SmartRecruiters,
Workable, Recruitee, Personio, Teamtailor).

Кандидаты: Claude через веб-поиск предлагает компании под целевые роли из profile/criteria.md, плюс
до CC_PER_RUN компаний из списков, собранных из открытого архива веба (scripts/discover_ats_cc.py). Каждую проверяем
по открытому API: есть вакансии, подходящие по фильтру названий и стране. Подходящие названия (до PER_COMPANY
от компании) проходят быстрый разбор моделью (aa/triage.py), как при обычном сборе. Компании идут по порядку:
сначала с признаками визы и переезда, затем с большей долей подходящих вакансий; добавляются, пока вакансии
к оценке укладываются в VACANCY_BUDGET. Остальные подходящие ждут в очереди профиля (kv co_pending) и
добираются ежедневным запуском --if-pending. Компании без толку за YIELD_DAYS дней отключаются.
Флаги: --dry-run (ничего не пишет), --no-claude (без веб-поиска), --if-pending (только очередь).
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aa import bot  # noqa: E402
from aa.boards import ATS_FEED, ATS_LINE, AtsTitle, ats_feed  # noqa: E402
from aa.core import ROOT, db, kv_get, kv_set, load_config, load_env  # noqa: E402
from aa.i18n import tr  # noqa: E402

log = logging.getLogger("aa.discover_companies")
VACANCY_BUDGET = 300   # вакансий к оценке от новых компаний за запуск (после быстрого разбора; ~20 вызовов на оценку)
PER_COMPANY = 10       # в бюджет идёт не больше стольких вакансий одной компании (сбор тоже берёт по 10 новых за раз)
YIELD_DAYS = 21        # компания из подбора, у которой за столько дней ни одна вакансия не прошла порог, отключается
YIELD_MIN_FOUND = 3    # ...если вакансий за это время было хотя бы столько
VISA_RE = re.compile(r"visa|sponsor|relocat|blue card|kennismigrant|work permit|umzug|переезд|релокац", re.I)
CC_PER_RUN = 60        # сколько компаний из списков Common Crawl проверять за неделю (по кругу, без повторов)
API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}


def companies_path(cfg: dict) -> Path:
    p = ROOT / cfg.get("boards", {}).get("companies_file", "companies.txt")
    example = ROOT / "companies.example.txt"
    if not p.exists() and example.exists():   # первый запуск: свой список начинается с примера
        p.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    return p


def known(p: Path) -> set[str]:
    out = set()
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            m = ATS_LINE.match(line.lstrip("# ").strip())
            if m:
                out.add(m.group(2).lower())
    return out


def claude_candidates(roles: str, conditions: str = "") -> list[dict]:
    from aa import llm
    if llm.provider() == "claude" and not llm.exe():
        return []
    prompt = (
        "Найди через веб-поиск компании, которые в 2026 году нанимают на такие роли:\n" + roles + "\n\n"
        "Учитывай условия кандидата (формат работы, регион, релокация):\n" + conditions + "\n\n"
        "Нужны только компании, у которых карьерная "
        "страница на Greenhouse (job-boards.greenhouse.io/<slug>), Lever (jobs.lever.co/<slug>), Ashby "
        "(jobs.ashbyhq.com/<slug>), SmartRecruiters (jobs.smartrecruiters.com/<slug>), Workable "
        "(apply.workable.com/<slug>), Recruitee (<slug>.recruitee.com), Personio (<slug>.jobs.personio.de) "
        "или Teamtailor (<slug>.teamtailor.com).\n"
        "Ищи и работодателей, и кадровые агентства в странах кандидата, на языке этих стран и на английском.\n"
        "Ответь ТОЛЬКО JSON-массивом до 40 объектов: "
        '[{"ats": "ashby", "slug": "examplecorp", "name": "Example Corp"}]. '
        "Slug бери только из адресов, которые реально видел в результатах поиска, ничего не выдумывай."
    )
    r = llm.run(prompt, "companies_search", timeout=900, tools="WebSearch", check=False)
    if not r.ok:
        log.warning("claude websearch: %s", r.error)
        return []
    out = r.text
    m = re.search(r"\[.*\]", out, re.S)
    try:
        items = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError:
        return []
    res = []
    for it in items:
        if isinstance(it, dict) and (it.get("ats") in API or it.get("ats") in ATS_FEED) and re.fullmatch(r"[A-Za-z0-9_.-]+", str(it.get("slug", ""))):
            res.append({"ats": it["ats"], "slug": it["slug"], "name": str(it.get("name") or it["slug"])[:60]})
    return res


def cc_candidates(con, have: set[str], limit: int = CC_PER_RUN) -> list[dict]:
    """Компании из списков Common Crawl (work/ats_cc/<система>.json), ещё не проверенные. Поровну с каждой системы."""
    import random
    d = ROOT / "work" / "ats_cc"
    pools = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        ats = f.stem
        slugs = [s for s in json.loads(f.read_text(encoding="utf-8")).get("slugs", [])
                 if s.lower() not in have and not kv_get(con, f"co_rejected:{s.lower()}")]
        random.shuffle(slugs)
        pools.append([{"ats": ats, "slug": s, "name": s.replace("-", " ").title()} for s in slugs])
    out = []
    while pools and len(out) < limit:
        for p in list(pools):
            if p:
                out.append(p.pop())
            else:
                pools.remove(p)
    return out[:limit]


def fit_jobs(c: httpx.Client, ats: str, slug: str, title_rx: AtsTitle,
             where: list[str] | None = None) -> tuple[int, list[dict]]:
    """(всего вакансий, [{title, location, text}] подходящих по названию и, если у профиля «только эти страны»,
    по стране)."""
    from aa import geo
    if ats in ATS_FEED:
        _, jobs = ats_feed(c, ats, slug)
        rows = [{"title": j["title"], "location": str(j.get("location") or ""), "remote": bool(j.get("remote")),
                 "text": j.get("description") or ""} for j in jobs]
    else:
        r = c.get(API[ats].format(slug))
        if r.status_code != 200:
            return 0, []
        d = r.json()
        jobs = d if isinstance(d, list) else d.get("jobs", [])

        def loc(j) -> str:
            x = j.get("location") or (j.get("categories") or {}).get("location") or ""
            return str(x.get("name") or "") if isinstance(x, dict) else str(x)
        rows = [{"title": j.get("title") or j.get("text") or "", "location": loc(j), "remote": False,
                 "text": j.get("descriptionPlain") or j.get("content") or ""} for j in jobs]
    fit = [x for x in rows if title_rx.search(x["title"]) and geo.location_ok(x["location"], x["remote"], where or [])]
    return len(rows), fit


def check(c: httpx.Client, ats: str, slug: str, title_rx: AtsTitle, where: list[str] | None = None) -> tuple[int, int]:
    """(всего вакансий, подходящих по названию и стране)."""
    total, fit = fit_jobs(c, ats, slug, title_rx, where)
    return total, len(fit)


def _triaged(found: list[dict]) -> dict[str, int]:
    """Сколько вакансий каждой компании пройдёт быстрый разбор названий (до PER_COMPANY от компании).
    Модель не ответила: считаем все подходящие по названию."""
    from aa import triage
    from aa.core import Vacancy
    vacs, owner = [], {}
    for f in found:
        for i, j in enumerate(f["fit"][:PER_COMPANY]):
            vid = f"{f['it']['ats']}:{f['it']['slug']}:{i}"
            owner[vid] = f["it"]["slug"].lower()
            vacs.append(Vacancy(id=vid, source="ats", url="", title=j["title"], company=f["it"]["name"],
                                location=j["location"]))
    kept = triage.keep(vacs, "co_triage") if vacs else set()
    out: dict[str, int] = {}
    for vid, key in owner.items():
        if kept is None or vid in kept:
            out[key] = out.get(key, 0) + 1
    return out


def _rank(f: dict) -> tuple:
    """Сначала компании с признаками визы и переезда, затем с большей долей подходящих вакансий."""
    visa = any(VISA_RE.search(j["title"] + " " + j["text"][:4000]) for j in f["fit"][:PER_COMPANY])
    return (not visa, -(f["passed"] / max(f["total"], 1)), -f["passed"])


def _prune(con, p: Path, cfg: dict) -> list[str]:
    """Компании, добавленные подбором больше YIELD_DAYS назад, у которых за это время вакансии были, но ни одна
    не набрала порог отклика: строка комментируется («# off ...»). Строки с # keep и без даты не трогаем."""
    if not p.exists():
        return []
    min_score = int(cfg.get("limits", {}).get("min_score_apply", 60))
    edge = date.today() - timedelta(days=YIELD_DAYS)
    since = (datetime.now(timezone.utc) - timedelta(days=YIELD_DAYS)).isoformat()
    out, off = [], []
    for line in p.read_text(encoding="utf-8").splitlines():
        m = ATS_LINE.match(line.strip())
        added = re.search(r"(\d{4}-\d{2}-\d{2})\)?\s*$", line)
        if m and not line.lstrip().startswith("#") and "keep" not in line.lower() and added \
                and date.fromisoformat(added.group(1)) <= edge:
            kind, slug = m.group(1), m.group(2)
            code = {"greenhouse": "gh"}.get(kind, kind)
            rows = con.execute("SELECT score FROM vacancies WHERE id LIKE ? AND found_at >= ?",
                               (f"ats:{code}:{slug}:%", since)).fetchall()
            if len(rows) >= YIELD_MIN_FOUND and not any((r[0] or 0) >= min_score for r in rows):
                off.append(f"{kind}:{slug}")
                line = tr("# off {p0} (за {p1} дней ни одна вакансия не прошла порог): {p2}",
                          p0=date.today().isoformat(), p1=YIELD_DAYS, p2=line.strip())
        out.append(line)
    if off:
        tmp = p.with_suffix(".tmp")
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        tmp.replace(p)
    return off


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    ap.add_argument("--if-pending", action="store_true",
                    help=tr("только отложенные компании; нет отложенных — ничего не делать (ежедневный запуск)"))
    args = ap.parse_args()
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    con = db()
    from aa import geo, profiles
    prof = profiles.active(con)
    rej = lambda key: f"co_rejected:{prof}:{key}"   # noqa: E731 — отказ свой у каждого профиля
    pending_in = json.loads(kv_get(con, "co_pending", "[]") or "[]")
    if args.if_pending and not pending_in:
        return
    p = companies_path(cfg)
    off = [] if args.dry_run or args.if_pending else _prune(con, p, cfg)
    have = known(p)
    title_rx = AtsTitle(cfg)
    where = geo.targets(cfg, con)
    roles = conditions = ""
    crit = ROOT / "profile" / "criteria.md"
    if crit.exists():
        text = crit.read_text(encoding="utf-8")
        m = re.search(r"## Целевые роли.*?\n(.*?)\n## ", text, re.S)
        roles = m.group(1).strip() if m else ""
        m = re.search(r"## (?:Формат|Условия|Локация|Удал)[^\n]*\n(.*?)(?:\n## |\Z)", text, re.S)
        conditions = m.group(1).strip() if m else ""

    cands = list(pending_in)
    if not args.if_pending:
        if not args.no_claude:
            cands += claude_candidates(roles, conditions)
        # новый профиль (мало своих компаний): архив проверяем шире, иначе узкие роли почти не попадаются
        cands += cc_candidates(con, have, CC_PER_RUN * 5 if len(have) < 5 else CC_PER_RUN)
    seen, found, rejected = set(), [], []
    with httpx.Client(timeout=20, follow_redirects=True) as c:
        for it in cands:
            key = it["slug"].lower()
            if key in have or key in seen or kv_get(con, rej(key)):
                continue
            seen.add(key)
            try:
                total, fit = fit_jobs(c, it["ats"], it["slug"], title_rx, where)
            except Exception as e:  # noqa: BLE001
                log.warning("%s:%s: %s", it["ats"], it["slug"], e)
                continue
            if total and fit:
                found.append({"it": it, "total": total, "fit": fit})
            else:
                rejected.append((it, total, 0))
    passed = _triaged(found) if found else {}
    for f in found:
        f["passed"] = passed.get(f["it"]["slug"].lower(), 0)
        if not f["passed"]:
            rejected.append((f["it"], f["total"], 0))
    found = sorted((f for f in found if f["passed"]), key=_rank)
    added, pending, used = [], [], 0
    for f in found:   # бюджет на вакансии, которые пройдут быстрый разбор (до PER_COMPANY от компании)
        if added and used + f["passed"] > VACANCY_BUDGET:
            pending.append(f["it"])
            continue
        added.append((f["it"], f["total"], f["passed"]))
        used += f["passed"]

    for it, total, n in added:
        log.info("+ %s:%s (%s) вакансий %s, пройдут разбор %s", it["ats"], it["slug"], it["name"], total, n)
    for it, total, n in rejected:
        log.info("- %s:%s вакансий %s, подходящих %s", it["ats"], it["slug"], total, n)
    if args.dry_run:
        return
    for it, _, _ in rejected:
        kv_set(con, rej(it["slug"].lower()), date.today().isoformat())
    kv_set(con, "co_pending", json.dumps(pending, ensure_ascii=False))
    if added:
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if "# Найдено автоматически" not in text:
            text = text.rstrip("\n") + tr("\n\n# Найдено автоматически\n")
        lines = [tr("{p0}:{p1:<22} # {p2} (добавлено {p3})", p0=it['ats'], p1=it['slug'], p2=it['name'], p3=date.today().isoformat()) for it, _, _ in added]
        shutil.copyfile(p, p.with_suffix(".txt.bak")) if p.exists() else None
        tmp = p.with_suffix(".tmp")
        tmp.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(p)
    if added or off:
        bot.send((tr("🏢 <b>Новые компании для откликов через сайт</b>: ") + ", ".join(
            f"{bot._e(it['name'])} ({n})" for it, _, n in added)
            + tr("\nВакансий к оценке: {p0}. Всего компаний: {p1}.", p0=used, p1=len(have) + len(added))
            + (tr(" Ещё подходят и ждут очереди: {p0}, подбор продолжится завтра.", p0=len(pending)) if pending else "")
            if added else "")
            + (tr("\n🧹 Отключены компании без толку за {p0} дней: {p1}", p0=YIELD_DAYS, p1=bot._e(", ".join(off))) if off else ""))


if __name__ == "__main__":
    main()
