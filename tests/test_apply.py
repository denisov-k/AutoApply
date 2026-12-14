"""Отклики: маршрут, почта и рассылки, ссылки владельца, формы, оригинал вакансии, очередь, answers.md."""
import json
import unittest
import os
from unittest import mock

from base import TempEnv, example_config

from aa import core
from aa import vacancies
from aa.apply import route
from aa.replies import inbox
from aa.core import Vacancy
def vac(title, **kw):
    return Vacancy(id="t:1", source=kw.pop("source", "ats"), url="", title=title, **kw)


class ApplyRoute(TempEnv):
    def row(self, **kw):
        base = {"source": "ats", "extra": "{}", "contact": "", "brain": "{}"}
        base.update(kw)
        return base

    def test_routes(self):
        self.assertEqual(route.apply_route(self.row(source="hh")), "hh")
        self.assertEqual(route.apply_route(self.row()), "form")
        self.assertEqual(route.apply_route(self.row(source="trudvsem", extra=json.dumps({"apply_email": "a@b.ru"}))), "email")


class Alerts(TempEnv):
    def test_subjects_multilingual(self):
        yes = ["New jobs for greenhouse worker", "Nieuwe vacatures voor jou", "Nowe oferty pracy", "Neue Stellenangebote",
               "Ofertas de empleo", "Ваши новые вакансии"]
        no = ["Your profile was viewed", "Someone liked your post"]
        for s in yes:
            self.assertTrue(inbox.ALERT_RE.search(s), s)
        for s in no:
            self.assertFalse(inbox.ALERT_RE.search(s), s)

    def test_suggested_domain(self):
        con = core.db()
        self.assertEqual(inbox._alert_domain(con, "mail.indeed.com"), "known")   # indeed.com в списке известных
        core.kv_set(con, "alert_suggestions", json.dumps([{"url": "https://www.pracuj.pl/x"}]))
        self.assertEqual(inbox._alert_domain(con, "mail.pracuj.pl"), "suggested")
        self.assertEqual(inbox._alert_domain(con, "example.org"), "")


class AlertsFolder(TempEnv):
    def test_move_uses_move_or_copy(self):
        from unittest import mock
        from aa.replies import inbox
        im = mock.MagicMock()
        im.select.return_value = ("OK", [b"1"])
        im.uid.return_value = ("OK", [b""])
        im.capabilities = (b"IMAP4REV1", b"MOVE")
        self.assertEqual(inbox.move_alerts(im, "INBOX", [b"5", b"7"], "Job alerts"), 2)
        im.create.assert_called_once_with('"Job alerts"')
        im.uid.assert_called_once_with("MOVE", "5,7", '"Job alerts"')
        im2 = mock.MagicMock()
        im2.select.return_value = ("OK", [b"1"])
        im2.uid.return_value = ("OK", [b""])
        im2.capabilities = (b"IMAP4REV1", b"UIDPLUS")
        self.assertEqual(inbox.move_alerts(im2, "INBOX", [b"5"], "Job alerts"), 1)
        self.assertEqual([c.args[0] for c in im2.uid.call_args_list], ["COPY", "STORE", "EXPUNGE"])
        self.assertEqual(inbox.move_alerts(im2, "INBOX", [], "Job alerts"), 0)
        self.assertEqual(inbox.move_alerts(im2, "INBOX", [b"5"], ""), 0)   # перенос выключен


class ResumeByLanguage(TempEnv):
    def test_resume_for(self):
        from aa.apply import tg_dm
        prof = self.tmp / "profile"
        for n in ("resume.pdf", "resume_en.pdf", "resume_nl.pdf"):
            (prof / n).write_bytes(b"x")
        env = {"SMTP_NAME_EN": "Ivan Petrov", "SMTP_NAME_RU": "Иван Петров"}
        with mock.patch.object(tg_dm, "ROOT", self.tmp), mock.patch.object(tg_dm, "RESUME_PDF", prof / "resume.pdf"), \
                mock.patch.dict(os.environ, env):
            self.assertEqual(tg_dm.resume_for("ru")[1], "Иван Петров.pdf")
            self.assertEqual(tg_dm.resume_for("nl")[0].name, "resume_nl.pdf")
            self.assertEqual(tg_dm.resume_for("de")[0].name, "resume_en.pdf")


