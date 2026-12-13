"""Фильтры, зарплаты, маршрут отклика, разбор рассылок, профили, разбор ответов Claude, резюме по языку."""
import json
import unittest
import os
import re
import tomllib
from unittest import mock

from base import TempEnv, example_config

from aa import core, llm, profiles
from aa.scoring import filters, salary
from aa.apply import inbox
from aa.core import Vacancy


def vac(title, **kw):
    return Vacancy(id="t:1", source=kw.pop("source", "ats"), url="", title=title, **kw)


class Filters(TempEnv):
    def test_title_and_salary(self):
        cfg = example_config()
        self.assertTrue(filters.prefilter(vac("Senior Frontend Developer"), cfg)[0])
        self.assertFalse(filters.prefilter(vac("Junior QA Engineer"), cfg)[0])
        low = vac("Team Lead", salary_from=50000, salary_to=80000, currency="RUR")
        ok, reason = filters.prefilter(low, cfg)
        self.assertFalse(ok)
        self.assertIn("вилка ниже порога", reason)
        self.assertTrue(filters.prefilter(vac("Team Lead", salary_to=500000, currency="RUR"), cfg)[0])


class Salary(TempEnv):
    def test_monthly_rub(self):
        r = {"USD": 80, "RUB": 1}
        self.assertEqual(salary.monthly_rub(120000, "USD", "year", r), 800000)
        self.assertEqual(salary.monthly_rub(300000, "RUB", "month", r), 300000)
        self.assertEqual(salary.monthly_rub(50, "USD", "hour", r), 640000)
        # «месячная» сумма в долларах выше 2,5 млн ₽: на деле годовая
        self.assertEqual(salary.monthly_rub(405000, "USD", "month", r), 405000 * 80 / 12)
        self.assertIsNone(salary.monthly_rub(100, "XYZ", "month", r))

    def test_market_of(self):
        self.assertEqual(salary.market_of({"market": "nl"}, "EUR"), "NL")
        self.assertEqual(salary.market_of({}, "KZT"), "KZ")
        self.assertIsNone(salary.market_of({}, "USD"))


class ApplyRoute(TempEnv):
    def row(self, **kw):
        base = {"source": "ats", "extra": "{}", "contact": "", "brain": "{}"}
        base.update(kw)
        return base

    def test_routes(self):
        self.assertEqual(core.apply_route(self.row(source="hh")), "hh")
        self.assertEqual(core.apply_route(self.row()), "form")
        self.assertEqual(core.apply_route(self.row(source="trudvsem", extra=json.dumps({"apply_email": "a@b.ru"}))), "email")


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


class Profiles(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        (prof / "facts.md").write_text("facts", encoding="utf-8")
        self._patches += [mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles"),
                          mock.patch.object(profiles, "ROOT", self.tmp)]   # не смотреть на настоящий run.lock
        for p in self._patches[-3:]:
            p.start()
        self.prof = prof

    def test_write_search_is_valid_toml(self):
        profiles.write_search({"queries_ru": ["Тимлид"], "queries": ["greenhouse worker"],
                               "title_include": r"\bkas|oogst", "title_exclude": "manager"}, ["NL", "KZ"])
        d = tomllib.loads((self.prof / "search.toml").read_text(encoding="utf-8"))
        self.assertEqual(d["filters"]["title_include"], r"\bkas|oogst")
        self.assertTrue(re.compile(d["filters"]["title_include"]).search("kassenmedewerker"))
        self.assertEqual(d["hh"]["kz_queries"], ["Тимлид"])
        self.assertEqual(d["salary"]["countries"], ["NL", "KZ"])
        self.assertEqual(d["telegram"]["channels_file"], "profile/channels.txt")
        self.assertEqual(d["boards"]["companies_file"], "profile/companies.txt")
        self.assertTrue((self.prof / "channels.txt").read_text(encoding="utf-8").startswith("#"))   # пустой список
        self.assertTrue((self.prof / "companies.txt").exists())

    def test_create_and_switch(self):
        self.assertEqual(profiles.create("сезонная"), "")
        (self.prof / "criteria.md").write_text("FARM", encoding="utf-8")
        (self.prof / "search.toml").write_text("[filters]\ntitle_include = \"farm\"\n", encoding="utf-8")
        (self.prof / "channels.txt").write_text("farm_jobs_nl\n", encoding="utf-8")
        self.assertEqual(profiles.switch("основной"), "")
        self.assertFalse((self.prof / "channels.txt").exists())   # у основного профиля каналы из config.toml
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "IT")
        self.assertFalse((self.prof / "search.toml").exists())
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "FARM")
        self.assertTrue((self.prof / "search.toml").exists())
        self.assertIn("20", profiles.create("x" * 25))


