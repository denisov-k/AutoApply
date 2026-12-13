"""Разбор ответов источников на сохранённых настоящих ответах (tests/fixtures/)."""
from unittest import mock

from base import FakeHTTP, TempEnv, example_config, fixture

import httpx

from aa import platforms
from aa.collectors import arbeitnow, common, russia
from aa.core import Vacancy


class Trudvsem(TempEnv):
    def test_parse_and_email_route(self):
        cfg = {"boards": {"ru_queries": ["python"]}, "hh": {}}
        with FakeHTTP({"opendata.trudvsem.ru": (200, fixture("trudvsem.json"))}).patch():
            vs = list(russia.trudvsem(cfg, 3))
        self.assertEqual(len(vs), 2)
        a, b = vs
        self.assertTrue(a.id.startswith("trudvsem:") and a.title and a.company)
        self.assertEqual(a.extra.get("apply_email"), "hr@example.ru")
        self.assertEqual(a.contact, "hr@example.ru")
        self.assertNotIn("apply_email", b.extra)
        self.assertTrue(a.url.startswith("https://trudvsem.ru/"))
        if a.salary_from or a.salary_to:
            self.assertEqual(a.currency, "RUB")


class Arbeitnow(TempEnv):
    def test_role_filter(self):
        cfg = example_config()
        # первая страница из фикстуры, дальше пусто (как у настоящего API, когда вакансии кончились)
        with FakeHTTP({"page=1": (200, fixture("arbeitnow.json")), "arbeitnow.com": (200, b'{"data": []}')}).patch():
            vs = list(arbeitnow.arbeitnow(cfg, 36500))
        # в фикстуре 2 инженерные роли и 1 другая: строгий фильтр ролей оставляет инженерные
        self.assertEqual(len(vs), 2)
        for v in vs:
            self.assertTrue(v.id.startswith("arbeitnow:") and v.url.startswith("https://"))


class AtsFeeds(TempEnv):
    ROUTES = {
        "api.smartrecruiters.com": (200, fixture("smartrecruiters.json")),
        "apply.workable.com": (200, fixture("workable.json")),
        "recruitee.com": (200, fixture("recruitee.json")),
        "jobs.personio.de": (200, fixture("personio.xml")),
        "teamtailor.com": (200, fixture("teamtailor.rss")),
    }

    def test_each_kind(self):
        fake = FakeHTTP(self.ROUTES)
        with fake.patch():
            with httpx.Client() as c:
                for kind, slug in (("smartrecruiters", "BoschGroup"), ("workable", "1000heads"),
                                   ("recruitee", "11bitstudios"), ("personio", "1komma5grad"),
                                   ("teamtailor", "polestar")):
                    with self.subTest(kind=kind):
                        name, jobs = platforms.feed(c, kind, slug)
                        self.assertTrue(name)
                        self.assertGreaterEqual(len(jobs), 1)
                        for j in jobs:
                            self.assertTrue(j["title"])
                            self.assertTrue(j["apply_url"].startswith("http"))
                            self.assertIsInstance(j["remote"], bool)
        # SmartRecruiters: одна страница, раз totalFound не больше 100
        self.assertEqual(sum("smartrecruiters" in u for u in fake.seen), 1)

    def test_recruitee_401(self):
        with FakeHTTP({"recruitee.com": (401, b"{}")}).patch():
            with httpx.Client() as c, self.assertRaisesRegex(RuntimeError, "ключ работодателя"):
                platforms.feed(c, "recruitee", "x")


class SuperJob(TempEnv):
    def test_without_key_asks_and_yields_nothing(self):
        from aa import keys
        with mock.patch.object(keys, "get", return_value=None), mock.patch.object(keys, "remind") as remind:
            self.assertEqual(list(russia.superjob({"hh": {"queries": ["python"]}}, 3)), [])
        remind.assert_called_once_with("superjob")


class Platform(TempEnv):
    def test_platform_of(self):
        self.assertEqual(common.platform_of("https://nl.indeed.com/viewjob?jk=1"), "nl.indeed.com")
        self.assertEqual(common.platform_of("https://www.superjob.ru/vakansii/x.html"), "www.superjob.ru")
        self.assertIsNone(common.platform_of("https://job-boards.greenhouse.io/x/jobs/1"))
        self.assertIsNone(common.platform_of(None))


class Platforms(TempEnv):
    def test_by_url_and_notes_only_for_own_platform(self):
        from aa import platforms
        self.assertEqual(platforms.by_url("https://jobs.smartrecruiters.com/IFS1/123").NAME, "smartrecruiters")
        self.assertEqual(platforms.by_url("https://robo.bamboohr.com/careers/178").NAME, "bamboohr")
        self.assertIsNone(platforms.by_url("https://www.adzuna.de/details/1"))
        self.assertTrue(platforms.is_employer_ats("https://acme.wd3.myworkdayjobs.com/x"))
        sr = platforms.forms_notes("https://jobs.smartrecruiters.com/IFS1/123", chrome=True)
        self.assertIn("aa-proxy-cv", sr)
        self.assertNotIn("aa-proxy-cv", platforms.forms_notes("https://jobs.smartrecruiters.com/IFS1/123"))  # сервер
        self.assertNotIn("SmartRecruiters", platforms.forms_notes("https://robo.bamboohr.com/careers/178"))
        self.assertEqual(platforms.forms_notes("https://example.com/jobs/1"), "")

    def test_collector_keeps_ids_and_fields(self):
        """Сбор через модули площадок: id вакансий в базе прежние (ats:gh:..., ats:lever:...)."""
        from aa.collectors import ats
        gh = {"jobs": [{"id": 7, "title": "Senior Software Engineer", "location": {"name": "Remote, EU"},
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/7", "updated_at": "2099-01-01T00:00:00Z"}]}
        lever = [{"id": "ab", "text": "Backend Engineer", "categories": {"location": "Berlin"}, "createdAt": 4070908800000,
                  "hostedUrl": "https://jobs.lever.co/acme/ab", "applyUrl": "https://jobs.lever.co/acme/ab/apply",
                  "salaryRange": {"min": 70000, "max": 90000, "currency": "EUR", "interval": "per-year-salary"}}]
        cfg = example_config()
        cfg["filters"].update(title_include="", title_exclude="")
        import json
        with FakeHTTP({"boards-api.greenhouse.io": (200, json.dumps(gh).encode()),
                       "api.lever.co": (200, json.dumps(lever).encode())}).patch(), \
                mock.patch.object(ats, "ats_companies", return_value=[("greenhouse", "acme", "Acme"), ("lever", "acme", "Acme")]), \
                mock.patch("time.sleep"):
            vs = list(ats._ats_raw(cfg, 30, ""))
        by = {v.id: v for v in vs}
        g, lv = by["ats:gh:acme:7"], by["ats:lever:acme:ab"]
        self.assertTrue(g.remote)
        self.assertEqual((g.extra["job_id"], g.extra["needs_details"]), (7, True))
        self.assertEqual((lv.salary_from, lv.currency, lv.salary_period), (70000, "EUR", "year"))
        self.assertEqual(lv.extra["apply_url"], "https://jobs.lever.co/acme/ab/apply")
        self.assertEqual(g.company, "Acme")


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


class AtsTitleEmpty(TempEnv):
    def test_empty_exclude_lets_titles_through(self):
        from aa.collectors.ats import AtsTitle
        rx = AtsTitle({"filters": {"title_include": ".", "title_exclude": "", "ats_role_include": ".", "ats_role_exclude": ""}})
        self.assertTrue(rx.search("Senior Engineering Manager"))
