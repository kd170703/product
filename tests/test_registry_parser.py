"""Domain checks using synthetic, non-confidential workbook data."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openpyxl import Workbook, load_workbook

from monitoring.services.registry_parser import parse_registry


class RegistryParserTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic.xlsx"
        workbook = Workbook()
        sociology = workbook.active
        sociology.title = "1 Блок - Социсследование"
        sociology.append(["Исследование, 01.04.2025 - 30.04.2025"])
        sociology.append(["Тема", "Вопрос", "Ответ", "Значение", "Единицы", "Страница"])
        sociology.append(
            [
                "СБЕРЕЖЕНИЯ",
                "В какой форме Вы храните Ваши сбережения?",
                "Долевое или накопительное страхование жизни",
                5,
                "% среди имеющих сбережения",
                37,
            ]
        )
        sociology.append(
            [
                "СТРАХОВАНИЕ*",
                'Вопросы отсутствуют в первоначальной версии таблицы - предлагается добавить показатель "В какой форме Вы храните Ваши сбережения?"',
                "Делают взносы в долевое или накопительное страхование жизни",
                5,
                "% среди респондентов, имеющих сбережения",
                37,
            ]
        )
        sociology.append(
            [
                "ЛИЧНЫЙ БЮДЖЕТ",
                "Порядок расходов",
                "Жилье",
                1,
                "место в ранжированном списке, ранг",
                34,
            ]
        )
        sociology.append(
            [
                "ВОВЛЕЧЕНИЕ ГРАЖДАН В ПРОЦЕССЫ",
                "Вопросы отсутствуют в первоначальной версии таблицы",
                "Нет вопроса",
                "-",
                "-",
                "-",
            ]
        )
        statistics = workbook.create_sheet("2 Блок - Статистика")
        statistics.append(["Статистика"])
        statistics.append(
            [
                "Тема",
                "Показатель",
                "Единицы",
                "IV кв. 2024 / 2024",
                "Источник",
                "IV кв. 2025 / 2025",
                "Источник",
                "I кв. 2026",
                "Источник",
            ]
        )
        statistics.append(
            [
                "ИНВЕСТИРОВАНИЕ",
                "Число счетов, млн ед.",
                "тыс. счетов",
                12.5,
                '=HYPERLINK("https://example.org/source.xlsx","Источник")',
                13.5,
                "Нет ссылки",
                "Данные отсутствуют",
                "Нет данных",
            ]
        )
        fintest = workbook.create_sheet("3 Блок - Финансовый тест")
        fintest.append(["Финансовый тест"])
        fintest.append(
            [
                "Тема",
                "Вопрос",
                "август - декабрь 2024 года",
                None,
                "2025 год",
                None,
                "I полугодие 2026 года",
            ]
        )
        fintest.append([None, None, "Количество", "%", "Количество", "%", "Количество", "%"])
        fintest.append(["НАЛОГИ", "Синтетический вопрос", 0, 0, 100, 0.24, 10, 0])
        for coordinate in ("D4", "F4", "H4"):
            fintest[coordinate].number_format = "0%"
        workbook.save(self.path)
        self.preview = parse_registry(self.path)

    def test_repeat_parse_has_stable_keys_and_preserves_source(self):
        before = self.path.read_bytes()
        again = parse_registry(self.path)
        self.assertEqual(self.preview, again)
        self.assertEqual(before, self.path.read_bytes())
        keys = [row["key"] for row in self.preview["observations"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_repeated_insurance_rubric_links_one_value(self):
        observations = [o for o in self.preview["observations"] if o["section"] == "sociology"]
        self.assertEqual(len(observations), 2)
        insurance = next(o for o in observations if o["unit"] == "%")
        self.assertEqual(len(insurance["source_references"]), 2)
        definition = next(
            i for i in self.preview["indicators"] if i["key"] == insurance["indicator_key"]
        )
        self.assertEqual(set(definition["topics"]), {"savings", "insurance"})
        self.assertTrue(any(o["unit"] == "ранг" for o in observations))

    def test_fintest_keeps_the_original_periods_and_reads_additional_pairs(self):
        workbook = load_workbook(self.path)
        sheet = workbook.worksheets[2]
        sheet["I2"] = "II полугодие 2026 года"
        sheet.merge_cells("I2:J2")
        sheet["I3"], sheet["J3"] = "Количество прохождений", "Доля верных ответов, %"
        sheet["I4"], sheet["J4"] = 80, 0.39
        sheet["K2"] = 2027
        sheet["K3"], sheet["L3"] = "Количество", "%"
        sheet["K4"], sheet["L4"] = 30, 0.25
        workbook.save(self.path)
        preview = parse_registry(self.path)
        self.assertFalse([i for i in preview["issues"] if i["severity"] == "error"])
        rows = [r for r in preview["observations"] if r["section"] == "fintest"]
        self.assertEqual(
            [(r["period_start"], r["period_end"]) for r in rows],
            [
                ("2024-08-01", "2024-12-31"),
                ("2025-01-01", "2025-12-31"),
                ("2026-01-01", "2026-06-30"),
                ("2026-07-01", "2026-12-31"),
                ("2027-01-01", "2027-12-31"),
            ],
        )
        self.assertEqual(rows[3]["source"]["count_cell"], "I4")
        self.assertEqual(rows[3]["source"]["cell"], "J4")
        self.assertEqual(rows[3]["denominator"], "80")
        self.assertEqual(rows[3]["value"], "39.00")

    def test_fintest_parses_the_whole_header_and_ignores_notes_past_the_table(self):
        workbook = load_workbook(self.path)
        sheet = workbook.worksheets[2]
        sheet["J1"] = "Примечание к финтесту"
        for label, start, end in [
            ("2026 год", "2026-01-01", "2026-12-31"),
            ("2-е полугодие 2027 г.", "2027-07-01", "2027-12-31"),
            ("Ⅳ кв. 2027", "2027-10-01", "2027-12-31"),
            ("2 квартал 2028 года", "2028-04-01", "2028-06-30"),
            ("Январь–сентябрь 2026", "2026-01-01", "2026-09-30"),
            ("февраль 2028", "2028-02-01", "2028-02-29"),
            ("05.11.2026 — 15.01.2027", "2026-11-05", "2027-01-15"),
            ("2027-05-15 - 2027-06-28", "2027-05-15", "2027-06-28"),
        ]:
            with self.subTest(label=label):
                sheet["G2"] = label
                workbook.save(self.path)
                preview = parse_registry(self.path)
                self.assertFalse([i for i in preview["issues"] if i["severity"] == "error"])
                row = next(r for r in preview["observations"] if r["source"]["cell"] == "H4")
                self.assertEqual(row["period_label"], label)
                self.assertEqual((row["period_start"], row["period_end"]), (start, end))

    def test_fintest_refuses_ambiguous_dates_and_incomplete_pairs(self):
        for cell, value, code in [
            ("G2", None, "unknown_fintest_period"),
            ("G2", "IV кв. 2026 / 2026", "unknown_fintest_period"),
            ("G2", "III полугодие 2026", "unknown_fintest_period"),
            ("G2", "март — январь 2027 года", "unknown_fintest_period"),
            ("G2", "29.02.2027 - 31.03.2027", "unknown_fintest_period"),
            ("G2", "01.03.2028 - 28.02.2028", "unknown_fintest_period"),
            ("H2", "2027 год", "invalid_fintest_columns"),
            ("H3", None, "invalid_fintest_columns"),
            ("G3", "%", "invalid_fintest_columns"),
        ]:
            with self.subTest(cell=cell, value=value):
                workbook = load_workbook(self.path)
                workbook.worksheets[2][cell] = value
                path = self.path.with_name("invalid.xlsx")
                workbook.save(path)
                preview = parse_registry(path)
                errors = [i for i in preview["issues"] if i["severity"] == "error"]
                self.assertEqual([(i["code"], i["source"]["cell"]) for i in errors], [(code, "G2")])
                self.assertEqual(preview["summary"]["by_section"]["fintest"], 2)

    def test_fintest_flags_an_unpaired_column_even_when_other_periods_are_valid(self):
        workbook = load_workbook(self.path)
        sheet = workbook.worksheets[2]
        sheet["I2"], sheet["I3"], sheet["I4"] = "2027 год", "Количество", 5
        workbook.save(self.path)
        preview = parse_registry(self.path)
        errors = [i for i in preview["issues"] if i["severity"] == "error"]
        self.assertEqual(
            [(i["code"], i["source"]["cell"]) for i in errors], [("invalid_fintest_columns", "I2")]
        )
        self.assertEqual(preview["summary"]["by_section"]["fintest"], 3)

    def test_zero_denominator_is_distinct_from_true_zero(self):
        observations = [o for o in self.preview["observations"] if o["section"] == "fintest"]
        undefined = next(o for o in observations if o["denominator"] == "0")
        true_zero = next(o for o in observations if o["denominator"] == "10")
        self.assertEqual(undefined["data_state"], "na")
        self.assertIsNone(undefined["value"])
        self.assertEqual(undefined["raw_value"], 0)
        self.assertEqual(true_zero["data_state"], "value")
        self.assertEqual(true_zero["value"], "0")

    def test_rounded_share_does_not_invent_correct_count(self):
        observations = [o for o in self.preview["observations"] if o["section"] == "fintest"]
        share = next(o for o in observations if o["denominator"] == "100")
        self.assertEqual(share["value"], "24.00")
        self.assertEqual(share["raw_value"], 0.24)
        self.assertIsNone(share["numerator"])
        self.assertIsNone(share["correct_count"])
        self.assertEqual(share["territory"], "Не уточнено")

    def test_conflicting_unit_and_ambiguous_period_are_review_issues(self):
        codes = {issue["code"] for issue in self.preview["issues"]}
        self.assertIn("unit_conflict", codes)
        self.assertIn("ambiguous_period", codes)
        row = next(o for o in self.preview["observations"] if o["section"] == "statistics")
        self.assertIsNone(row["period_start"])
        self.assertEqual(row["source"]["url"], "https://example.org/source.xlsx")

    def test_new_wave_keeps_study_identity_and_question_versions(self):
        original_study = next(s for s in self.preview["studies"] if s["section"] == "sociology")
        workbook = load_workbook(self.path)
        workbook.worksheets[0]["A1"] = "Исследование, 01.04.2026 - 30.04.2026"
        workbook.save(self.path)
        revised = parse_registry(self.path)
        revised_study = next(s for s in revised["studies"] if s["section"] == "sociology")
        self.assertEqual(original_study["key"], revised_study["key"])
        self.assertEqual(original_study["name"], revised_study["name"])
        self.assertNotEqual(original_study["wave"], revised_study["wave"])
        original_questions = {
            q["key"] for q in self.preview["questions"] if q["section"] == "sociology"
        }
        revised_questions = {q["key"] for q in revised["questions"] if q["section"] == "sociology"}
        self.assertEqual(original_questions, revised_questions)

    def test_business_tax_reference_uses_explicit_answer_alias_without_copy(self):
        workbook = load_workbook(self.path)
        sheet = workbook.worksheets[0]
        sheet.append(
            [
                "НАЛОГИ",
                "Налоговая осведомленность",
                "Имеют представление о налогах и обязательных платежах",
                78,
                "% респондентов",
                69,
            ]
        )
        sheet.append(
            [
                "БИЗНЕС И ПРЕДПРИНИМАТЕЛЬСТВО",
                "Налоговая осведомленность",
                "Связанный показатель по налоговой осведомленности: имеют представление о налогах и обязательных платежах",
                78,
                "% респондентов",
                69,
            ]
        )
        workbook.save(self.path)
        revised = parse_registry(self.path)
        definition = next(
            i for i in revised["indicators"] if i["name"] == "Налоговая осведомленность"
        )
        observations = [
            o for o in revised["observations"] if o["indicator_key"] == definition["key"]
        ]
        self.assertEqual(len(observations), 1)
        self.assertEqual(set(definition["topics"]), {"tax", "business"})
        self.assertEqual(len(observations[0]["source_references"]), 2)
        self.assertIn("raw_answer", observations[0]["source_references"][1])

    def test_stock_quarter_label_does_not_invent_a_stock_date(self):
        workbook = load_workbook(self.path)
        sheet = workbook.worksheets[1]
        sheet.append(
            [
                "СБЕРЕЖЕНИЯ",
                "Сумма вкладов. Остатки средств на счетах",
                "руб.",
                10,
                "https://example.org/table.xlsx",
                20,
                "https://example.org/table.xlsx",
                30,
                "https://example.org/table.xlsx",
            ]
        )
        workbook.save(self.path)
        revised = parse_registry(self.path)
        definition = next(i for i in revised["indicators"] if i["name"].startswith("Сумма вкладов"))
        obs = next(
            o
            for o in revised["observations"]
            if o["indicator_key"] == definition["key"] and o["period_label"] == "I кв. 2026"
        )
        self.assertEqual(obs["metric_kind"], "stock")
        self.assertIsNone(obs["period_start"])
        self.assertIsNone(obs["period_end"])
        self.assertTrue(
            any(
                i["code"] == "stock_date_unconfirmed" and i.get("observation_key") == obs["key"]
                for i in revised["issues"]
            )
        )
