"""Ответы работодателей на почту: письма из ящика владельца (IMAP) → в бот.

Раз в 15 минут (из watch) читаем новые письма во входящих и в спаме. Письмо привязываем к вакансии, на которую
откликались не через hh: ответ на наше письмо (In-Reply-To), домен отправителя или название компании.
Claude разбирает письмо: приглашение, отказ, тестовое, вопрос, автоответ. Приглашение, тестовое и вопрос
приходят в бот со сводкой и черновиком ответа (Отправить / Править / Пропустить), отказ: короткой строкой.
Рассылки и автоответы «мы получили ваш отклик» не беспокоят. Письма hh.ru здесь не разбираются (их видит watch через API).
"""
from __future__ import annotations

import email
import imaplib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from urllib.parse import urlparse

from aa.apply import mail
from aa.core import Vacancy, db, kv_get, kv_set, now_iso
from aa.vacancies import upsert_vacancy
from aa.i18n import tr
from aa import llm
from aa import telegram
from aa.scoring.brain import profile_text
from aa.llm import ask, extract_json
from aa.telegram import esc as _e
from aa import profiles
from aa.apply import subscribe
from aa import prompts

log = logging.getLogger("aa.replies.inbox")
MAX_SCAN = 300          # писем за проход: просмотр заголовков дешёвый
MAX_CLAUDE = 10         # писем за проход, которые разбирает Claude (остальные в следующий раз)
ALERTS_FOLDER = "Job alerts"   # разобранные рассылки вакансий переносятся сюда ([mail] alerts_folder, "" = не переносить)
FIRST_DAYS = 14          # первый запуск: разобрать письма за две недели

# Домены, по которым нельзя узнать компанию: почтовые сервисы, площадки, ATS
GENERIC = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com", "me.com",
           "mail.ru", "yandex.ru", "ya.ru", "bk.ru", "inbox.ru", "list.ru", "proton.me", "protonmail.com",
           "ycombinator.com", "t.me", "telegram.org", "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com",
           "getmatch.ru", "habr.com", "wantapply.com", "linkedin.com", "remotive.com", "remoteok.com", "himalayas.app",
           "weworkremotely.com", "cryptojobslist.com", "hh.ru", "hh.kz", "headhunter.ru", "smartrecruiters.com",
           "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "breezy.hr", "jobvite.com", "workday.com",
           "myworkdayjobs.com", "icims.com", "huntflow.ru", "potok.io", "notion.so", "notion.site", "google.com",
           "forms.gle", "typeform.com", "teletype.in", "github.com", "geekjob.ru"}
SKIP_SENDERS = re.compile(r"hh\.ru|headhunter|getmatch\.ru$|apple\.com|icloud\.com|github\.com|google\.com|telegram", re.I)
JOB_RE = re.compile(r"interview|application|applied|candida|position|role|offer|assessment|assignment|recruit|hiring|"
                    r"собеседован|отклик|вакан|кандидат|оффер|тестов|резюме|созвон|рекрут", re.I)
# Автоответ «получили отклик» по теме письма: без Claude
# Служебные письма с кодом для отклика или входа: не ответ работодателя, владельцу не показываются
CODE_MAIL_RE = re.compile(r"security code|verification code|confirmation code|one.?time (pass)?code|OTP|"
                          r"verify your (email|application)|код подтверждения|код для входа|одноразовый код", re.I)
ACK_RE = re.compile(r"thanks? (you )?for (applying|your (job )?application|your interest)|application (was )?received|"
                    r"received your (application|resume|cv)|got your application|we got it|"
                    r"благодарим за отклик|спасибо за отклик|ваш отклик получен|получили ваш отклик", re.I)
# Отклик не завершён: сайт ждёт перехода по ссылке из письма (JOIN и другие системы с подтверждением почтой)
CONFIRM_RE = re.compile(r"(complete|finish|finali[sz]e|confirm|continue) your (job )?application|"
                        r"application (is )?(almost complete|incomplete|not (yet )?(been )?submitted)|"
                        r"bewerbung (abschließen|vervollständigen|bestätigen)|(schließe|bestätige) deine bewerbung|"
                        r"(завершите|подтвердите) (ваш )?(отклик|заявку)|отклик не (завершён|отправлен)", re.I)
