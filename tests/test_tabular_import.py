"""Synthetic, local files only. A preview must not silently change a measurement."""

import json
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from monitoring.models import ImportBatch, Indicator, Observation
from monitoring.services.adapters import AdapterError, parse_file
from monitoring.services.importer import create_preview, process_next_import, queue_confirmation


class TableImportTests(TestCase):
    header = ["indicator_code", "period_start", "period_label", "unit", "territory", "value"]
    row = ["123", "2026-01-01", "Январь", "шт.", "Город", "12"]

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=self.root))
        self.editor = get_user_model().objects.create_superuser("table-editor")
        self.client.force_login(self.editor)
        Indicator.objects.create(code="123", name="Количество", unit="шт.", section="statistics")

    def preview(self, content, extension="csv"):
        if isinstance(content, str):
            content = content.encode("utf-8-sig")
        file = SimpleUploadedFile("test." + extension, content)
        batch = create_preview(file, self.editor, kind="generic", enqueue=True)
        self.assertEqual(process_next_import(), batch.pk)
        batch.refresh_from_db()
        return batch, self.client.get(reverse("monitoring:import_detail", args=[batch.pk]))

    def workbook(self, *rows):
        workbook = Workbook()
        file = BytesIO()
        for row in rows:
            workbook.active.append(row)
        workbook.save(file)
        workbook.close()
        return file.getvalue()

    def test_numeric_excel_code_zero_and_native_date_are_preserved(self):
        row = [123, datetime(2026, 1, 1), *self.row[2:-1], 0]
        batch, response = self.preview(self.workbook(self.header, row), "xlsx")
        self.assertContains(response, "Количество")
        self.assertEqual(batch.preview["errors"], [])
        self.assertTrue(queue_confirmation(batch, self.editor))
        process_next_import()
        obs = Observation.objects.get()
        self.assertEqual(obs.period_start.isoformat(), "2026-01-01")
        self.assertEqual(obs.current_version.value, Decimal(0))

    def test_semicolon_csv_accepts_decimal_comma_and_does_not_turn_blank_into_zero(self):
        content = "\n".join(
            [
                ";".join(self.header),
                ";".join(self.row) + ",5",
                "",
                "123;2026-02-01;Февраль;шт.;Город;",
            ]
        )
        batch, response = self.preview(content)
        self.assertContains(response, "12,5")
        self.assertContains(response, "Нет данных")
        self.assertTrue(queue_confirmation(batch, self.editor))
        process_next_import()
        rows = Observation.objects.order_by("period_start").values_list(
            "current_version__value", "current_version__data_state"
        )
        self.assertEqual(list(rows), [(Decimal("12.5"), "value"), (None, "missing")])

    def test_duplicate_columns_are_rejected_in_both_paths(self):
        header = [*self.header, " value "]
        row = [*self.row, 34]
        for extension, content in (
            ("csv", ",".join(header) + "\n" + ",".join(self.row) + ",34"),
            ("xlsx", self.workbook(header, row)),
            ("json", '[{"value":12,"value":34}]'),
        ):
            with self.subTest(extension=extension):
                batch, response = self.preview(content, extension)
                self.assertEqual(batch.status, "error")
                self.assertContains(response, "Повторя")
                self.assertNotContains(response, batch.file.path)
                with self.assertRaisesRegex(AdapterError, "Повторя"):
                    parse_file(batch.file.path, extension, {})
        self.assertFalse(Observation.objects.exists())

    def test_invalid_width_and_empty_sheet_are_actionable(self):
        header = ",".join(self.header)
        row = ",".join(self.row)
        for extension, content, message in (
            ("csv", f"{header}\n{row},20", "столбце без заголовка"),
            ("csv", f"{header}\n123,2026-01-01", "короче заголовка"),
            ("csv", f"{header}\n{row},7", "Строка 2"),
            ("xlsx", self.workbook(), "нет заголовков"),
            ("xlsx", self.workbook([*self.header, ""], [*self.row, 0]), "без заголовка"),
        ):
            with self.subTest(message=message):
                batch, response = self.preview(content, extension)
                self.assertEqual(batch.status, "error")
                self.assertContains(response, message)

    def test_invalid_record_shapes_or_dimensions_block_confirmation_and_still_render(self):
        row = dict(zip(self.header, self.row))
        invalid = [
            None,
            dict(row, publication_date="2025-02-29"),
            dict(row, provenance=["лист"]),
            dict(row, answer="а" * 1501),
            dict(row, group="б" * 301),
            dict(row, issues=1),
            dict(row, period_start="2026-01-01abc"),
            dict(row, indicator_code=["123"]),
            dict(zip(self.header[:-1], self.row)),
        ]
        batch, response = self.preview(json.dumps(invalid), "json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [e["row"] for e in batch.preview["errors"]], list(range(1, len(invalid) + 1))
        )
        self.assertContains(response, "длиннее 1500")
        self.client.post(
            reverse("monitoring:import_detail", args=[batch.pk]), {"action": "confirm"}
        )
        self.assertEqual(ImportBatch.objects.get().status, "preview")
        self.assertFalse(Observation.objects.exists())

    def test_adapter_refuses_lost_mapping_instead_of_reporting_all_values_as_missing(self):
        path = self.root / "source.csv"
        path.write_text("\t".join(self.header) + "\n" + "\t".join(self.row), encoding="utf-8")
        self.assertEqual(parse_file(path, "csv", {})[0]["value"], "12")
        with self.assertRaisesRegex(AdapterError, "fields"):
            parse_file(path, "csv", {"fields": {"value": "wrong_header"}})
