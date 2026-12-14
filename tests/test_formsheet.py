"""Лист ответов на поля формы до браузера (aa/apply/formsheet, webforms._sheet): поля из API Greenhouse, ответы
без модели и от модели со сверкой вариантов, вопросы владельцу заранее, повторное использование листа."""
import json
import os
from unittest import mock

from base import FakeHTTP, TempEnv, example_config, fixture

from aa import answers, core, llm, vacancies
from aa.apply import formsheet, owner, webforms
from aa.core import Vacancy
from aa.platforms import greenhouse

URL = "https://job-boards.greenhouse.io/acme/jobs/123"
FIELDS = [
    {"id": "first_name", "label": "First Name", "type": "text", "required": True, "options": []},
    {"id": "email", "label": "Email", "type": "text", "required": True, "options": []},
    {"id": "resume", "label": "Resume/CV", "type": "file", "required": True, "options": []},
    {"id": "q_office", "label": "Open to in-person work?", "type": "select", "required": True, "options": ["Yes", "No"]},
    {"id": "q_visa", "label": "Do you require visa sponsorship?", "type": "select", "required": True, "options": ["Yes", "No"]},
    {"id": "q_extra", "label": "Anything else?", "type": "textarea", "required": False, "options": []},
    {"id": "q_salary", "label": "Expected salary", "type": "text", "required": True, "options": []},
]
MODEL = {"answers": [
    {"id": "first_name", "value": "Ivan", "source": "contacts"},
    {"id": "q_office", "value": "yes", "source": "criteria"},                       # регистр не тот: сверится с формой
    {"id": "q_visa", "value": None, "source": "unknown", "ask": "Нужна ли виза в США?", "scope": "США"},
    {"id": "q_extra", "value": "Maybe", "source": "unknown"},                       # необязательное: не спрашивать
    {"id": "q_salary", "value": "150000", "source": "salary"},
]}


class GreenhouseSchema(TempEnv):
    def test_fields_from_api(self):
        fake = FakeHTTP({"boards-api.greenhouse.io/v1/boards/acme/jobs/123": (200, fixture("greenhouse_questions.json"))})
        with fake.patch():
            f = greenhouse.form_schema(URL)
        self.assertIn("questions=true", fake.seen[0])
        by = {x["id"]: x for x in f}
        self.assertEqual(by["first_name"]["type"], "text")
        self.assertEqual(by["resume"]["type"], "file")
        self.assertNotIn("resume_text", by)                                          # «вставить текстом» не поле листа
        visa = next(x for x in f if "sponsorship" in x["label"])
        self.assertEqual((visa["type"], visa["required"], visa["options"]), ("select", True, ["Yes", "No"]))
        self.assertEqual(by["gender"]["section"], "eeo")

    def test_job_ref(self):
        self.assertEqual(greenhouse._job_ref("https://boards.greenhouse.io/acme/jobs/55?t=1"), ("acme", "55"))
        self.assertEqual(greenhouse._job_ref("https://acme.com/careers?gh_jid=77&for=acme"), ("acme", "77"))
        self.assertIsNone(greenhouse._job_ref("https://acme.com/careers"))