class ConfigOverlay(TempEnv):
    def test_search_toml_over_config(self):
        root = self.tmp
        (root / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        (root / "profile" / "search.toml").write_text('[filters]\ntitle_include = "farm"\n[hh]\nqueries = []\n', encoding="utf-8")
        with mock.patch.object(core, "ROOT", root), mock.patch.object(core, "PROFILE", root / "profile"):
            cfg = core.load_config()
        self.assertEqual(cfg["filters"]["title_include"], "farm")
        self.assertEqual(cfg["hh"]["queries"], [])
        self.assertIn("title_exclude", cfg["filters"])   # остальное из config.toml на месте
        self.assertEqual(cfg["salary"]["rates_to_rub"]["RUB"], 1)


class ProfileSearchCheck(TempEnv):
    def test_check_search(self):
        from aa.profiles.profile_wizard import _check_search
        ok, note = _check_search({"title_include": "kas|oogst", "examples": ["Kasmedewerker", "Oogstmedewerker"]})
        self.assertEqual((ok["title_include"], note), ("kas|oogst", ""))
        bad, note = _check_search({"title_include": "kas", "examples": ["Oogstmedewerker"]})
        self.assertEqual(bad["title_include"], ".")
        self.assertTrue(note)
        broken, note = _check_search({"title_include": "(", "examples": []})
        self.assertEqual(broken["title_include"], ".")


class ExtractJson(TempEnv):
    def test_variants(self):
        self.assertEqual(llm.extract_json('```json\n[{"a": 1}]\n```'), [{"a": 1}])
        self.assertEqual(llm.extract_json('Вот ответ: {"x": "y"} готово'), {"x": "y"})
        self.assertEqual(llm.extract_json('[{"a": "x } y"}\n}\n]'), [{"a": "x } y"}])   # лишняя скобка от модели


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


class Registry(TempEnv):
    def test_registry(self):
        from aa.collectors import by_country, registry
        names = [s.name for s in registry.SOURCES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(registry.NAMES[0], "hh")
        self.assertNotIn("alert", registry.NAMES)          # рассылки собираются из почты, не в run
        self.assertEqual(sorted(by_country.COUNTRY_SOURCES["RU"]), ["superjob", "trudvsem"])
        ctx = registry.Ctx(cfg={"telegram": {}}, days=3, b={"weworkremotely": True, "remotive": False})
        self.assertTrue(registry.enabled(registry.get("wwr"), ctx))      # флаг с другим именем
        self.assertFalse(registry.enabled(registry.get("remotive"), ctx))
        self.assertFalse(registry.enabled(registry.get("hh"), ctx))          # без запросов hh не запускается
        ctx.cfg["hh"] = {"queries": ["Team Lead"]}
        self.assertTrue(registry.enabled(registry.get("hh"), ctx))
        self.assertTrue(registry.get("arbeitnow").filters_inside)           # пустой результат после фильтра ролей не тревога
        v = Vacancy(id="x", source="remotive", url="", title="t", extra={"needs_details": True})
        self.assertIs(registry.details(v, ctx), v)          # у remotive нет деталей: вакансия как есть


class LLM(TempEnv):
    def test_command_and_result(self):
        from aa import llm
        import subprocess as sp
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "ок", "total_cost_usd": 0.01}), stderr="")
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fake_run), \
                mock.patch.object(llm, "health"), mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("привет", "t", tools="Read Grep", cont=True, mcp_config="m.json", model="sonnet")
        self.assertTrue(r.ok)
        self.assertEqual((r.text, r.cost), ("ок", 0.01))
        cmd = calls[0]
        self.assertNotIn("--continue", cmd)        # свой разговор продолжается через --resume (OwnerChatSession)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1:cmd.index("--allowedTools") + 3], ["Read", "Grep"])
        self.assertIn("--strict-mcp-config", cmd)

    def test_failure(self):
        from aa import llm
        import subprocess as sp
        fail = lambda cmd, **kw: sp.CompletedProcess(cmd, 1, stdout="", stderr="usage limit reached")   # noqa: E731
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fail), \
                mock.patch.object(llm, "health") as health, mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("x", "t", check=False)
            self.assertFalse(r.ok)
            health.assert_called_once()
            with self.assertRaises(llm.LLMError):
                llm.run("x", "t")