class LinkAdd(TempEnv):
    def test_is_link(self):
        from aa.apply.linkadd import is_link, HH_RE
        self.assertEqual(is_link(" https://example.com/jobs/1 "), "https://example.com/jobs/1")
        self.assertEqual(is_link("посмотри https://example.com"), "")
        self.assertEqual(HH_RE.search("https://hh.ru/vacancy/140402477?from=x").group(1), "140402477")

    def test_add_scores_and_queues(self):
        from aa.scoring import brain
        from aa.apply import linkadd
        v = Vacancy(id="link:abc", source="link", url="https://ex.com/j", title="Greenhouse worker", company="Agro",
                    description="текст", extra={"apply_url": "https://ex.com/j", "owner_request": True})
        sent = []
        with mock.patch.object(linkadd, "_page", return_value=v), \
                mock.patch.object(brain, "score_batch", return_value=[{"score": 75, "letter": "Здравствуйте", "reason": "ок"}]), \
                mock.patch("aa.telegram.send", lambda t, b=None: sent.append((t, b)) or 42), \
                mock.patch("aa.core.load_config", return_value=example_config()), \
                mock.patch("aa.apply.linkadd.load_config", return_value=example_config()):
            linkadd.add("https://ex.com/j")
        row = core.db().execute("SELECT status, tg_message_id FROM vacancies WHERE id='link:abc'").fetchone()
        self.assertEqual((row["status"], row["tg_message_id"]), ("queued", 42))
        self.assertIn("в очереди", sent[-1][0])


class BlockedSites(TempEnv):
    def test_skip_after_two_blocks(self):
        from aa.apply import webforms
        con = core.db()
        url = "https://wantapply.com/job-1"
        self.assertFalse(webforms.site_blocked(con, url))
        webforms._note_block(con, "wantapply.com")
        self.assertFalse(webforms.site_blocked(con, url))      # одна блокировка: ещё пробуем
        webforms._note_block(con, "wantapply.com")
        self.assertTrue(webforms.site_blocked(con, url))
        self.assertFalse(webforms.site_blocked(con, "https://other.com/x"))
        old = json.loads(core.kv_get(con, "blocked_hosts"))
        old["wantapply.com"] = [1.0, 2.0]                      # блокировки давнее недели забываются
        core.kv_set(con, "blocked_hosts", json.dumps(old))
        self.assertFalse(webforms.site_blocked(con, url))


class Original(TempEnv):
    def test_helpers(self):
        from aa.apply import original
        self.assertEqual(original._slugs("Scout24 GmbH"), ["scout24"])
        self.assertIn("onlinedoctor", original._slugs("OnlineDoctor AG"))
        self.assertIn("rijk-zwaan", original._slugs("Rijk Zwaan Production B.V."))
        self.assertTrue(original._same("Team Lead Engineering", "Team Lead Engineering (d/f/m)"))
        self.assertFalse(original._same("Team Lead Engineering", "Software Architect (d/f/m)"))

    def test_needed_for_aggregators(self):
        from aa.apply import original
        v = core.Vacancy(id="adzuna:NL:1", source="adzuna", url="https://www.adzuna.nl/details/1", title="X", company="Y",
                         extra={"apply_url": "https://www.adzuna.nl/land/ad/1"})
        self.assertTrue(original.needed(v))
        v2 = core.Vacancy(id="ats:1", source="ats", url="https://job-boards.greenhouse.io/x/jobs/1", title="X", company="Y")
        self.assertFalse(original.needed(v2))

    def test_not_found_skips(self):
        from aa.apply import original
        con = core.db()
        v = core.Vacancy(id="adzuna:NL:2", source="adzuna", url="https://www.adzuna.nl/details/2", title="Lead", company="Gone")
        vacancies.upsert_vacancy(con, v)
        with mock.patch.object(original, "resolve", return_value=""):
            self.assertFalse(original.ensure_original(con, v))
        self.assertEqual(con.execute("SELECT status FROM vacancies WHERE id=?", (v.id,)).fetchone()[0], "skipped")
        with mock.patch.object(original, "resolve", return_value="https://x.jobs.personio.de/job/1"):
            self.assertTrue(original.ensure_original(con, v))
        self.assertIn("personio", con.execute("SELECT extra FROM vacancies WHERE id=?", (v.id,)).fetchone()[0])


class OriginalUnsure(unittest.TestCase):
    def test_blocked_site_not_found_goes_to_chrome_aggregator_is_closed(self):
        from unittest import mock
        from aa.apply import original
        from aa.core import Vacancy
        blocked = Vacancy(id="x", source="tg", url="u", title="Dev", company="Acme", extra={"apply_url": "https://wantapply.com/dev"})
        agg = Vacancy(id="y", source="adzuna", url="https://www.adzuna.de/details/1", title="Dev", company="Acme")
        with mock.patch.object(original, "from_ats", return_value=""), mock.patch.object(original, "from_search", return_value=""):
            self.assertIsNone(original.resolve(blocked))   # не открылось у сервера: проверит браузер
            self.assertEqual(original.resolve(agg), "")     # агрегатор, у работодателя не нашлась: снята
        with mock.patch.object(original, "from_ats", return_value=""), mock.patch.object(original, "from_search", return_value=None):
            self.assertIsNone(original.resolve(agg))       # поиск не сработал: не снимать

    def test_bamboohr_jobs(self):
        from unittest import mock
        from aa.apply import original
        c = mock.Mock()
        c.get.return_value = mock.Mock(status_code=200, json=lambda: {"result": [{"id": "178", "jobOpeningName": "Node.js Developer"}]})
        self.assertEqual(original._jobs(c, "bamboohr", "robo"), [("Node.js Developer", "https://robo.bamboohr.com/careers/178")])


