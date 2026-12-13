"""A manual file reference must remain usable without a public link."""

from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from docx import Document
from openpyxl import load_workbook

from monitoring.models import Indicator
from monitoring.services.exports import build_snapshot, render_docx, render_xlsx
from monitoring.services.selectors import filtered_observations


class ManualSourceTests(TestCase):
    def test_manual_file_reference_survives_dashboard_and_both_reports(self):
        self.client.force_login(get_user_model().objects.create_superuser("author"))
        indicator = Indicator.objects.create(
            code="MANUAL", name="Число участников", section="statistics", unit="чел."
        )
        detail = "Сводка.xlsx, лист Итоги, C17"
        response = self.client.post(
            reverse("monitoring:observation_create"),
            {
                "indicator": indicator.pk,
                "territory": "Москва",
                "period_label": "I квартал 2026",
                "period_start": "2026-01-01",
                "period_end": "2026-03-31",
                "period_kind": "flow",
                "data_state": "value",
                "value": "7",
                "unit": "чел.",
                "source_detail": detail,
                "reason": "Сверено с файлом",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(reverse("monitoring:dashboard")), detail, count=1)
        rows = build_snapshot(filtered_observations({}))["rows"]
        self.assertEqual(rows[0]["source_detail"], detail)
        self.assertEqual(rows[0]["provenance"]["detail"], detail)
        self.assertFalse(rows[0]["source_url"])

        book = load_workbook(BytesIO(render_xlsx(rows)))
        self.assertEqual(book["Наблюдения"]["U2"].value, detail)
        self.assertIsNone(book["Наблюдения"]["T2"].hyperlink)
        self.assertEqual(book["Источники"]["C2"].value, detail)
        doc = Document(BytesIO(render_docx(rows)))
        self.assertEqual(sum(p.text.count(detail) for p in doc.paragraphs), 1)
        self.assertEqual(sum(c.text.count(detail) for c in doc.tables[0].columns[1].cells), 1)

    def test_different_references_with_same_label_and_url_stay_separate(self):
        url = "https://example.org/report"
        row = {
            "indicator_name": "Вклады",
            "indicator_code": "DEPOSITS",
            "section": "statistics",
            "period_label": "2026",
            "source_name": "Ручной ввод",
            "source_url": url,
            "unit": "руб.",
        }
        rows = [
            {**row, "value": "13", "provenance": {"detail": "Первая таблица"}},
            {**row, "value": "25", "provenance": {"detail": "Вторая таблица"}},
            {
                **row,
                "value": "19",
                "period_label": "2027",
                "provenance": {"detail": "Первая таблица"},
            },
        ]
        doc = Document(BytesIO(render_docx(rows)))
        cells = [c.text for c in doc.tables[0].columns[1].cells if "Вклады" in c.text]
        self.assertEqual(len(cells), 2)
        self.assertIn("13 руб.", cells[0])
        self.assertIn("19 руб.", cells[0])
        self.assertEqual(cells[0].count("Первая таблица"), 1)
        self.assertNotIn("Вторая таблица", cells[0])
        self.assertIn("25 руб.", cells[1])
        self.assertIn("Вторая таблица", cells[1])
        for detail in ("Первая таблица", "Вторая таблица"):
            self.assertEqual(sum(p.text.count(detail) for p in doc.paragraphs), 1)
        self.assertTrue(
            any(rel.target_ref == url for rel in doc.part.rels.values() if rel.is_external)
        )
        sources = load_workbook(BytesIO(render_xlsx(rows)))["Источники"]
        self.assertEqual(sources.max_row, 3)
        self.assertEqual(sources["C2"].value, "Первая таблица")
        self.assertEqual(sources["C3"].value, "Вторая таблица")
        self.assertEqual(sources["B2"].hyperlink.target, url)

    def test_supplement_does_not_repeat_detail_already_in_structured_source(self):
        rows = [
            {
                "indicator_name": "Прохождения",
                "section": "quiz",
                "period_label": "2026",
                "value": "10",
                "provenance": {
                    "file": "Зачёт.xlsx",
                    "sheet": "Лист",
                    "cell": "D3",
                    "detail": "Зачёт.xlsx",
                },
            }
        ]
        doc = Document(BytesIO(render_docx(rows)))
        text = "\n".join(p.text for p in doc.paragraphs)
        supplement, references = text.split("Источники и версии")
        for part in (supplement, references):
            self.assertEqual(part.count("Зачёт.xlsx"), 1)
            self.assertIn("D3", part)
        book = load_workbook(BytesIO(render_xlsx(rows)))
        self.assertEqual(book["Источники"]["C2"].value, "Зачёт.xlsx, Лист, D3")