class Collect(TempEnv):
    def test_collect_by_registry(self):
        from aa import pipeline as run
        from aa.collectors import registry
        fake = registry.Source("fake", "Тест", lambda c: iter([Vacancy(id="fake:1", source="fake", url="u", title="Team Lead"),
                                                               Vacancy(id="fake:2", source="fake", url="u", title="Senior Dev")]))
        off = registry.Source("off", "Выключен", lambda c: iter([Vacancy(id="off:1", source="off", url="u", title="x")]))
        cfg = example_config()
        cfg["boards"]["fake"] = True
        stats, errors = {}, []
        with mock.patch.dict(registry.BY_NAME, {"fake": fake, "off": off}):
            run.collect(cfg, ["fake", "off", "нет-такого"], stats, errors, None)
        self.assertEqual(errors, [])
        self.assertEqual(stats["new"], {"fake": 2})        # выключенный и неизвестный не попадают в отчёт
        n = core.db().execute("SELECT count(*) FROM vacancies WHERE source='fake'").fetchone()[0]
        self.assertEqual(n, 2)


class Triage(TempEnv):
    def _new(self, title, n):
        v = Vacancy(id=f"x:{n}", source="ats", url="u", title=title)
        con = core.db()
        core.upsert_vacancy(con, v)
        con.commit()
        return v

    def test_triage_replaces_regex(self):
        from aa import pipeline as run
        from aa.scoring import triage
        a, b, c = self._new("Engineering Manager", 1), self._new("Бухгалтер", 2), self._new("Junior QA", 3)
        cfg = example_config()
        stats = {}
        with mock.patch.object(triage, "keep", return_value={a.id, c.id}) as keep:
            run.prefilter_and_enrich(cfg, stats, None)
        con = core.db()
        st = {r["id"]: (r["status"], r["status_reason"]) for r in con.execute("SELECT id, status, status_reason FROM vacancies")}
        self.assertEqual(st[a.id][0], "ready")                 # регулярка бы отсекла («manager» нет в ключевых)
        self.assertEqual(st[b.id], ("filtered", "роль не подходит (по названию)"))
        self.assertIn("стоп-слово", st[c.id][1])               # стоп-слова срабатывают до разбора, бесплатно
        self.assertEqual(sorted(v.id for v in keep.call_args[0][0]), [a.id, b.id])

    def test_fallback_to_regex(self):
        from aa import pipeline as run
        from aa.scoring import triage
        a, b = self._new("Senior Frontend Developer", 1), self._new("Бухгалтер", 2)
        with mock.patch.object(triage, "keep", return_value=None):
            stats = {}
            run.prefilter_and_enrich(example_config(), stats, None)
        st = dict(core.db().execute("SELECT id, status FROM vacancies").fetchall())
        self.assertEqual((st[a.id], st[b.id]), ("ready", "filtered"))
        self.assertIn("регулярка", stats["triage"])