class RepostPages(unittest.TestCase):
    def test_teletype_link_needs_original(self):
        from unittest import mock
        from aa.apply import original
        from aa.core import Vacancy
        v = Vacancy(id="tg:x/1", source="tg", url="https://t.me/x/1", title="Dev", extra={"apply_url": "https://teletype.in/@a/b"})
        self.assertTrue(original.needed(v))
        page = '<a href="https://x.com">x</a><a href="https://jobs.ashbyhq.com/Acme/123">APPLY</a>'
        resp = mock.Mock(text=page, status_code=200)
        with mock.patch("httpx.Client") as cl, mock.patch.object(original, "alive", return_value=False):
            cl.return_value.__enter__.return_value.get.return_value = resp
            self.assertEqual(original.resolve(v), "")          # ссылка есть, вакансия снята: оригинала нет
        with mock.patch("httpx.Client") as cl, mock.patch.object(original, "alive", return_value=True):
            cl.return_value.__enter__.return_value.get.return_value = resp
            self.assertEqual(original.resolve(v), "https://jobs.ashbyhq.com/Acme/123")


class CheckQueue(TempEnv):
    def test_closed_ats_vacancy_removed_aggregator_kept(self):
        from unittest import mock
        from aa.apply import original
        con = core.db()
        for vid, url in (("a:1", "https://jobs.ashbyhq.com/Acme/1"), ("a:2", "https://www.adzuna.de/details/2"),
                         ("a:3", "https://boards.greenhouse.io/acme/jobs/3")):
            vacancies.upsert_vacancy(con, Vacancy(id=vid, source="ats", url=url, title=vid))
            con.execute("UPDATE vacancies SET status='queued' WHERE id=?", (vid,))
        con.commit()
        with mock.patch.object(original, "alive", side_effect=lambda u: "greenhouse" in u):
            gone = original.check_queue(con)
        st = dict(con.execute("SELECT id, status FROM vacancies"))
        self.assertEqual(len(gone), 1)
        self.assertEqual((st["a:1"], st["a:2"], st["a:3"]), ("skipped", "queued", "queued"))


class OwnerReply(TempEnv):
    def test_reply_to_other_message_not_bound_to_question(self):
        from aa.apply import owner
        con = core.db()
        core.kv_set(con, "owner_q:50", json.dumps({"q": "Work authorisation?", "scope": "DE", "save": True}))
        core.kv_set(con, "owner_wait", "50")
        msg = owner.take_reply(con, 77, "75 000 EUR")            # реплай на отчёт, а не на вопрос
        self.assertIn("реплаем", msg)
        self.assertEqual(core.kv_get(con, "owner_a:50", ""), "")
        self.assertIn("✅", owner.take_reply(con, 50, "No"))       # реплай на сам вопрос
        self.assertEqual(core.kv_get(con, "owner_a:50", ""), "No")


class OwnerReplyDone(TempEnv):
    def test_reply_to_answered_question(self):
        from aa.apply import owner
        con = core.db()
        core.kv_set(con, "owner_q:60", json.dumps({"q": "Consent?", "scope": "везде", "save": False}))
        owner.take_reply(con, 60, "Yes")
        self.assertIn("уже принят", owner.take_reply(con, 60, "Yes"))


class AnswersNoDuplicates(unittest.TestCase):
    def test_same_answer_once_new_answer_replaces(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from aa.apply import owner
        p = Path(tempfile.mkdtemp()) / "answers.md"
        with mock.patch.object(owner, "ANSWERS", p):
            for _ in range(3):
                owner.remember("Work authorisation?", "No", "DE")
            owner.remember("Phone?", "+7 1", "везде")
            owner.remember("Work authorisation?", "Yes, Blue Card", "DE")
        lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.startswith("- [")]
        self.assertEqual(len(lines), 2)
        self.assertIn("Yes, Blue Card", lines[0])


class TgContacts(unittest.TestCase):
    def test_author_in_url_and_mini_app_are_not_recruiters(self):
        from aa.apply.tg_dm import USER_RE
        from aa.collectors.telegram import CONTACT_RE
        text = "https://teletype.in/@remoteit/FZu, https://t.me/tribute/app, пишите @jane_hr или t.me/bob_smith"
        self.assertEqual([m.group(1) for m in USER_RE.finditer(text)], ["jane_hr", "bob_smith"])
        self.assertEqual([m.group(0) for m in CONTACT_RE.finditer(text)], ["@jane_hr"])


