"""Отбор и оценка: фильтры, быстрый разбор, зарплаты."""
from unittest import mock

from base import TempEnv, example_config

from aa import core
from aa import vacancies
from aa.scoring import filters, salary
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


class EmptyFilters(TempEnv):
    def test_empty_exclude_does_not_match_everything(self):
        from aa.scoring import filters
        cfg = core.load_config()
        cfg["filters"].update(title_include=".", title_exclude="", exclude_employers="")
        v = core.Vacancy(id="x:1", source="ats", url="https://x", title="Senior Backend Engineer", company="X")
        ok, why = filters.prefilter(v, cfg)
        self.assertNotIn("стоп-слово", why)


class Triage(TempEnv):
    def _new(self, title, n):
        v = Vacancy(id=f"x:{n}", source="ats", url="u", title=title)
        con = core.db()
        vacancies.upsert_vacancy(con, v)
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


class SalaryHint(TempEnv):
    def test_hint_from_similar_roles(self):
        from aa.scoring import salary, salary_dialog
        con = core.db()
        for i, (t, lo, hi) in enumerate([("Team Lead Engineering", 90000, 110000), ("Engineering Team Lead", 95000, 115000),
                                         ("Team Lead Backend", 85000, 100000), ("Marketing Manager", 50000, 60000),
                                         ("Junk", 1, 1)]):
            vacancies.upsert_vacancy(con, core.Vacancy(id=f"adzuna:DE:{i}", source="adzuna", url=f"https://x/{i}", title=t,
                                                  company="C", location="Berlin, DE", salary_from=lo, salary_to=hi,
                                                  currency="EUR", salary_period="year", extra={"country": "DE"}))
        h = salary.form_hint("DE", "Team Lead Engineering", con)
        self.assertTrue(h["similar"])
        self.assertEqual(h["n"], 3)
        self.assertGreaterEqual(h["low"], 90000)
        self.assertIn("EUR", salary_dialog.hint_text(h))
        self.assertIn("EUR", salary.form_hint("FR", "Team Lead", con)["region"])   # мало во Франции: страны с евро
        self.assertIsNone(salary.form_hint("US", "Team Lead", con))                # долларов нет совсем
