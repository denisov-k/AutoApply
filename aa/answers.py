"""База ответов владельца на вопросы форм: таблица answers в базе, profile/answers.md — её текстовый вид.

Раньше answers.md целиком уходил в каждую задачу формы: с ростом файла туда попадали ответы для чужих стран
(зарплата для Германии во французской форме), а один и тот же вопрос копился строками с разной формулировкой.

Теперь:
- у ответа есть область, разобранная в коды: «везде», страны (ISO, «страны ЕС» = все страны ЕС; [Германия] и [DE] —
  одно и то же), компания, тип вакансии;
- в задачу формы идут только ответы, верные для этой вакансии: везде, её страна, её компания, типы вакансий
  (тип решает модель); страна вакансии неизвестна — все;
- новый ответ на тот же по смыслу вопрос в той же области заменяет старый, а не копится рядом (похожесть по словам
  вопроса: без служебных слов, на любом языке);
- у ответа считается, сколько раз и когда он шёл в формы: видно, что устарело.

answers.md по-прежнему можно править руками: правка видна по отпечатку файла и перечитывается в базу при следующем
обращении (счётчики у тех же вопросов сохраняются). Записи из кода сразу переписывают файл.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timezone

from aa import geo
from aa.core import ROOT, db, kv_get, kv_set
from aa.i18n import tr

ANSWERS = ROOT / "profile" / "answers.md"
HEADER = ("# Ответы на вопросы из форм\n\nClaude берёт ответ отсюда, если вопрос в форме тот же по смыслу. В квадратных скобках область:\n[везде], страна ([США], [Германия]) или тип вакансии. Ответ действует только в своей области.\nФайл можно править руками.\n\n")
LINE_RE = re.compile(r"^- \[(?P<scope>[^\]]*)\]\s*(?P<q>.+?)\s*→\s*(?P<a>.*?)(?:\s*\((?P<d>\d{4}-\d{2}-\d{2})\))?\s*$")
EU = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU",
      "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"}
EU_RE = re.compile(r"\bЕС\b|\bEU\b|евросоюз|европ|europe|\bEEA\b|шенген|schengen", re.I)
ALL_RE = re.compile(r"^\s*(везде|everywhere|all|любые|все)?\s*$", re.I)
TYPE_RE = re.compile(r"ваканс|тип|роль|roles?\b|позици|it-|engineer|developer|lead|manager", re.I)
STOP = set("""a an the and or of to for in on at by with your you do does did are is be have has can will would
what which when how who whom this that these those it its as from please our we us if any there their
и в во на по для с со к ко о об от до из у за ли не нет да ваш ваша ваше ваши вы как какой какая какие что
это эта этот при или же бы поле формы форма field form""".split())
SIMILAR = 0.6


def _norm_words(q: str) -> set[str]:
    words = re.findall(r"[^\W\d_]{3,}", (q or "").lower())
    return {w[:6] for w in words if w not in STOP}   # обрезка — грубая основа слова: authorisation / authorization


def similarity(q1: str, q2: str) -> float:
    a, b = _norm_words(q1), _norm_words(q2)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def scope_key(scope: str) -> tuple[str, frozenset]:
    """Область ответа: ("all"), ("countries", коды), ("type", слова), ("company", слова)."""
    s = (scope or "").strip()
    if ALL_RE.match(s):
        return "all", frozenset()
    codes: set[str] = set()
    if re.fullmatch(r"[A-Z]{2}", s):
        codes = {"GB" if s == "UK" else s}
    else:
        if EU_RE.search(s):
            codes |= EU
        codes |= geo.countries_in(s)
    if codes:
        return "countries", frozenset(codes)
    words = frozenset(_norm_words(s))
    return ("type" if TYPE_RE.search(s) else "company"), words


def applies(scope: str, company: str, location: str, title: str) -> bool:
    kind, val = scope_key(scope)
    if kind in ("all", "type"):
        return True
    if kind == "countries":
        where = geo.countries_in(location or "")
        return not where or bool(where & val)
    have = _norm_words(f"{company} {title}")
    return bool(val) and val <= have


# ---------------------------------------------------------------- хранение

def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def parse(text: str) -> list[dict]:
    out = []
    for ln in text.splitlines():
        m = LINE_RE.match(ln.strip())
        if m:
            out.append({"scope": m["scope"].strip(), "question": " ".join(m["q"].split()),
                        "answer": " ".join(m["a"].split()), "day": m["d"] or ""})
    return out


def sync(con=None):
    """answers.md правили руками (или база пустая): перечитать файл в базу. Счётчики у тех же вопросов сохраняются."""
    con = con or db()
    text = ANSWERS.read_text(encoding="utf-8") if ANSWERS.exists() else ""
    h = _hash(text)
    if kv_get(con, "answers_md", "") == h:
        return con
    old = {(r["scope"], r["question"]): r for r in con.execute("SELECT * FROM answers").fetchall()}
    con.execute("DELETE FROM answers")
    for e in parse(text):
        prev = old.get((e["scope"], e["question"]))
        con.execute("INSERT INTO answers(scope, question, answer, day, source, uses, last_used) VALUES (?,?,?,?,?,?,?)",
                    (e["scope"], e["question"], e["answer"], e["day"], prev["source"] if prev else "file",
                     prev["uses"] if prev else 0, prev["last_used"] if prev else None))
    kv_set(con, "answers_md", h)
    con.commit()
    return con


def export(con) -> None:
    lines = [f"- [{r['scope']}] {r['question']} → {r['answer']}" + (f" ({r['day']})" if r["day"] else "")
             for r in con.execute("SELECT * FROM answers ORDER BY id").fetchall()]
    text = HEADER + "\n".join(lines) + ("\n" if lines else "")
    ANSWERS.parent.mkdir(parents=True, exist_ok=True)
    if ANSWERS.exists():   # прошлый вид файла: строки, которые не разобрались (опечатка в ручной правке), не пропадут
        ANSWERS.with_name("answers.md.bak").write_text(ANSWERS.read_text(encoding="utf-8"), encoding="utf-8")
    ANSWERS.write_text(text, encoding="utf-8")
    kv_set(con, "answers_md", _hash(text))
    con.commit()


def add(question: str, answer: str, scope: str = "", source: str = "owner") -> str:
    """Записать ответ. Тот же по смыслу вопрос в той же области заменяется. Возвращает added / replaced / same."""
    con = sync()
    scope = (scope or tr("везде")).strip()
    q, a = " ".join(question.split()), " ".join(answer.split())
    key = scope_key(scope)
    best, best_sim = None, 0.0
    for r in con.execute("SELECT * FROM answers").fetchall():
        if scope_key(r["scope"]) != key:
            continue
        sim = 1.0 if r["question"].lower() == q.lower() else similarity(r["question"], q)
        if sim > best_sim:
            best, best_sim = r, sim
    today = date.today().isoformat()
    if best is not None and best_sim >= SIMILAR:
        if best["answer"] == a:
            return "same"   # формы спрашивают одно и то же много раз
        con.execute("UPDATE answers SET question=?, answer=?, day=?, source=?, scope=? WHERE id=?",
                    (q, a, today, source, scope, best["id"]))
        res = "replaced"
    else:
        con.execute("INSERT INTO answers(scope, question, answer, day, source) VALUES (?,?,?,?,?)",
                    (scope, q, a, today, source))
        res = "added"
    export(con)
    return res


def rows(con=None) -> list:
    return sync(con).execute("SELECT * FROM answers ORDER BY id").fetchall()


def for_vacancy(company: str = "", location: str = "", title: str = "", count: bool = True) -> str:
    """Ответы, верные для этой вакансии (страна, компания; «везде» и типы вакансий — всегда), текстом для задачи.
    count: отметить, что ответы ушли в форму (сколько раз и когда)."""
    con = sync()
    use = [r for r in con.execute("SELECT * FROM answers ORDER BY id").fetchall()
           if applies(r["scope"], company or "", location or "", title or "")]
    if not use:
        return tr("(пока пусто)")
    if count:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        con.executemany("UPDATE answers SET uses=uses+1, last_used=? WHERE id=?", [(now, r["id"]) for r in use])
        con.commit()
    return "\n".join(f"- [{r['scope']}] {r['question']} → {r['answer']}" for r in use)


def all_text() -> str:
    return "\n".join(f"- [{r['scope']}] {r['question']} → {r['answer']}" for r in rows()) or tr("(пока пусто)")