class InsightsAndInterview(TempEnv):
    def _vac(self, n, source, score, hh_state=None, status="applied"):
        con = core.db()
        vacancies.upsert_vacancy(con, Vacancy(id=f"{source}:{n}", source=source, url="u", title=f"Роль {n}", company="К"))
        con.execute("UPDATE vacancies SET status=?, score=?, hh_state=?, applied_at=datetime('now') WHERE id=?",
                    (status, score, hh_state, f"{source}:{n}"))
        con.commit()

    def test_outcomes(self):
        from aa import insights
        self._vac(1, "hh", 78, "interview")
        self._vac(2, "hh", 72, "discard")
        self._vac(3, "tg", 65)
        res = {x["title"]: x["result"] for x in insights.outcomes(core.db())}
        self.assertEqual(res, {"Роль 1": "invite", "Роль 2": "reject", "Роль 3": "unknown"})
        from aa.report import stats_text
        with mock.patch("aa.llm.run") as run:
            self.assertEqual(insights.advice(core.db()), "")    # одно приглашение: без советов и без вызова ИИ
            run.assert_not_called()
        text = stats_text(core.db(), 7)
        self.assertIn("Пригл", text)
        self.assertIn("появятся с 3", text)
        self.assertNotIn("Ответы на hh", text)      # прежний дубль исходов убран

    def test_reminders(self):
        from datetime import datetime, timedelta
        from aa.replies import interview
        con = core.db()
        at = (datetime.now(interview.MSK) + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M")
        interview._schedule(con, "hh:1", at, {"title": "Тимлид", "company": "К"})
        sent = []
        with mock.patch("aa.telegram.send", lambda t, b=None: sent.append(t)):
            interview.remind()
            interview.remind()                       # повторно не напоминает
        self.assertEqual(len(sent), 1)
        self.assertIn("через час", sent[0])
        interview._schedule(con, "hh:2", "не дата", {"title": "x", "company": ""})
        self.assertEqual(len(json.loads(core.kv_get(con, "interview_reminders"))), 1)


class LateSkip(TempEnv):
    """«пропусти» на вопрос формы снимает вакансию из очереди, даже если форма уже закрылась без ответа."""

    def ask_question(self, rowid, form_id=True):
        import json
        con = core.db()
        core.kv_set(con, "owner_q:500", json.dumps({"q": "Рекомендатель?", "save": True, "form": "X",
                                                    "form_id": f"v{rowid}" if form_id else ""}))
        return con

    def add_queued(self):
        con = core.db()
        vacancies.upsert_vacancy(con, core.Vacancy(id="g:1", source="tg", url="u", title="Frontend"))
        con.execute("UPDATE vacancies SET status='queued' WHERE id='g:1'")
        con.commit()
        return con.execute("SELECT rowid FROM vacancies WHERE id='g:1'").fetchone()[0]

    def test_late_skip_removes_from_queue(self):
        from aa.apply import owner
        rowid = self.add_queued()
        con = self.ask_question(rowid)          # форма уже не ждёт: owner_wait пуст
        msg = owner.take_reply(con, 500, "Пропусти")
        self.assertIn("уже закрылась", msg)
        self.assertEqual(con.execute("SELECT status FROM vacancies WHERE id='g:1'").fetchone()[0], "skipped")

    def test_skip_while_waiting(self):
        from aa.apply import owner
        rowid = self.add_queued()
        con = self.ask_question(rowid)
        core.kv_set(con, "owner_wait", "500")
        self.assertEqual(owner.take_reply(con, 500, "пропусти"), "Ок, эту форму пропускаю.")
        self.assertEqual(core.kv_get(con, "owner_a:500"), "SKIP")        # ждущая форма узнаёт сразу

    def test_other_profile_skipped_later(self):
        from aa.apply import owner
        rowid = self.add_queued()
        con = self.ask_question(rowid)
        con.execute("UPDATE vacancies SET status='filtered' WHERE id='g:1'")   # сейчас активен другой профиль
        con.commit()
        owner.take_reply(con, 500, "skip")
        self.assertEqual(core.kv_get(con, f"form_skip:v{rowid}"), "1")     # пометка ждёт своего профиля
        con.execute("UPDATE vacancies SET status='queued' WHERE id='g:1'")    # вернулся профиль вакансии
        con.commit()
        self.assertEqual(owner.apply_form_skips(con), 1)
        self.assertEqual(con.execute("SELECT status FROM vacancies WHERE id='g:1'").fetchone()[0], "skipped")