class Sheet(TempEnv):
    def setUp(self):
        super().setUp()
        self.con = core.db()
        vacancies.upsert_vacancy(self.con, Vacancy(id="ats:gh:acme:123", source="ats", url=URL, title="Backend Lead",
                                                   company="Acme", location="New York, USA", extra={"apply_url": URL}))
        self.con.execute("UPDATE vacancies SET status='queued', lang='en' WHERE id='ats:gh:acme:123'")
        self.con.commit()
        self.patches = [mock.patch.object(formsheet.brain, "profile_text", return_value="facts"),
                        mock.patch.object(answers, "ANSWERS", self.tmp / "profile" / "answers.md"),
                        mock.patch.dict(os.environ, {"SMTP_FROM": "me@example.com"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def row(self):
        return self.con.execute("SELECT rowid,* FROM vacancies WHERE id='ats:gh:acme:123'").fetchone()

    def build(self, model=MODEL):
        with mock.patch.object(formsheet, "read_fields", return_value=(URL, json.loads(json.dumps(FIELDS)))), \
                mock.patch.object(formsheet.salary, "hint_or_estimate",
                                  return_value={"median": 150000, "currency": "USD", "region": "US"}) as hint, \
                mock.patch.object(llm, "run", return_value=llm.Result(True, text=json.dumps(model))) as run:
            sheet = formsheet.build(self.row(), {"en": "/up/cv_en.pdf", "ru": "/up/cv.pdf"})
        return sheet, run, hint

    def test_build(self):
        sheet, run, hint = self.build()
        by = {f["id"]: f for f in sheet["fields"]}
        self.assertEqual((by["email"]["value"], by["email"]["source"]), ("me@example.com", "contacts"))   # без модели
        self.assertEqual(by["resume"]["value"], "/up/cv_en.pdf")                     # резюме на языке формы
        self.assertEqual(by["q_office"]["value"], "Yes")                             # точный текст варианта
        self.assertEqual((by["q_visa"]["source"], by["q_visa"]["scope"]), ("unknown", "США"))
        self.assertEqual((by["q_extra"]["value"], by["q_extra"]["source"]), ("", "skip"))
        self.assertEqual(by["q_salary"]["value"], "150000")
        prompt = run.call_args[0][0]
        self.assertIn("150000 USD", prompt)                                          # середина рынка в задаче
        self.assertNotIn('"id": "email"', prompt)                                    # почту модель не решает
        hint.assert_called_once_with("US", "Backend Lead")
        self.assertEqual([f["id"] for f in formsheet.unknown(sheet)], ["q_visa"])
        text = formsheet.as_text(sheet)
        self.assertIn("Open to in-person work? → Yes", text)
        self.assertIn("Anything else? → (оставить пустым)", text)

    def test_bad_option_on_required_becomes_question(self):
        model = {"answers": [dict(a, value="Maybe", source="criteria") if a["id"] == "q_office" else a for a in MODEL["answers"]]}
        sheet, _, _ = self.build(model)
        self.assertIn("q_office", [f["id"] for f in formsheet.unknown(sheet)])

    def test_no_fields_no_sheet(self):
        with mock.patch.object(formsheet, "read_fields", return_value=None), mock.patch.object(llm, "run") as run:
            self.assertIsNone(formsheet.build(self.row(), {}))
        run.assert_not_called()

    def test_owner_asked_before_browser(self):
        sheet, _, _ = self.build()
        with mock.patch.object(formsheet, "build", return_value=sheet), \
                mock.patch.object(webforms.owner, "ask", return_value="No") as ask:
            got, stop = webforms._sheet(self.con, self.row(), {}, dry=False)
        self.assertIsNone(stop)
        self.assertIn("(Yes / No)", ask.call_args[0][0])                            # варианты формы в вопросе
        self.assertEqual(ask.call_args.kwargs["scope"], "США")
        visa = next(f for f in got["fields"] if f["id"] == "q_visa")
        self.assertEqual((visa["value"], visa["source"]), ("No", "owner"))
        saved = json.loads(self.row()["extra"])["form_sheet"]
        self.assertTrue(formsheet.fresh(saved, URL))                                 # без открытых вопросов
        with mock.patch.object(formsheet, "build") as build:                         # следующая попытка: тот же лист
            webforms._sheet(self.con, self.row(), {}, dry=False)
        build.assert_not_called()

    def test_no_answer_waits_without_browser(self):
        sheet, _, _ = self.build()
        with mock.patch.object(formsheet, "build", return_value=sheet), \
                mock.patch.object(webforms.owner, "ask", return_value=None):
            _, stop = webforms._sheet(self.con, self.row(), {}, dry=False)
        self.assertEqual(stop["status"], "need_owner")
        self.assertFalse(formsheet.fresh(json.loads(self.row()["extra"])["form_sheet"], URL))   # спросит снова
        with mock.patch.object(formsheet, "build", return_value=sheet), \
                mock.patch.object(webforms.owner, "ask", return_value="SKIP"):
            _, stop = webforms._sheet(self.con, self.row(), {}, dry=False)
        self.assertEqual(stop["status"], "unsuitable")

    def test_dry_run_does_not_ask(self):
        sheet, _, _ = self.build()
        with mock.patch.object(formsheet, "build", return_value=sheet), mock.patch.object(webforms.owner, "ask") as ask:
            got, stop = webforms._sheet(self.con, self.row(), {}, dry=True)
        ask.assert_not_called()
        self.assertIsNone(stop)
        with mock.patch.object(webforms.brain, "profile_text", return_value="facts"):
            self.assertIn("Лист ответов", webforms._prompt(self.row(), True, {}, got))

    def test_owner_answer_in_words_matches_option(self):
        f = {"id": "x", "type": "select", "options": ["Yes, I consent", "No, I do not consent"]}
        formsheet.set_answer(f, "yes, i consent")
        self.assertEqual(f["value"], "Yes, I consent")
        f = {"id": "x", "type": "select", "options": ["Germany", "France"]}
        formsheet.set_answer(f, "germany please")
        self.assertEqual(f["value"], "Germany")


class DirectFill(TempEnv):
    """Скрипт по листу (browser/form_fill.mjs): окончательный итог без модели, иначе браузерная сессия с подсказкой."""

    def setUp(self):
        super().setUp()
        self.con = core.db()
        vacancies.upsert_vacancy(self.con, Vacancy(id="ats:gh:acme:123", source="ats", url=URL, title="Backend Lead",
                                                   company="Acme", extra={"apply_url": URL}))
        self.con.execute("UPDATE vacancies SET status='queued' WHERE id='ats:gh:acme:123'")
        self.con.commit()
        self.sheet = {"url": URL, "src": URL, "fields": json.loads(json.dumps(FIELDS)), "at": core.now_iso()}
        self.cfg = mock.patch.object(webforms, "load_config", return_value=example_config())
        self.cfg.start()

    def tearDown(self):
        self.cfg.stop()
        super().tearDown()

    def row(self):
        return self.con.execute("SELECT rowid,* FROM vacancies WHERE id='ats:gh:acme:123'").fetchone()

    def proc(self, out: dict):
        return mock.patch.object(webforms.subprocess, "run",
                                 return_value=mock.Mock(stdout="log line\n" + json.dumps(out), stderr=""))

    def test_only_for_checked_systems(self):
        with self.proc({"status": "submitted"}) as run:
            self.assertEqual(webforms.fill_direct(self.row(), self.sheet, dry=False)["status"], "submitted")
        job = json.loads(run.call_args.kwargs["input"])
        self.assertEqual((job["url"], job["dry"], len(job["fields"])), (URL, False, len(FIELDS)))
        other = dict(self.sheet, url="https://jobs.smartrecruiters.com/acme/1")
        with self.proc({"status": "submitted"}) as run:
            self.assertIsNone(webforms.fill_direct(self.row(), other, dry=False))
        run.assert_not_called()
        with mock.patch.object(webforms.subprocess, "run", return_value=mock.Mock(stdout="crash", stderr="x")):
            self.assertIsNone(webforms.fill_direct(self.row(), self.sheet, dry=False))

    def run_one(self, direct: dict | None):
        with mock.patch.object(webforms, "LOCK", self.tmp / "forms.lock"), \
                mock.patch.object(webforms, "busy", return_value=False), \
                mock.patch.object(webforms, "_items", return_value=[self.row()]), \
                mock.patch.object(webforms, "_uploads", return_value={}), \
                mock.patch.object(webforms, "_cleanup"), mock.patch.object(webforms, "_report"), \
                mock.patch.object(webforms, "SHOTS", self.tmp), \
                mock.patch.object(webforms, "site_blocked", return_value=False), \
                mock.patch.object(webforms.web, "platform_of", return_value=None), \
                mock.patch.object(webforms, "_sheet", return_value=(self.sheet, None)), \
                mock.patch.object(webforms, "fill_direct", return_value=direct), \
                mock.patch.object(webforms.brain, "profile_text", return_value="facts"), \
                mock.patch.object(webforms, "run_form", return_value={"status": "submitted"}) as rf:
            res = webforms.run()
        return res[0], rf

    def test_script_submitted_skips_model(self):
        res, rf = self.run_one({"status": "submitted", "screenshot": "v1_done.png", "failed": []})
        rf.assert_not_called()
        self.assertEqual((res["status"], res["filled"]), ("submitted", "скрипт по листу"))
        self.assertEqual(self.row()["status"], "done")

    def test_script_failed_hands_over_to_model(self):
        res, rf = self.run_one({"status": "unfilled", "reason": "не заполнены: University",
                                "failed": [{"id": "", "label": "University", "why": "обязательное поле не из листа"}]})
        rf.assert_called_once()
        prompt = rf.call_args[0][0]
        self.assertIn("Скрипт по листу не справился", prompt)
        self.assertIn("University", prompt)

    def test_unclear_never_resubmitted(self):
        res, rf = self.run_one({"status": "unclear", "reason": "подтверждения не видно", "failed": []})
        rf.assert_not_called()
        r = self.row()
        ex = json.loads(r["extra"])
        self.assertEqual((r["status"], ex["form_route"], ex["form_last"]["status"]), ("queued", "chrome", "unclear"))