class ProfileEvals(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        for p in (mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles"),
                  mock.patch.object(profiles, "ROOT", self.tmp)):
            p.start()
            self._patches.append(p)
        con = core.db()
        for i, (st, score) in enumerate((("rejected", 20), ("queued", 75), ("applied", 80), ("filtered", None))):
            core.upsert_vacancy(con, Vacancy(id=f"v:{i}", source="ats", url="u", title=f"t{i}"))
            con.execute("UPDATE vacancies SET status=?, score=?, letter=? WHERE id=?", (st, score, f"письмо {i}", f"v:{i}"))
        con.commit()

    def state(self):
        return {r["id"]: (r["status"], r["score"]) for r in core.db().execute("SELECT id, status, score FROM vacancies")}

    def test_each_profile_keeps_its_evaluation(self):
        con = core.db()
        core.kv_set(con, "alert_suggestions", '[{"url": "https://it.example"}]')
        self.assertEqual(profiles.create("сезонная"), "")
        st = self.state()
        self.assertEqual(st["v:0"], ("filtered", None))   # чужие вакансии новый профиль не переоценивает
        self.assertEqual(st["v:1"], ("filtered", None))
        self.assertEqual(st["v:2"], ("applied", 80))      # действие общее, не трогается
        self.assertEqual(core.kv_get(con, "profile_requeued"), "0")
        self.assertTrue(core.upsert_vacancy(con, Vacancy(id="v:0", source="ats", url="u", title="t0")))   # нашёл сам
        con.commit()
        self.assertEqual(self.state()["v:0"], ("new", None))
        self.assertEqual(core.kv_get(con, "alert_suggestions"), "")   # рассылки свои у профиля
        con.execute("UPDATE vacancies SET status='rejected', score=10 WHERE id='v:1'")   # новый профиль оценил
        con.commit()
        self.assertEqual(profiles.switch("основной"), "")
        st = self.state()
        self.assertEqual(st["v:1"], ("queued", 75))     # у основного вернулась его оценка
        self.assertEqual(st["v:0"], ("rejected", 20))
        self.assertIn("it.example", core.kv_get(con, "alert_suggestions"))
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual(self.state()["v:1"], ("rejected", 10))

    def test_stats_per_profile(self):
        from aa.report import stats_text
        con = core.db()
        self.assertEqual(profiles.create("сезонная"), "")
        self.assertTrue(core.upsert_vacancy(con, Vacancy(id="s:1", source="ats", url="u", title="Picker")))
        self.assertTrue(core.upsert_vacancy(con, Vacancy(id="v:0", source="ats", url="u", title="t0")))   # забрал себе
        con.commit()
        mine = dict(con.execute("SELECT id, profile FROM vacancies"))
        self.assertEqual((mine["s:1"], mine["v:0"], mine["v:1"]), ("сезонная", "сезонная", "основной"))
        text = stats_text(con)
        self.assertIn("«сезонная»", text)
        self.assertRegex(text, r"Итого\s+2\s")   # только найденные этим профилем
        self.assertEqual(profiles.switch("основной"), "")
        self.assertNotRegex(stats_text(con), r"Итого\s+2\s")

    def test_no_switch_during_run(self):
        (self.tmp / "work").mkdir(exist_ok=True)
        (self.tmp / "work" / "run.lock").write_text("1")
        self.assertIn("идёт поиск", profiles.create("другой"))


class NoTokenInLogs(TempEnv):
    def test_httpx_quiet(self):
        import logging
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)   # адреса с токеном бота не в журнал


