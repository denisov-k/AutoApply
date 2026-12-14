"""Результат формы с сервера (aa/apply/webforms._apply): что считается отправленным, что уходит в Chrome, что
пробуется ещё раз, когда сайт помечается закрытым для сервера."""
import json
from unittest import mock

from base import TempEnv, example_config

from aa import core, vacancies
from aa.apply import webforms
from aa.core import Vacancy


class FormResult(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()

    def apply(self, res: dict, vid="a:1", url="https://jobs.example.com/1"):
        if not self.con.execute("SELECT 1 FROM vacancies WHERE id=?", (vid,)).fetchone():
            vacancies.upsert_vacancy(self.con, Vacancy(id=vid, source="ats", url=url, title="Lead", extra={"apply_url": url}))
            self.con.execute("UPDATE vacancies SET status='queued' WHERE id=?", (vid,))
            self.con.commit()
        r = self.con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (vid,)).fetchone()
        webforms._apply(self.con, r, res, example_config())
        r = self.con.execute("SELECT status, status_reason, applied_at, extra FROM vacancies WHERE id=?", (vid,)).fetchone()
        return r["status"], r["status_reason"], r["applied_at"], json.loads(r["extra"])

    def test_submitted_and_already(self):
        st, why, at, ex = self.apply({"status": "submitted", "form_url": "https://jobs.example.com/1/apply"})
        self.assertEqual(st, "done")
        self.assertTrue(at)                                                   # время отклика для статистики
        self.assertEqual(ex["form_url"], "https://jobs.example.com/1/apply")
        self.assertEqual(ex["form_last"]["status"], "submitted")
        self.assertEqual(self.apply({"status": "already"}, vid="a:2")[0], "done")

    def test_closed_and_unsuitable_leave_queue(self):
        self.assertEqual(self.apply({"status": "closed", "reason": "вакансия закрыта"})[:2], ("skipped", "форма: вакансия закрыта"))
        self.assertEqual(self.apply({"status": "unsuitable"}, vid="a:2")[0], "skipped")

    def test_owner_cases_go_to_chrome_and_stay_queued(self):
        for i, st in enumerate(("captcha", "login", "no_form")):
            status, _, _, ex = self.apply({"status": st}, vid=f"a:{i}")
            self.assertEqual((status, ex["form_route"]), ("queued", "chrome"))

    def test_blocked_site_marked_after_two(self):
        url = "https://careers.blocked.io/x"
        self.apply({"status": "blocked"}, vid="b:1", url=url)
        self.assertFalse(webforms.site_blocked(self.con, url))               # одна блокировка ещё не приговор
        self.apply({"status": "blocked"}, vid="b:2", url=url)
        self.assertTrue(webforms.site_blocked(self.con, url))                # дальше сразу в Chrome, без попытки

    def test_retry_then_chrome(self):
        for n in range(1, webforms.MAX_TRIES + 1):
            st, _, _, ex = self.apply({"status": "error", "reason": "таймаут"})
            self.assertEqual((st, ex["form_tries"]), ("queued", n))
        self.assertEqual(ex["form_route"], "chrome")                         # после MAX_TRIES — владельцу

    def test_email_route(self):
        with mock.patch.object(webforms.mail, "auto_send", return_value=True), \
                mock.patch.object(webforms.mail, "queue", return_value="в очереди") as q:
            res = {"status": "email", "email": "jobs@example.com"}
            self.apply(res)
        q.assert_called_once()
        self.assertEqual(q.call_args.kwargs["to"], "jobs@example.com")
        self.assertEqual(res["reason"], "в очереди")
        with mock.patch.object(webforms.mail, "auto_send", return_value=False):   # почта не настроена: владельцу
            st, _, _, ex = self.apply({"status": "email", "email": "jobs@example.com"}, vid="a:2")
        self.assertEqual((st, ex["form_route"]), ("queued", "chrome"))
        with mock.patch.object(webforms.mail, "auto_send", return_value=True), \
                mock.patch.object(webforms.mail, "queue") as q2:
            self.apply({"status": "email", "email": "not an email"}, vid="a:3")
        q2.assert_not_called()                                               # кривой адрес не отправляем
