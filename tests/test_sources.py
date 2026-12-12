"""Разбор ответов источников на сохранённых настоящих ответах (tests/fixtures/)."""
from unittest import mock

from base import FakeHTTP, TempEnv, example_config, fixture

import httpx

from aa import boards


class Trudvsem(TempEnv):
    def test_parse_and_email_route(self):
        cfg = {"boards": {"ru_queries": ["python"]}, "hh": {}}
        with FakeHTTP({"opendata.trudvsem.ru": (200, fixture("trudvsem.json"))}).patch():
            vs = list(boards.trudvsem(cfg, 3))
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
            vs = list(boards.arbeitnow(cfg, 36500))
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
                        name, jobs = boards.ats_feed(c, kind, slug)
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
                boards.ats_feed(c, "recruitee", "x")


class SuperJob(TempEnv):
    def test_without_key_asks_and_yields_nothing(self):
        from aa import keys
        with mock.patch.object(keys, "get", return_value=None), mock.patch.object(keys, "remind") as remind:
            self.assertEqual(list(boards.superjob({"hh": {"queries": ["python"]}}, 3)), [])
        remind.assert_called_once_with("superjob")


class Platform(TempEnv):
    def test_platform_of(self):
        self.assertEqual(boards.platform_of("https://nl.indeed.com/viewjob?jk=1"), "nl.indeed.com")
        self.assertEqual(boards.platform_of("https://www.superjob.ru/vakansii/x.html"), "www.superjob.ru")
        self.assertIsNone(boards.platform_of("https://job-boards.greenhouse.io/x/jobs/1"))
        self.assertIsNone(boards.platform_of(None))