class Subscribe(TempEnv):
    def test_flow_without_consent_and_with(self):
        from aa.profiles import subscribe
        con = core.db()
        core.kv_set(con, "alert_suggestions", json.dumps([{"name": "Uitzendbureau.nl", "url": "https://www.uitzendbureau.nl"},
                                                           {"name": "Indeed", "url": "https://nl.indeed.com/x"}]))
        with mock.patch.dict(os.environ, {"SMTP_USER": "me@example.com"}), \
                mock.patch.object(subscribe, "subscribe_one", side_effect=[{"status": "confirm_pending", "sender_hint": "uitzendbureau.nl"},
                                                                            {"status": "account", "reason": "вход"}]) as one, \
                mock.patch("aa.bot.send"), mock.patch("aa.apply.webforms.LOCK", self.tmp / "forms.lock"):
            self.assertEqual(subscribe.tick({"mode": {"live": False}}), [])   # без согласия ничего
            one.assert_not_called()
            subscribe.set_consent(True, con)
            res = subscribe.tick({"mode": {"live": False}})
        self.assertEqual([r["status"] for r in res], ["confirm_pending", "account"])
        self.assertEqual(subscribe.pending(con), [])                        # повторно не пробует
        data = subscribe.subs(con)
        self.assertEqual(data["uitzendbureau.nl"]["status"], "confirm_pending")

    def test_confirm_link(self):
        from aa.profiles import subscribe
        import httpx
        con = core.db()
        core.kv_set(con, "alert_subs", json.dumps({"uitzendbureau.nl": {"status": "confirm_pending", "sender": "uitzendbureau.nl"}}))
        links = [("Bevestig je e-mailadres", "https://www.uitzendbureau.nl/alert/confirm?t=1"), ("Afmelden", "https://x/unsub")]
        with mock.patch.object(httpx, "get", return_value=httpx.Response(200)) as get, mock.patch("aa.bot.send"):
            self.assertTrue(subscribe.confirm_from_mail(con, "mail.uitzendbureau.nl", "Bevestig je vacature alert", links))
        self.assertIn("confirm", get.call_args[0][0])
        self.assertEqual(subscribe.subs(con)["uitzendbureau.nl"]["status"], "confirmed")
        self.assertFalse(subscribe.confirm_from_mail(con, "other.nl", "Bevestig", links))   # не ждём от этого сайта


class BotQuestionnaire(TempEnv):
    def test_long_answer_to_bot_not_sent(self):
        from aa import pipeline as run
        hours = mock.patch.object(run, "in_work_hours", return_value=True)   # тест не зависит от времени суток
        hours.start()
        self.addCleanup(hours.stop)
        from aa.scoring import brain
        from aa.apply import hh
        chat = {"chat_id": "n1", "message_id": 1, "is_bot": True, "vacancy": "AI", "company": "X", "state": "response",
                "history": "Работодатель: подготовил несколько вопросов\nРаботодатель: Готовы к переезду?"}
        long = "Здравствуйте! Да, готов к переезду, переезжаю один, визы не нужны."
        cfg = example_config()
        cfg.setdefault("chats", {})["auto_reply"] = True
        with mock.patch.object(hh, "pending_chats", return_value=[chat]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": long}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(run, "alert_chat") as alert, \
                mock.patch.object(run, "load_config", return_value=cfg), mock.patch("aa.bot.send"):
            run.chats({}, [], object(), False)
        send_chat.assert_not_called()
        alert.assert_called_once()
        with mock.patch.object(hh, "pending_chats", return_value=[dict(chat, message_id=2)]), \
                mock.patch.object(brain, "answer_chats", return_value=[{"chat_id": "n1", "answer": "Да"}]), \
                mock.patch.object(hh, "send_chat") as send_chat, mock.patch.object(run, "load_config", return_value=cfg), \
                mock.patch("aa.bot.send"):
            run.chats({}, [], object(), False)
        send_chat.assert_called_once_with(mock.ANY, "n1", "Да")


class InsightsAndInterview(TempEnv):
    def _vac(self, n, source, score, hh_state=None, status="applied"):
        con = core.db()
        core.upsert_vacancy(con, Vacancy(id=f"{source}:{n}", source=source, url="u", title=f"Роль {n}", company="К"))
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
        from aa.apply import interview
        con = core.db()
        at = (datetime.now(interview.MSK) + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M")
        interview._schedule(con, "hh:1", at, {"title": "Тимлид", "company": "К"})
        sent = []
        with mock.patch("aa.bot.send", lambda t, b=None: sent.append(t)):
            interview.remind()
            interview.remind()                       # повторно не напоминает
        self.assertEqual(len(sent), 1)
        self.assertIn("через час", sent[0])
        interview._schedule(con, "hh:2", "не дата", {"title": "x", "company": ""})
        self.assertEqual(len(json.loads(core.kv_get(con, "interview_reminders"))), 1)


class OwnerChatSession(TempEnv):
    def test_resume_own_session(self):
        from aa import llm
        import subprocess as sp
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "ок", "session_id": f"s{len(calls)}"}), stderr="")
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fake), \
                mock.patch.object(llm, "health"), mock.patch.object(llm, "WORK_DIR", self.tmp), \
                mock.patch.object(llm, "provider", return_value="claude"):
            llm.run("первый вопрос", "owner_chat", cont=False)        # новый разговор владельца
            llm.run("разбор названий", "triage0")                     # автоматический вызов бота
            llm.run("второй вопрос", "owner_chat", cont=True)
        self.assertNotIn("--continue", calls[2])
        self.assertEqual(calls[2][calls[2].index("--resume") + 1], "s1")   # свой разговор, а не разбор названий
        self.assertNotIn("--resume", calls[1])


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
                mock.patch("aa.bot.send", lambda t, b=None: sent.append((t, b)) or 42), \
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


