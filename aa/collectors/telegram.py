"""Публичные Telegram-каналы через t.me/s: посты, дайджесты, ссылки на отклик."""
from __future__ import annotations

import hashlib
import html
import re
import time
from typing import Iterator
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from aa.core import ROOT, Vacancy
from aa.collectors.common import log
from aa.texttools import is_recent
from aa.web import clean_url, http_client, page_text
def tg_channels(cfg: dict) -> list[str]:
    p = ROOT / cfg["telegram"]["channels_file"]
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().lstrip("@")
        line = re.sub(r"^https?://t\.me/(s/)?", "", line).strip("/")
        if line:
            out.append(line)
    return out


CONTACT_RE = re.compile(r"((?<![\w./])@[A-Za-z][\w]{4,31})|([\w.+-]+@[\w-]+\.[\w.]+)|(https?://t\.me/\w+(?:/\d+)?(?![\w/]))")


def _tg_pages(c: httpx.Client, ch: str, days: int, max_pages: int = 8):
    """Листает t.me/s/<канал> назад (?before=<id>), пока посты свежее lookback."""
    before = None
    for _ in range(max_pages):
        url = f"https://t.me/s/{ch}" + (f"?before={before}" if before else "")
        try:
            r = c.get(url)
        except httpx.HTTPError as e:
            log.warning("tg %s: %s", ch, e)
            return
        if r.status_code != 200:
            log.warning("tg %s: HTTP %s", ch, r.status_code)
            return
        posts = BeautifulSoup(r.text, "html.parser").select(".tgme_widget_message")
        if not posts:
            return
        yield from posts
        ids = [int(p["data-post"].rsplit("/", 1)[-1]) for p in posts if p.get("data-post", "").rsplit("/", 1)[-1].isdigit()]
        oldest = posts[0].select_one("time[datetime]")
        if not ids or (oldest and not is_recent(oldest.get("datetime"), days)):
            return
        before = min(ids)
        time.sleep(1)


def telegram(channels: list[str], days: int, max_posts: int) -> Iterator[Vacancy]:
    with http_client() as c:
        for ch in channels:
            seen = 0
            for p in _tg_pages(c, ch, days):
                seen += 1
                if seen > max_posts:
                    break
                post_id = p.get("data-post", "")
                body = p.select_one(".tgme_widget_message_text")
                t = p.select_one("time[datetime]")
                ts = t.get("datetime", "") if t else ""
                if not body or not post_id or not is_recent(ts, days):
                    continue
                yield from tg_parse_post(p, ch, ts)
            time.sleep(1.5)


# Текст ссылки, по которой откликаются: «Откликнуться тут», «Job Description & Apply», «Подробнее по ссылке».
TG_APPLY_RE = re.compile(r"отклик|apply|подробн|описание ваканси|ссылк|узнать больше|читать|смотреть|job description|details|read more|view|"
                         r"анкет|форм[аеу]\b|заполн|резюме", re.I)


TG_SKIP_HOSTS = re.compile(r"^(www\.)?(t\.me|telegram\.me|telegram\.org)$", re.I)


# ссылки в дайджесте, которые не вакансии
TG_NOT_TITLE = re.compile(r"больше ваканси|все ваканси|другие ваканси|more jobs|all jobs|подпис|канал|реклам", re.I)


TG_SHORT_POST = 700   # короче этого пост считается шапкой: описание дочитываем со страницы по ссылке


def _tg_links(p, body) -> tuple[list[tuple[str, str]], str]:
    """Внешние ссылки поста (текст, url) без хэштегов и ссылок на Telegram, плюс ссылка из превью."""
    links, seen = [], set()
    for a in body.select("a[href]"):
        href = clean_url(a.get("href", ""))
        if not href.startswith("http") or TG_SKIP_HOSTS.match(urlparse(href).netloc):
            continue
        if href in seen:
            continue
        seen.add(href)
        links.append((a.get_text(" ", strip=True), href))
    for m in re.finditer(r"https?://[^\s<>\"')]+", body.get_text(" ", strip=True)):  # адреса, написанные текстом
        href = clean_url(m.group(0).rstrip(".,;"))
        if href not in seen and not TG_SKIP_HOSTS.match(urlparse(href).netloc):
            seen.add(href)
            links.append(("", href))
    pv = p.select_one("a.tgme_widget_message_link_preview[href]")
    preview = clean_url(pv.get("href", "")) if pv else ""
    return links, preview


TG_POST_RE = re.compile(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,})/(\d+)/?(?:\?.*)?$")


TG_OPEN_RE = re.compile(r"открыть|ваканси|подробн|читать|смотреть|оригинал|источник|отклик|apply|details|read more|view", re.I)


TG_DIGEST_HEAD = re.compile(r"дайджест|подборк|━|^#", re.I)


