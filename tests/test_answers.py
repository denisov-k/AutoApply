"""База ответов (aa/answers.py): области ответов, в форму только подходящие к вакансии, тот же по смыслу вопрос
заменяется, правка answers.md руками перечитывается в базу."""
from unittest import mock

from base import TempEnv

from aa import answers, core

MD = answers.HEADER + """- [везде] Phone number (international format)? → +7 900 (2026-12-10)
- [Германия] Desired salary (gross per year) for lead roles? → 95 000 EUR (2026-12-11)
- [страны ЕС] Do you have the right to work in this country? → No, need a visa (2026-12-12)
- [OnlineDoctor AG] What is your desired salary? → 70 000 EUR (2026-12-12)
- [IT-вакансии] Website / Portfolio? → https://github.com/me (2026-12-13)
- [США] Are you authorized to work in the United States? → No (2026-12-13)
"""


class Answers(TempEnv):
    def setUp(self):
        super().setUp()
        self.md = self.tmp / "answers.md"
        self.md.write_text(MD, encoding="utf-8")
        self.p = mock.patch.object(answers, "ANSWERS", self.md)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        super().tearDown()

    def test_scope_keys(self):
        self.assertEqual(answers.scope_key("Германия"), answers.scope_key("DE"))   # одна и та же страна
        self.assertEqual(answers.scope_key("везде")[0], "all")
        kind, codes = answers.scope_key("страны ЕС")
        self.assertEqual(kind, "countries")
        self.assertIn("FR", codes)
        self.assertEqual(answers.scope_key("IT-вакансии")[0], "type")
        self.assertEqual(answers.scope_key("OnlineDoctor AG")[0], "company")

    def test_only_answers_for_this_vacancy(self):
        fr = answers.for_vacancy("Dataiku", "Paris, France", "GenAI Engineer")
        self.assertIn("Phone number", fr)
        self.assertIn("right to work", fr)                     # Франция в ЕС
        self.assertIn("Portfolio", fr)                         # тип вакансии решает модель
        self.assertNotIn("95 000", fr)                         # зарплата для Германии не во французскую форму
        self.assertNotIn("70 000", fr)                         # чужая компания
        self.assertNotIn("United States", fr)
        od = answers.for_vacancy("OnlineDoctor AG", "St. Gallen, Switzerland", "Applied AI Engineer")
        self.assertIn("70 000", od)
        anywhere = answers.for_vacancy("Acme", "", "Lead")     # страна неизвестна: все страны
        self.assertIn("95 000", anywhere)
        self.assertIn("United States", anywhere)
        uses = {r["question"][:5]: r["uses"] for r in answers.rows()}
        self.assertEqual(uses["Phone"], 3)                     # видно, какие ответы в ходу

    def test_same_meaning_replaced_in_same_scope(self):
        self.assertEqual(answers.add("Desired salary (gross per year) for lead roles?", "95 000 EUR", "DE"), "same")
        self.assertEqual(answers.add("Desired gross salary per year, lead roles", "100 000 EUR", "DE"), "replaced")
        self.assertEqual(answers.add("Desired gross salary per year, lead roles", "60 000 EUR", "Испания"), "added")
        text = self.md.read_text(encoding="utf-8")
        self.assertNotIn("95 000", text)
        self.assertIn("100 000 EUR", text)
        self.assertEqual(text.count("salary"), 3)              # Германия (заменён), компания, Испания
        self.assertEqual(len(answers.rows()), 7)

    def test_hand_edit_is_read_back(self):
        answers.for_vacancy("Acme", "", "Lead")                # база заполнена, счётчики пошли
        self.md.write_text(MD.replace("+7 900", "+7 911"), encoding="utf-8")
        rows = answers.rows()
        phone = next(r for r in rows if r["question"].startswith("Phone"))
        self.assertEqual((phone["answer"], phone["uses"]), ("+7 911", 1))   # правка видна, счётчик сохранён
        self.assertEqual(len(rows), 6)
        self.assertEqual(core.kv_get(core.db(), "answers_md", ""), answers._hash(self.md.read_text(encoding="utf-8")))