class AlertsFolder(TempEnv):
    def test_move_uses_move_or_copy(self):
        from unittest import mock
        from aa.apply import inbox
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


class Geo(TempEnv):
    def test_countries_in(self):
        from aa import geo
        self.assertEqual(geo.countries_in("Venlo, Netherlands"), {"NL"})
        self.assertEqual(geo.countries_in("Den Haag / Westland, Nederland"), {"NL"})
        self.assertEqual(geo.countries_in("Columbus, OH"), {"US"})
        self.assertEqual(geo.countries_in("Newark, New Jersey"), {"US"})        # не остров Джерси
        self.assertEqual(geo.countries_in("San Jose, CA"), {"US", "CA"})        # двузначный код: оба варианта
        self.assertEqual(geo.countries_in("Rotterdam"), set())                  # страны нет: не отсекаем

    def test_location_ok(self):
        from aa import geo
        self.assertTrue(geo.location_ok("Rotterdam", False, ["NL"]))
        self.assertTrue(geo.location_ok("Paris, France; Amsterdam, Netherlands", False, ["NL"]))
        self.assertFalse(geo.location_ok("Thessaloniki, Greece", False, ["NL"]))
        self.assertTrue(geo.location_ok("Thessaloniki, Greece", True, ["NL"]))  # удалённая
        self.assertTrue(geo.location_ok("Columbus, OH", False, []))             # фильтр выключен
        self.assertEqual(geo.targets({"filters": {}}), [])

    def test_alert_suggestions_of_all_profiles(self):
        from aa.apply import inbox
        con = core.db()
        core.kv_set(con, "profile_kv:грядки NL", json.dumps({"alert_suggestions": json.dumps([{"url": "https://www.youngcapital.nl/x"}])}))
        self.assertEqual(inbox._alert_domain(con, "mail.youngcapital.nl"), "suggested")
        self.assertEqual(inbox._alert_domain(con, "example.org"), "")


class AdzunaAuto(TempEnv):
    def test_key_enables_for_supported_country(self):
        from aa.collectors import registry
        from aa.scoring import salary
        s = registry.BY_NAME["adzuna"]
        ctx = lambda b, cs: registry.Ctx(cfg={"salary": {"countries": cs}, "boards": b}, days=3, b=b)   # noqa: E731
        with mock.patch.object(salary, "_adzuna_key", return_value=("id", "key")), \
                mock.patch.object(salary, "targets", side_effect=lambda cfg, con=None: cfg["salary"]["countries"]):
            self.assertTrue(registry.enabled(s, ctx({}, ["NL"])))
            self.assertFalse(registry.enabled(s, ctx({}, ["RU"])))           # в России Adzuna нет
            self.assertFalse(registry.enabled(s, ctx({"adzuna": False}, ["NL"])))   # явно выключен
        with mock.patch.object(salary, "_adzuna_key", return_value=None):
            self.assertFalse(registry.enabled(s, ctx({}, ["NL"])))