def _tg_reposts(body, ch: str, post_id: str, ts: str) -> list[Vacancy]:
    """Ссылки «Открыть вакансию» на посты других каналов. Каждая даёт вакансию с id исходного поста
    (так она не задвоится, если тот канал тоже читаем); описание и контакт дочитывает tg_details."""
    rest = body.get_text("\n", strip=True)
    out, seen = [], set()
    for a in body.select("a[href]"):
        m = TG_POST_RE.match(a.get("href", ""))
        label = a.get_text(" ", strip=True)
        if not m or m.group(1).lower() == ch.lower() or not label or not TG_OPEN_RE.search(label):
            continue
        block, found, tail = rest.partition(label)
        if not found:
            continue
        rest = tail
        key = f"{m.group(1)}/{m.group(2)}"
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        title = ""
        for i, ln in enumerate(lines):   # название идёт после значка 📌, на той же или следующей строке
            if "📌" in ln:
                title = ln.replace("📌", "").strip() or (lines[i + 1] if i + 1 < len(lines) else "")
                lines = lines[i:]
                break
        title = title or next((ln for ln in lines if len(ln) >= 12 and not TG_DIGEST_HEAD.search(ln)), "")
        if not title or key in seen:
            continue
        seen.add(key)
        out.append(Vacancy(
            id=f"tg:{key}", source="tg", url=f"https://t.me/{key}", title=html.unescape(title)[:140], company="",
            description="\n".join(lines)[:1500], posted_at=ts, contact="",
            extra={"channel": m.group(1), "via": f"https://t.me/{post_id}", "tg_post": True, "needs_details": True},
        ))
    return out


def tg_post(key: str) -> Vacancy | None:
    """Один пост канала по адресу «канал/номер» (страница-виджет Telegram), разобранный как обычная вакансия."""
    ch = key.split("/", 1)[0]
    with http_client() as c:
        r = c.get(f"https://t.me/{key}?embed=1", follow_redirects=True)
    p = BeautifulSoup(r.text, "html.parser").select_one(".tgme_widget_message[data-post]")
    if r.status_code != 200 or not p:
        return None
    got = [v for v in tg_parse_post(p, ch) if v.id == f"tg:{key}"]
    return got[0] if got else None


def tg_parse_post(p, ch: str, ts: str = "") -> list[Vacancy]:
    """Пост канала -> вакансии. Обычный пост даёт одну (со ссылкой на отклик в extra.apply_url),
    пост-дайджест (список вакансий ссылками) даёт по одной на каждую ссылку."""
    post_id = p.get("data-post", "")
    body = p.select_one(".tgme_widget_message_text")
    if not body or not post_id:
        return []
    text = body.get_text("\n", strip=True)
    links, preview = _tg_links(p, body)
    apply = [u for t, u in links if TG_APPLY_RE.search(t)]
    titled = [(t, u) for t, u in links if len(t) >= 12 and not TG_APPLY_RE.search(t) and not TG_NOT_TITLE.search(t)]
    if not apply:  # пост пересказывает вакансии из других каналов и ссылается на исходные посты
        reposts = _tg_reposts(body, ch, post_id, ts)
        if reposts:
            return reposts
    if not apply and len(titled) >= 3:  # дайджест
        out = []
        lines = text.split("\n")
        for t, u in titled:
            ctx = ""
            for i, ln in enumerate(lines):  # текст рядом со ссылкой: компания, формат, город
                if t[:25] in ln:
                    ctx = " ".join(lines[i:i + 3])[:300]
                    break
            key = hashlib.md5(u.encode()).hexdigest()[:8]
            out.append(Vacancy(
                id=f"tg:{post_id}#{key}", source="tg", url=u, title=html.unescape(t)[:140], company="",
                description=(ctx or t), posted_at=ts, contact="",
                extra={"channel": ch, "post": f"https://t.me/{post_id}", "apply_url": u, "digest": True, "needs_details": True},
            ))
        return out
    if len(text) < 150:
        return []
    hrefs = " ".join(a.get("href", "") for a in body.select("a"))
    contacts = [m.group(0) for m in CONTACT_RE.finditer(text + " " + hrefs)]
    extra = {"channel": ch}
    apply_url = apply[0] if apply else (links[0][1] if len(links) == 1 else preview)
    if apply_url:
        extra["apply_url"] = apply_url
        if len(text) < TG_SHORT_POST:  # в посте только шапка, само описание по ссылке («Смотреть вакансию»)
            extra["needs_details"] = True
    first_line = html.unescape(text.split("\n", 1)[0])[:140]
    return [Vacancy(
        id=f"tg:{post_id}", source="tg", url=f"https://t.me/{post_id}", title=first_line,
        company="", description=text[:6000], posted_at=ts,
        contact=", ".join(dict.fromkeys(contacts))[:300], extra=extra,
    )]


def tg_details(v: Vacancy) -> Vacancy:
    """Вакансия из дайджеста или короткий пост: описание берём со страницы по ссылке."""
    if v.extra.get("tg_post"):   # вакансия из пересказа: дочитываем исходный пост в его канале
        v.extra.pop("needs_details", None)
        src = tg_post(v.id.split(":", 1)[1])
        if src is None:
            v.extra["thin"] = True
            return v
        v.description = f"{v.title}\n\n{src.description}"[:6000]
        v.contact = src.contact
        if src.extra.get("apply_url"):
            v.extra["apply_url"] = src.extra["apply_url"]
        if src.extra.get("needs_details"):   # в исходном посте тоже только шапка и ссылка на описание
            v.extra["needs_details"] = True
            v.extra.pop("tg_post")
            return tg_details(v)
        return v
    text, final = page_text(v.extra.get("apply_url") or v.url)
    v.extra.pop("needs_details", None)
    if final:
        v.extra["apply_url"] = final
        if v.extra.get("digest"):   # у обычного поста адресом остаётся сам пост
            v.url = final
    if len(text) >= 200:
        v.description = f"{v.title}\n{v.description}\n\n{text}"[:6000]
    else:
        v.extra["thin"] = True  # страница не отдала описание (JS или защита): оценка только по названию
    return v
