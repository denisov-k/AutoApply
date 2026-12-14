"""Текст: очистка HTML и текстов для людей, обрезка, слова из названия вакансии, суммы и даты из строк."""
from __future__ import annotations
import re
from datetime import datetime, timedelta, timezone


def is_recent(ts: str | None, days: int) -> bool:
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= datetime.now(timezone.utc) - timedelta(days=days)


def parse_money(s: str | None) -> tuple[float | None, float | None, str | None, str]:
    """'$120k - $150k' / '$8,000/month' → (from, to, currency, period)."""
    if not s:
        return None, None, None, "month"
    cur = "USD" if "$" in s or "usd" in s.lower() else ("EUR" if "€" in s or "eur" in s.lower() else None)
    nums = []
    for m in re.finditer(r"(\d[\d,.\s]*)\s*(k)?", s, re.I):
        raw = re.sub(r"[,\s]", "", m.group(1))
        try:
            n = float(raw)
        except ValueError:
            continue
        if m.group(2):
            n *= 1000
        if n >= 100:
            nums.append(n)
    if not nums:
        return None, None, cur, "month"
    lo, hi = nums[0], (nums[1] if len(nums) > 1 else None)
    period = "year" if (hi or lo) > 30000 or re.search(r"year|annual|/yr|в год", s, re.I) else "month"
    if re.search(r"hour|/hr|в час", s, re.I):
        period = "hour"
    return lo, hi, cur, period


def clip(text: str, n: int) -> str:
    """Обрезать текст для сообщения по границе слова, с многоточием (а не посреди слова)."""
    text = " ".join((text or "").split())
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0] if " " in text[:n] else text[:n]
    return cut.rstrip(" ,.;:(-—") + "…"


def strip_html(html: str | None) -> str:
    if not html:
        return ""
    text = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def human_text(s: str) -> str:
    """Убирает типичные маркеры ИИ-текста: длинные/средние тире, ёлочки, двойные пробелы."""
    s = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1-\2", s)          # 3–4 → 3-4
    s = re.sub(r"\s*[—–]\s*", ", ", s)                       # остальные тире → запятая
    latin = len(re.findall(r"[A-Za-z]", s)) > len(re.findall(r"[А-Яа-яЁё]", s))
    s = re.sub(r"\s*(→|->)\s*", " to " if latin else " до ", s)
    s = s.replace("«", "\"").replace("»", "\"")
    s = re.sub(r",\s*([.!?,:])", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s


def humanize(obj):
    if isinstance(obj, dict):
        return {k: (human_text(v) if isinstance(v, str) and k in ("letter", "answer", "text", "value") else humanize(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [humanize(x) for x in obj]
    return obj


TITLE_NOISE = re.compile(r"\((?:[mwfdx]\s*/\s*){1,3}[mwfdx]\)|\b[mwfdx]/[mwfdx]/[mwfdx]\b|\(all genders?\)|[|–—\-,/()]", re.I)


def title_tokens(title: str) -> set[str]:
    return {w for w in re.findall(r"\w+", TITLE_NOISE.sub(" ", title.lower())) if len(w) > 1}