class EmptyFilters(TempEnv):
    def test_empty_exclude_does_not_match_everything(self):
        from aa.scoring import filters
        cfg = core.load_config()
        cfg["filters"].update(title_include=".", title_exclude="", exclude_employers="")
        v = core.Vacancy(id="x:1", source="ats", url="https://x", title="Senior Backend Engineer", company="X")
        ok, why = filters.prefilter(v, cfg)
        self.assertNotIn("стоп-слово", why)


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
        from aa import pipeline as run
        from aa.apply import original
        con = core.db()
        v = core.Vacancy(id="adzuna:NL:2", source="adzuna", url="https://www.adzuna.nl/details/2", title="Lead", company="Gone")
        core.upsert_vacancy(con, v)
        with mock.patch.object(original, "resolve", return_value=""):
            self.assertFalse(run._to_original(con, v))
        self.assertEqual(con.execute("SELECT status FROM vacancies WHERE id=?", (v.id,)).fetchone()[0], "skipped")
        with mock.patch.object(original, "resolve", return_value="https://x.jobs.personio.de/job/1"):
            self.assertTrue(run._to_original(con, v))
        self.assertIn("personio", con.execute("SELECT extra FROM vacancies WHERE id=?", (v.id,)).fetchone()[0])


class SalaryHint(TempEnv):
    def test_hint_from_similar_roles(self):
        from aa.scoring import salary
        con = core.db()
        for i, (t, lo, hi) in enumerate([("Team Lead Engineering", 90000, 110000), ("Engineering Team Lead", 95000, 115000),
                                         ("Team Lead Backend", 85000, 100000), ("Marketing Manager", 50000, 60000),
                                         ("Junk", 1, 1)]):
            core.upsert_vacancy(con, core.Vacancy(id=f"adzuna:DE:{i}", source="adzuna", url=f"https://x/{i}", title=t,
                                                  company="C", location="Berlin, DE", salary_from=lo, salary_to=hi,
                                                  currency="EUR", salary_period="year", extra={"country": "DE"}))
        h = salary.form_hint("DE", "Team Lead Engineering", con)
        self.assertTrue(h["similar"])
        self.assertEqual(h["n"], 3)
        self.assertGreaterEqual(h["low"], 90000)
        self.assertIn("EUR", salary.hint_text(h))
        self.assertIn("EUR", salary.form_hint("FR", "Team Lead", con)["region"])   # мало во Франции: страны с евро
        self.assertIsNone(salary.form_hint("US", "Team Lead", con))                # долларов нет совсем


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


class Clip(TempEnv):
    def test_word_boundary(self):
        self.assertEqual(core.clip("Форма не отправлена, ждём ответ", 18), "Форма не…")
        self.assertEqual(core.clip("коротко", 50), "коротко")


class AtsTitleEmpty(TempEnv):
    def test_empty_exclude_lets_titles_through(self):
        from aa.collectors.ats import AtsTitle
        rx = AtsTitle({"filters": {"title_include": ".", "title_exclude": "", "ats_role_include": ".", "ats_role_exclude": ""}})
        self.assertTrue(rx.search("Senior Engineering Manager"))


class CompanyDiscovery(TempEnv):
    def test_rank_and_triage_budget(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dc", str(core.ROOT / "scripts" / "discover_companies.py"))
        dc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dc)
        big = {"it": {"ats": "greenhouse", "slug": "big", "name": "Big"}, "total": 400,
               "fit": [{"title": f"Engineer {i}", "location": "Berlin", "text": ""} for i in range(60)]}
        visa = {"it": {"ats": "lever", "slug": "visa", "name": "Visa"}, "total": 20,
                "fit": [{"title": "Backend Engineer", "location": "Amsterdam", "text": "We offer visa sponsorship"}]}
        from aa.scoring import triage
        with mock.patch.object(triage, "keep", return_value=None):          # модель не ответила: считаем все
            passed = dc._triaged([big, visa])
        self.assertEqual(passed, {"big": dc.PER_COMPANY, "visa": 1})       # от компании не больше PER_COMPANY
        big["passed"], visa["passed"] = passed["big"], passed["visa"]
        self.assertEqual(sorted([big, visa], key=dc._rank)[0]["it"]["slug"], "visa")   # виза первой

    def test_prune_useless_company(self):
        import importlib.util
        from datetime import date, timedelta
        spec = importlib.util.spec_from_file_location("dc", str(core.ROOT / "scripts" / "discover_companies.py"))
        dc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dc)
        con = core.db()
        old = (date.today() - timedelta(days=30)).isoformat()
        p = self.tmp / "companies.txt"
        p.write_text(f"greenhouse:dead   # Dead (добавлено {old})\nlever:good   # Good (добавлено {old})\n", encoding="utf-8")
        for i in range(3):
            core.upsert_vacancy(con, Vacancy(id=f"ats:gh:dead:{i}", source="ats", url="u", title=f"t{i}", company="Dead"))
        core.upsert_vacancy(con, Vacancy(id="ats:lever:good:1", source="ats", url="u", title="x", company="Good"))
        con.execute("UPDATE vacancies SET score=20 WHERE id LIKE 'ats:gh:dead:%'")
        con.execute("UPDATE vacancies SET score=80 WHERE id='ats:lever:good:1'")
        con.commit()
        self.assertEqual(dc._prune(con, p, {"limits": {"min_score_apply": 60}}), ["greenhouse:dead"])
        text = p.read_text(encoding="utf-8")
        self.assertIn("# off", text.splitlines()[0])
        self.assertTrue(text.splitlines()[1].startswith("lever:good"))