CONFIRM_LINK_RE = re.compile(r"complete|finish|finali[sz]e|confirm|continue|verify|abschließen|bestätig|vervollständig|"
                             r"заверш|подтверд|продолж", re.I)
CONFIRM_SKIP_RE = re.compile(r"unsubscribe|legal|terms|privacy|impressum|datenschutz|abmelden|отписат", re.I)

# Рассылки вакансий с сайтов (подписка владельца на его почту): вакансии из них уходят в обычный поиск.
ALERT_SENDERS = re.compile(r"(^|\.)(indeed\.[a-z.]+|linkedin\.com|stepstone\.[a-z.]+|glassdoor\.[a-z.]+|adzuna\.[a-z.]+|"
                           r"totaljobs\.com|reed\.co\.uk|monster\.[a-z.]+|xing\.com|werk\.nl|nationalevacaturebank\.nl|"
                           r"jooble\.[a-z.]+|careerjet\.[a-z.]+|welcometothejungle\.com|randstad\.[a-z.]+|tempo-team\.[a-z.]+|"
                           r"arbeitsagentur\.de|europa\.eu|jobbird\.com|indeedemail\.com)$", re.I)
# Тема письма-рассылки на основных языках (вакансии, работа, предложения): en, nl, de, fr, es, it, pt, pl, cs, sv, fi, ru, uk
ALERT_RE = re.compile(r"\bjobs?\b|vacature|vacanc|vakatur|stellen|job ?alert|jobagent|\bemplois?\b|offres? d|empleo|"
                      r"ofertas?|lavoro|offert[ae]|\bvagas?\b|oferty|ofert\b|prac[ay]\b|pozic|nabídk|\bjobb|työpaik|"
                      r"ваканси|подборк|работ[аы]|робот[аи]", re.I)


