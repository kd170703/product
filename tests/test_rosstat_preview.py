"""Manual income preview is deliberately separate from automatic downloads."""

import io
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from monitoring.models import ImportBatch, Observation, Source
from monitoring.services.adapters import AdapterError, parse_file
from monitoring.services.importer import confirm_batch, create_preview, process_next_import
from monitoring.services.rosstat_preview import review_saved_income
from monitoring.services.workers import enqueue_source


def example(changes=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Доходы"
    sheet["A1"] = "Среднедушевые денежные доходы населения по субъектам Российской Федерации"
    sheet["A2"] = "в месяц, рублей"
    sheet["B3"] = "2024 год"
    sheet.merge_cells("C3:D3")
    sheet["C3"] = "2025 г."
    sheet["C4"] = "I квартал"
    sheet["D4"] = "II кв."
    sheet["E4"] = "III квартал 2025 года"
    sheet["A5"] = "Российская Федерация"
    sheet["A6"] = "Московская область"
    sheet["A7"] = "г. Москва"
    for r in (5, 6, 7):
        for c in range(2, 6):
            sheet.cell(r, c, r * 1000 + c)
    sheet["B7"] = 0
    for cell, value in (changes or {}).items():
        sheet[cell] = value
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class IncomePreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("bootstrap", stdout=io.StringIO())
        cls.source = Source.objects.get(bootstrap_key="rosstat_income")
        cls.editor = get_user_model().objects.create_user("editor")
        cls.editor.groups.add(Group.objects.get(name="Редактирование"))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=self.root))
        self.client.force_login(self.editor)

    def test_preview_then_confirmation_never_enables_scheduled_import(self):
        url = reverse("monitoring:imports") + f"?source={self.source.pk}"
        response = self.client.get(url)
        self.assertContains(response, "Проверьте строку")
        self.assertEqual(response.context["form"].initial["source"], self.source)
        response = self.client.post(
            url,
            {
                "source": self.source.pk,
                "kind": "source",
                "file": SimpleUploadedFile("income.xlsx", example()),
            },
        )
        self.assertEqual(response.status_code, 302)
        process_next_import()
        batch = ImportBatch.objects.get()
        self.assertEqual(batch.status, "preview", batch.result)
        self.assertEqual(batch.preview["errors"], [])
        self.assertEqual(batch.preview["summary"]["observations"], 4)
        self.assertFalse(Observation.objects.exists())
        review = self.client.get(response.url)
        self.assertContains(review, "Расписание останется на паузе")
        self.assertContains(review, "Доходы · B7")
        self.client.post(response.url, {"action": "confirm"})
        process_next_import()
        self.assertEqual(Observation.objects.count(), 4)
        rows = list(Observation.objects.select_related("current_version").order_by("period_start"))
        self.assertEqual([r.current_version.value for r in rows], [0, 7003, 7004, 7005])
        self.assertTrue(all(r.current_version.status == "pending" for r in rows))
        self.assertEqual(rows[1].period_end.isoformat(), "2025-03-31")
        self.assertEqual(rows[0].period_end.isoformat(), "2024-12-31")
        self.assertEqual(rows[2].current_version.provenance["header_cell"], "C3, D4")
        self.source.refresh_from_db()
        with self.assertRaises(ValidationError):
            enqueue_source(self.source)
        with self.assertRaises(AdapterError):
            parse_file(batch.file.path, self.source.adapter, self.source.mapping)

    def test_wrong_region_units_cumulative_or_mixed_columns_are_blocked(self):
        path = self.root / "example.xlsx"
        for changes in (
            {"A1": "Средняя заработная плата"},
            {"A7": "Московская область"},
            {"A8": "Москва"},
            {"A2": "тыс. рублей в месяц"},
            {"A2": "рублей в год"},
            {"C4": "январь — март"},
            {"D4": "I квартал"},
            {"C4": "за 9 месяцев"},
            {"B7": -1},
            {"E4": "Год"},
            {"D7": "x"},
        ):
            with self.subTest(changes=changes), self.assertRaises(AdapterError):
                path.write_bytes(example(changes))
                review_saved_income(path, self.source.mapping)
        self.assertFalse(Observation.objects.exists())

    def test_replaced_workbook_cannot_be_confirmed_from_an_older_preview(self):
        batch = create_preview(
            SimpleUploadedFile("example.xlsx", example()),
            self.editor,
            kind="generic",
            source=self.source,
        )
        Path(batch.file.path).write_bytes(example({"B7": 100}))
        with self.assertRaisesRegex(ValidationError, "файл изменился"):
            confirm_batch(batch, self.editor)
        self.assertFalse(Observation.objects.exists())