class OwnerReplyDone(TempEnv):
    def test_reply_to_answered_question(self):
        from aa.apply import owner
        con = core.db()
        core.kv_set(con, "owner_q:60", json.dumps({"q": "Consent?", "scope": "везде", "save": False}))
        owner.take_reply(con, 60, "Yes")
        self.assertIn("уже принят", owner.take_reply(con, 60, "Yes"))


class ForEachProfile(TempEnv):
    def test_visits_enabled_and_restores_active(self):
        from aa import pipeline as run
        from aa import profiles
        state = {"active": "основной"}
        seen = []

        def switch(name, con=None, internal=False):
            state["active"] = name
            return ""
        with mock.patch.object(profiles, "active", side_effect=lambda con=None: state["active"]), \
                mock.patch.object(profiles, "enabled", return_value=["основной", "ЕС виза"]), \
                mock.patch.object(profiles, "switch", side_effect=switch):
            run.for_each_profile(lambda: seen.append(state["active"]), mock.Mock(dry_run=False))
        self.assertEqual(seen, ["основной", "ЕС виза"])
        self.assertEqual(state["active"], "основной")      # активный профиль вернулся

    def test_single_profile_runs_once(self):
        from aa import pipeline as run
        from aa import profiles
        seen = []
        with mock.patch.object(profiles, "active", return_value="основной"), \
                mock.patch.object(profiles, "enabled", return_value=["основной"]):
            run.for_each_profile(lambda: seen.append(1), mock.Mock(dry_run=False))
        self.assertEqual(seen, [1])


class TgContacts(unittest.TestCase):
    def test_author_in_url_and_mini_app_are_not_recruiters(self):
        from aa.apply.tg_dm import USER_RE
        from aa.collectors.telegram import CONTACT_RE
        text = "https://teletype.in/@remoteit/FZu, https://t.me/tribute/app, пишите @jane_hr или t.me/bob_smith"
        self.assertEqual([m.group(1) for m in USER_RE.finditer(text)], ["jane_hr", "bob_smith"])
        self.assertEqual([m.group(0) for m in CONTACT_RE.finditer(text)], ["@jane_hr"])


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


class CheckQueue(TempEnv):
    def test_closed_ats_vacancy_removed_aggregator_kept(self):
        from unittest import mock
        from aa.apply import original
        con = core.db()
        for vid, url in (("a:1", "https://jobs.ashbyhq.com/Acme/1"), ("a:2", "https://www.adzuna.de/details/2"),
                         ("a:3", "https://boards.greenhouse.io/acme/jobs/3")):
            core.upsert_vacancy(con, Vacancy(id=vid, source="ats", url=url, title=vid))
            con.execute("UPDATE vacancies SET status='queued' WHERE id=?", (vid,))
        con.commit()
        with mock.patch.object(original, "alive", side_effect=lambda u: "greenhouse" in u):
            gone = original.check_queue(con)
        st = dict(con.execute("SELECT id, status FROM vacancies"))
        self.assertEqual(len(gone), 1)
        self.assertEqual((st["a:1"], st["a:2"], st["a:3"]), ("skipped", "queued", "queued"))