def _domain(host: str) -> str:
    host = (host or "").lower().split(":")[0].strip(".")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _norm(s: str) -> str:
    s = re.sub(r"\(.*?\)|\b(inc|llc|ltd|gmbh|ооо|ao|corp|labs?|technologies|group)\b\.?", " ", (s or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]", " ", s)).strip()


def _candidates(con) -> list:
    since = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    return con.execute("SELECT rowid,* FROM vacancies WHERE source!='hh' AND applied_at IS NOT NULL AND applied_at>? "
                       "ORDER BY applied_at DESC LIMIT 300", (since,)).fetchall()


def _match(rows, msg, sender: str, subject: str, body: str):
    """Вакансия по письму: ответ на наше письмо, домен отправителя, название компании."""
    refs = f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"
    sdom = _domain(sender.rsplit("@", 1)[-1])
    head = _norm(f"{mail.hdr(msg, 'From')} {subject}")
    text = _norm(body[:3000])
    by_name = None
    for r in rows:
        ex = json.loads(r["extra"] or "{}")
        if ex.get("mail_msgid") and ex["mail_msgid"] in refs:
            return r
        doms = {_domain(urlparse(u).hostname or "") for u in (r["url"], ex.get("apply_url"), ex.get("form_url")) if u}
        if ex.get("mail_to"):
            doms.add(_domain(ex["mail_to"].rsplit("@", 1)[-1]))
        if sdom not in GENERIC and sdom in doms - GENERIC:
            return r
        name = _norm(r["company"])
        if by_name is None and len(name) >= 3 and (re.search(rf"\b{re.escape(name)}\b", head) or
                                                    (len(name) >= 5 and re.search(rf"\b{re.escape(name)}\b", text))):
            by_name = r
    return by_name


def _clean(body: str) -> str:
    """Без цитаты нашего письма и лишних пустых строк."""
    out = []
    for line in body.splitlines():
        if re.match(r"\s*(On .{5,80} wrote:|.{0,60}\d{4}.{0,40}пишет:|-----Original Message|From: )", line):
            break
        if not line.lstrip().startswith(">"):
            out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()[:4000]


def _classify(rows, vac, sender: str, subject: str, body: str) -> dict:
    lst = "\n".join(f"v{r['rowid']} | {r['company']} | {r['title']}" for r in rows[:40])
    hint = tr("\nСкорее всего письмо по вакансии v{p0} ({p1}).\n", p0=vac['rowid'], p1=vac['company']) if vac else ""
    prompt = prompts.load("mail_classify").format(vacancies=lst or "(нет)", hint=hint, sender=sender, subject=subject, body=body,
                           profile=profile_text()) + prompts.load("human_style")
    data = extract_json(ask(prompt, "inbox", timeout=600))
    return data if isinstance(data, dict) else {}


NOREPLY_RE = re.compile(r"^(no-?reply|do-?not-?reply|donotreply|notifications?|mailer|support)[@+.-]", re.I)
URL_RE = re.compile(r"<?(https?://[^\s<>\"]+)>?")
ACTION_RE = re.compile(r"interview|assessment|test|form|proceed|start|schedul|book|calendly|meet|zoom|teams|apply|"
                       r"application|task|challenge|собесед|интервью|тест|анкет|запис", re.I)


def _short_body(body: str, limit: int = 1200) -> str:
    """Текст письма для карточки: длинные ссылки — одним доменом (они есть кнопкой), без лишних пустых строк."""
    body = URL_RE.sub(lambda m: f"[{urlparse(m.group(1)).hostname or 'ссылка'}]", body or "")
    body = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", body)).strip()
    return body[:limit] + ("…" if len(body) > limit else "")


def action_link(body: str) -> str:
    """Ссылка, по которой нужно действие (интервью, тестовое, анкета): первая подходящая, без юридических и отписки."""
    for u in dict.fromkeys(m.group(1).rstrip(".,)>") for m in URL_RE.finditer(body or "")):
        if CONFIRM_SKIP_RE.search(u) or re.search(r"\.(png|jpe?g|gif|svg)(\?|$)", u, re.I):
            continue
        if ACTION_RE.search(u):
            return u
    return ""


def card(row) -> tuple[str, list]:
    """Карточка письма: суть и действие сверху, текст письма свёрнут. Кнопки по виду: на адрес noreply ответа нет,
    у приглашения и тестового — ссылка, если она в письме есть."""
    icon = {"invite": "📅", "test": "🧪", "question": "❓"}.get(row["kind"], "✉️")
    text = tr("{p0} <b>{p1}</b>\nОт: {p2}\n\n<blockquote expandable>{p3}</blockquote>",
              p0=icon, p1=_e(row['summary'] or row['subject'] or '')[:600], p2=_e(row['from_addr']),
              p3=_e(_short_body(row['body'] or '')))
    key = row["key"]
    noreply = bool(NOREPLY_RE.match(row["from_addr"] or ""))
    buttons = []
    link = action_link(row["body"] or "") if row["kind"] in ("invite", "test") else ""
    if link:
        buttons.append([(tr("🔗 Открыть ссылку из письма"), link)])
    if noreply:
        buttons.append([(tr("👌 Понятно"), f"e:skip:{key}")])
    elif (row["answer"] or "").strip():
        text += tr("\n\nЧерновик ответа:\n<pre>{p0}</pre>", p0=_e(row['answer']))
        buttons.append([(tr("✅ Отправить"), f"e:send:{key}"), (tr("✏️ Править"), f"e:edit:{key}"), ("⏭", f"e:skip:{key}")])
    else:
        buttons.append([(tr("✏️ Написать ответ"), f"e:edit:{key}"), ("⏭", f"e:skip:{key}")])
    return text, buttons


def _supersede(con, key: str, vacancy_id: str, sender: str) -> None:
    """Новое письмо в той же переписке: старые карточки без ответа закрываются, остаётся одна, по последнему письму."""
    if not vacancy_id:
        return
    for (old,) in con.execute("SELECT key FROM mail_replies WHERE vacancy_id=? AND from_addr=? AND status='pending' "
                              "AND key!=?", (vacancy_id, sender, key)).fetchall():
        con.execute("UPDATE mail_replies SET status='superseded' WHERE key=?", (old,))
        mid = kv_get(con, f"mail_card:{old}", "")
        if mid:
            try:
                telegram.api("editMessageReplyMarkup", chat_id=telegram.chat_id(), message_id=int(mid),
                             reply_markup=telegram.markup([[(tr("↪️ есть письмо новее, ниже"), "noop")]]))
            except Exception as e:  # noqa: BLE001
                log.info("карточка письма %s: %s", old, e)
    con.commit()

def reply(row) -> None:
    """Ответ на письмо работодателя с ящика владельца (в той же цепочке)."""
    sender = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    ru = bool(re.search(r"[а-яё]", row["answer"] or "", re.I))
    msg = EmailMessage()
    msg["From"] = formataddr((os.environ.get("SMTP_NAME_RU" if ru else "SMTP_NAME_EN") or "", sender))
    msg["To"] = row["from_addr"]
    subj = row["subject"] or ""
    msg["Subject"] = subj if re.match(r"(?i)re:", subj) else f"Re: {subj}"
    if row["msgid"]:
        msg["In-Reply-To"] = row["msgid"]
        msg["References"] = f"{row['refs'] or ''} {row['msgid']}".strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(row["answer"])
    smtp = mail.connect()
    try:
        smtp.send_message(msg)
        mail.save_sent(msg)
    finally:
        smtp.quit()


def _new_uids(im, folder: str, con) -> tuple[str, list[bytes]]:
    if im.select(folder, readonly=True)[0] != "OK":
        return "", []
    v = (im.response("UIDVALIDITY")[1] or [b"0"])[0]
    validity = v.decode() if isinstance(v, bytes) else str(v or "0")
    key = f"inbox:{folder}"
    saved = (kv_get(con, key, "") or "").split(":")
    if len(saved) == 2 and saved[0] == validity:
        _, data = im.uid("search", None, f"UID {int(saved[1]) + 1}:*")
        uids = [u for u in (data[0] or b"").split() if int(u) > int(saved[1])]
    else:
        day = (datetime.now(timezone.utc) - timedelta(days=FIRST_DAYS)).strftime("%d-%b-%Y")
        _, data = im.uid("search", None, f'(SINCE "{day}")')
        uids = (data[0] or b"").split()
    return validity, uids


def poll(cfg: dict, stats: dict, errors: list[str]) -> None:
    if not mail.configured() or not cfg.get("mail", {}).get("read_replies", True):
        return
    con = db()
    me = (os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "").lower()
    rows = _candidates(con)
    calls = [0]
    try:
        with mail.imap() as im:
            for folder in mail.folders(im):
                try:
                    validity, uids = _new_uids(im, folder, con)
                except Exception as e:  # noqa: BLE001
                    log.warning("inbox %s: %s", folder, e)
                    continue
                saved = (kv_get(con, f"inbox:{folder}", "") or "").split(":")
                last = int(saved[1]) if len(saved) == 2 and saved[0] == validity else 0
                moves: list[bytes] = []
                for uid in uids[:MAX_SCAN]:
                    if calls[0] >= MAX_CLAUDE:
                        break
                    try:
                        _handle(con, im, folder, uid, rows, me, stats, calls,
                                alerts=cfg.get("mail", {}).get("job_alerts", True), moves=moves)
                    except Exception as e:  # noqa: BLE001
                        log.exception("inbox: письмо %s", uid)
                        errors.append(f"почта: разбор письма: {type(e).__name__}")
                        break   # письмо разберём в следующий раз (например, кончились лимиты Claude)
                    last = max(last, int(uid))
                if uids:
                    kv_set(con, f"inbox:{folder}", f"{validity}:{last}")
                    con.commit()
                try:
                    stats["alert_moved"] = stats.get("alert_moved", 0) + move_alerts(
                        im, folder, moves, cfg.get("mail", {}).get("alerts_folder", ALERTS_FOLDER))
                except Exception as e:  # noqa: BLE001
                    log.warning("inbox: перенос рассылок в папку: %s", e)
                if calls[0] >= MAX_CLAUDE:
                    break
        telegram.alert_clear("imap_login")
    except imaplib.IMAP4.error as e:   # сервер отказал во входе или в команде: дело в ящике или пароле
        log.warning("inbox: IMAP: %s", e)
        errors.append(f"почта: чтение ответов: {type(e).__name__}")
        telegram.alert_once("imap_login", tr("⚠️ Не удалось прочитать почту (ответы работодателей). Проверьте пароль приложения: scripts/mail_setup.py"), hours=24)
    except Exception as e:  # noqa: BLE001
        log.exception("inbox: чтение почты")   # занятая база, сеть и т.п.: пароль ни при чём, письма разберём в следующий раз
        errors.append(f"почта: чтение ответов: {type(e).__name__}")


def _alert_domain(con, domain: str) -> str:
    """Отправитель рассылки вакансий: "known" (известная площадка), "suggested" (площадку подобрал бот пользователю,
    /alerts find: письма с mail.pracuj.pl считаются рассылкой, если подобран pracuj.pl) или ""."""
    if ALERT_SENDERS.search(domain):
        return "known"
    sugg = [x for raw in profiles.kv_all("alert_suggestions", con) for x in json.loads(raw or "[]")]
    for x in sugg:   # рассылки всех профилей: письмо придёт, какой бы профиль ни был активен
        host = (urlparse(x.get("url") or "").hostname or "").lower().removeprefix("www.")
        base = ".".join(host.split(".")[-2:]) if host else ""
        if base and (domain == base or domain.endswith("." + base)):
            return "suggested"   # тему не проверяем: если в письме нет вакансий, Claude вернёт []
    return ""


def _links(msg) -> tuple[list[tuple[str, str]], str]:
    """(текст, адрес) ссылок из HTML-части письма и её текст (в рассылках он полнее текстовой части)."""
    from bs4 import BeautifulSoup
    html_part = next((p for p in msg.walk() if p.get_content_type() == "text/html"), None)
    if not html_part:
        return [], ""
    raw = html_part.get_payload(decode=True) or b""
    soup = BeautifulSoup(raw.decode(html_part.get_content_charset() or "utf-8", "replace"), "html.parser")
    for t in soup(["style", "script", "head"]):
        t.decompose()
    text = re.sub(r"\n\s*\n+", "\n", soup.get_text("\n"))
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href, label = a["href"].strip(), " ".join(a.get_text(" ").split())
        if href.startswith("http") and 3 <= len(label) <= 200 and href not in seen:
            seen.add(href)
            out.append((" ".join(a.get_text(" ").split()), href))
    return out[:120], text


REPLY_RE = re.compile(r"^\s*(re|aw|sv|antw|ответ|отв|fwd?|wg|pd)\s*(\[\d+\])?\s*:", re.I)


def is_reply(msg, subject: str) -> bool:
    """Письмо в ветке (ответ или пересылка): автоответы «получили отклик» так не приходят."""
    return bool(REPLY_RE.match(subject or "") or msg.get("In-Reply-To"))


def confirm_link(links: list[tuple[str, str]], domain: str) -> str:
    """Ссылка «завершить отклик» из письма: по тексту кнопки, иначе первая ссылка на сайт отправителя."""
    ok = [(t, h) for t, h in links if not CONFIRM_SKIP_RE.search(f"{t} {h}")]
    for t, h in ok:
        if CONFIRM_LINK_RE.search(t):
            return h
    base = ".".join(domain.split(".")[-2:])
    return next((h for _, h in ok if (urlparse(h).hostname or "").endswith(base)), "")


def _alert(con, msg, domain: str, subject: str, stats: dict, calls: list) -> None:
    """Письмо-рассылка вакансий: Claude выписывает вакансии, они идут в обычный поиск (source alert)."""
    import hashlib

    links, html_text = _links(msg)
    if not links:
        return
    calls[0] += 1
    plain = _clean(mail.msg_text(msg))
    prompt = prompts.load("mail_alert").format(site=domain, text=(html_text if len(html_text) > len(plain) else plain)[:6000],
                                 links="\n".join(f"[{i}] {t}" for i, (t, _) in enumerate(links)))
    data = llm.extract_json(llm.ask(prompt, "alert", timeout=300))
    new = 0
    for it in data if isinstance(data, list) else []:
        try:
            href = links[int(it.get("link"))][1]
        except (TypeError, ValueError, IndexError):
            continue
        title, company = (it.get("title") or "").strip(), (it.get("company") or "").strip()
        if not title:
            continue
        vid = "alert:" + hashlib.sha1(f"{title.lower()}|{company.lower()}".encode()).hexdigest()[:16]
        desc = "\n".join(x for x in (it.get("salary") and tr("Зарплата: {p0}", p0=it['salary']), it.get("snippet")) if x)
        v = Vacancy(id=vid, source="alert", url=href, title=title, company=company, location=it.get("location") or "",
                    description=desc, posted_at=now_iso(),
                    extra={"apply_url": href, "alert_from": domain, "needs_details": True})
        new += bool(upsert_vacancy(con, v))
    con.commit()
    stats["alert_new"] = stats.get("alert_new", 0) + new


def move_alerts(im, folder: str, uids: list[bytes], target: str) -> int:
    """Разобранные рассылки и письма-подтверждения подписок: в отдельную папку ящика, чтобы не засоряли входящие."""
    if not uids or not target:
        return 0
    q = f'"{target}"'
    im.create(q)                       # уже есть: сервер ответит NO, это нормально
    if im.select(folder)[0] != "OK":
        return 0
    seq = b",".join(uids).decode()
    caps = b" ".join(im.capabilities).upper() if getattr(im, "capabilities", None) else b""
    if b"MOVE" in caps:
        ok = im.uid("MOVE", seq, q)[0] == "OK"
    else:
        ok = im.uid("COPY", seq, q)[0] == "OK"
        if ok:
            im.uid("STORE", seq, "+FLAGS.SILENT", r"(\Deleted)")
            if b"UIDPLUS" in caps:
                im.uid("EXPUNGE", seq)
    return len(uids) if ok else 0


def _handle(con, im, folder: str, uid: bytes, rows, me: str, stats: dict, calls: list, alerts: bool = True,
            moves: list | None = None) -> None:
    _, data = im.uid("fetch", uid, "(BODY.PEEK[])")   # PEEK: письмо остаётся непрочитанным
    raw = next((d[1] for d in data if isinstance(d, tuple)), None)
    if not raw:
        return
    msg = email.message_from_bytes(raw)
    sender = parseaddr(mail.hdr(msg, "From"))[1].lower()
    if not sender or sender == me or SKIP_SENDERS.search(sender.rsplit("@", 1)[-1]):
        return
    key = f"{'in' if folder == 'INBOX' else 'sp'}{uid.decode()}"
    if con.execute("SELECT 1 FROM mail_replies WHERE key=?", (key,)).fetchone():
        return
    subject = mail.hdr(msg, "Subject")
    domain = sender.rsplit("@", 1)[-1]
    if subscribe.subs(con) and subscribe.confirm_from_mail(con, domain, subject, _links(msg)[0]):
        con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, msg.get("Message-ID", ""), sender, subject, "", "alert_confirm", "", "", "", "seen", now_iso(), ""))
        con.commit()
        if moves is not None:
            moves.append(uid)
        return
    if CODE_MAIL_RE.search(subject):   # код подтверждения для формы: его берёт сам сервер (browser/fetch_code.py)
        con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, msg.get("Message-ID", ""), sender, subject, "", "code", "", "", "", "seen", now_iso(), ""))
        con.commit()
        return
    src = _alert_domain(con, domain) if alerts else ""
    if src == "suggested" or (src == "known" and ALERT_RE.search(subject)):
        _alert(con, msg, domain, subject, stats, calls)
        con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, msg.get("Message-ID", ""), sender, subject, "", "alert", "", "", "", "seen", now_iso(), ""))
        con.commit()
        if moves is not None:
            moves.append(uid)
        return
    body = _clean(mail.msg_text(msg))
    vac = _match(rows, msg, sender, subject, body)
    if not vac and (msg.get("List-Unsubscribe") or not JOB_RE.search(f"{subject}\n{body[:2000]}")):
        return   # рассылки и письма не про работу: без Claude
    if CONFIRM_RE.search(subject) or CONFIRM_RE.search(body[:1500]):
        res = {"kind": "confirm", "vacancy": f"v{vac['rowid']}" if vac else None,
               "summary": tr("Сайт пишет, что отклик не завершён: его не отправят, пока не пройти по ссылке из письма.")}
    elif ACK_RE.search(subject) and not is_reply(msg, subject):   # «Re: We received…» пишет человек: разбирает модель
        res = {"kind": "ack", "vacancy": f"v{vac['rowid']}" if vac else None}
    else:
        calls[0] += 1
        res = _classify(rows, vac, sender, subject, body)
    kind = res.get("kind") or "other"
    if kind == "not_job" or (kind == "ack" and not vac):
        return
    vid = str(res.get("vacancy") or (f"v{vac['rowid']}" if vac else "") or "")
    vrow = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (vid[1:],)).fetchone() if vid.startswith("v") else None
    con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, msg.get("Message-ID", ""), sender, subject, vrow["id"] if vrow else "", kind,
                 res.get("summary") or "", body, (res.get("answer") or "").strip(), "pending", now_iso(),
                 f"{msg.get('References', '')}".strip()))
    if vrow:
        ex = json.loads(vrow["extra"] or "{}")
        ex["mail_reply"] = {"kind": kind, "at": now_iso()}
        con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(ex, ensure_ascii=False), vrow["id"]))
    con.commit()
    stats[f"mail_{kind}"] = stats.get(f"mail_{kind}", 0) + 1
    what = f"{vrow['company']}, {vrow['title']}" if vrow else sender
    if kind == "ack":
        return
    if kind == "confirm" and vrow:
        link = confirm_link(_links(msg)[0], domain)
        if link:
            from aa.apply import formqueue
            again = formqueue.reopen_confirm(con, vrow["id"], link)
            con.execute("UPDATE mail_replies SET status='seen' WHERE key=?", (key,))
            con.commit()
            if not again:   # ссылка живёт недолго (JOIN — час): форма сразу, не ждать часового сеанса
                from aa import jobs
                jobs.enqueue(con, "forms", {"only": f"v{vrow['rowid']}"})
                jobs.enqueue(con, "digest", {})
            telegram.send(tr("⏳ Отклик не завершён: {p0}. Сайт ждёт перехода по ссылке из письма. {p1}",
                             p0=telegram.esc(what[:120]),
                             p1=tr("Сервер уже пробовал, форма в очереди Chrome.") if again
                             else tr("Дописываю форму по ссылке сейчас.")))
            return
    if kind == "reject":
        con.execute("UPDATE mail_replies SET status='seen' WHERE key=?", (key,))
        con.commit()
        telegram.send(tr("📭 Отказ по почте: {p0}", p0=telegram.esc(what[:120])))
        return
    row = con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone()
    text, buttons = card(row)
    _supersede(con, key, row["vacancy_id"], sender)
    mid = telegram.send(f"<b>{telegram.esc(what[:120])}</b>\n" + text, buttons)
    if mid:
        kv_set(con, f"mail_card:{key}", str(mid))
    if kind == "invite" and vrow:   # приглашение письмом: справка к собеседованию (aa/replies/interview.py)
        try:
            from aa.replies import interview
            interview.prepare(vrow["id"])
        except Exception as e:  # noqa: BLE001
            log.warning("подготовка к собеседованию: %s", e)
    time.sleep(1)


# ---------------------------------------------------------------- письма для бота

def mail_get(con, key: str):
    return con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone()


def mail_update(con, key: str, status: str | None = None, answer: str | None = None) -> None:
    """Статус письма (pending, sent, skipped, seen) и/или черновик ответа."""
    sets, args = [], []
    if status is not None:
        sets.append("status=?")
        args.append(status)
    if answer is not None:
        sets.append("answer=?")
        args.append(answer)
    con.execute(f"UPDATE mail_replies SET {', '.join(sets)} WHERE key=?", (*args, key))
    con.commit()


def alert_mail_by_sender(con, since: str) -> dict[str, int]:
    """Письма-рассылки с даты since: домен отправителя → сколько писем. {} — почта не подключена."""
    try:
        rows = con.execute("SELECT from_addr, count(*) n FROM mail_replies WHERE kind='alert' AND created_at>? "
                           "GROUP BY from_addr", (since,)).fetchall()
    except Exception:  # noqa: BLE001 — таблицы ещё нет
        return {}
    out: dict[str, int] = {}
    for r in rows:
        dom = (r["from_addr"] or "").rsplit("@", 1)[-1]
        out[dom] = out.get(dom, 0) + r["n"]
    return out
