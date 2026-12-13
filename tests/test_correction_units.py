from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from docx import Document
from openpyxl import load_workbook

from monitoring.models import Formula, Indicator, Methodology, ReportSnapshot
from monitoring.services.calculations import recompute_formulas
from monitoring.services.exports import build_snapshot, render_docx, render_xlsx
from monitoring.services.observations import (
    apply_correction,
    resolve_correction,
    upsert_observation,
)
from monitoring.services.selectors import filtered_observations, weighted_accuracy


class CorrectionUnitTests(TestCase):
    def setUp(self):
        self.editor = get_user_model().objects.create_superuser(username="reviewer")
        self.client.force_login(self.editor)
        Indicator.objects.create(code="BUDGET", name="Бюджет", section="statistics")
        self.record = {
            "indicator_code": "BUDGET",
            "territory": "Город",
            "period_label": "I квартал 2026",
            "period_start": "2026-01-01",
            "period_end": "2026-03-31",
            "period_kind": "flow",
            "unit": "тыс. руб.",
            "value": "970",
        }
        self.old, _ = upsert_observation(self.record)
        self.correction = apply_correction(self.old, "980", "value", "Уточнение", self.editor)
        self.url = reverse("monitoring:observation_detail", args=[self.old.pk])

    def change_unit(self):
        current, created = upsert_observation(dict(self.record, value="0.97", unit="млн руб."))
        self.assertTrue(created)
        self.assertEqual(current.pk, self.old.pk)
        return current

    def test_conflict_in_registry_charts_comparison_and_files(self):
        filters = {"period_mode": "all"}
        snapshot = build_snapshot(filtered_observations(filters), filters)
        report = ReportSnapshot.objects.create(title="Прежний", filters=filters, snapshot=snapshot)
        self.change_unit()
        rows = filtered_observations({"quality": "conflict"})
        (row,) = rows
        self.assertTrue(row["unit_conflict"])
        self.assertEqual(row["value_display"], "Сверьте единицы")
        self.assertIsNone(row["value"])
        self.assertEqual(Decimal(row["original_value"]), Decimal("0.97"))
        self.assertEqual(self.client.get("/charts/data/").json()["charts"], [])
        reports = reverse("monitoring:reports")
        self.assertContains(
            self.client.get(reports, {"quality": "conflict"}), "Перейти к расхождению"
        )
        response = self.client.get(reports, dict(filters, compare="1"))
        self.assertContains(response, "980 тыс. руб. → Сверьте единицы")
        self.assertNotContains(response, "980 млн")
        report.refresh_from_db()
        self.assertEqual(report.snapshot, snapshot)
        book = load_workbook(BytesIO(render_xlsx(rows)))
        summary = book["Сводка"]
        self.assertEqual(summary["F6"].value, "Сверьте единицы")
        self.assertEqual(sum(row[3].value for row in summary[7:11]), 0)
        self.assertEqual(sum(row[5].value for row in summary[7:11]), 1)
        sheet = book["Наблюдения"]
        self.assertIsNone(sheet["F2"].value)
        self.assertEqual(sheet["G2"].value, "Сверьте единицы")
        document = Document(BytesIO(render_docx(rows)))
        text = " ".join(cell.text for t in document.tables for r in t.rows for cell in r.cells)
        self.assertIn("Сверьте единицы", text)
        self.assertNotIn("980 млн", text)

    def test_only_new_correction_or_current_source_allowed(self):
        current = self.change_unit()
        page = self.client.get(self.url)
        self.assertContains(page, "Ждёт сверки")
        self.assertNotContains(page, 'value="correction"')
        with self.assertRaisesMessage(ValidationError, "Единица измерения изменилась"):
            resolve_correction(self.correction, "correction", "Оставить", self.editor)
        data = {
            "action": "correct",
            "data_state": "value",
            "value": "0.98",
            "reason": "Пересчитано",
        }
        response = self.client.post(
            self.url, dict(data, source_version=self.old.current_version_id)
        )
        self.assertContains(response, "Источник обновился")
        self.assertEqual(self.old.corrections.count(), 1)
        response = self.client.post(self.url, dict(data, source_version=current.current_version_id))
        self.assertRedirects(response, self.url)
        self.correction.refresh_from_db()
        self.assertFalse(self.correction.active)
        self.assertEqual(self.correction.based_on.unit, "тыс. руб.")
        (row,) = filtered_observations({})
        self.assertEqual((row["value_display"], row["unit"]), ("0,98", "млн руб."))
        self.assertFalse(row["unit_conflict"])
        self.assertNotContains(
            self.client.get(reverse("monitoring:reports")), "Перейти к расхождению"
        )

    def test_source_resolution_unblocks_dependent_formula(self):
        current = self.change_unit()
        total = Indicator.objects.create(
            code="TOTAL", name="Итого", section="statistics", unit="млн руб."
        )
        method = Methodology.objects.create(code="total", name="Итог", approved=True)
        Formula.objects.create(
            indicator=total,
            methodology=method,
            expression={"operation": "sum", "components": ["BUDGET"]},
        )
        recompute_formulas({"BUDGET"})
        self.assertIsNone(total.observations.get().current_version.value)
        response = self.client.post(
            self.url,
            {
                "action": "resolve",
                "choice": "source",
                "reason": "Сверено",
                "source_version": current.current_version_id,
            },
        )
        self.assertRedirects(response, self.url)
        self.assertEqual(total.observations.get().current_version.value, Decimal("0.97"))
        self.assertFalse(filtered_observations({"quality": "conflict"}))

    def test_no_partial_accuracy_when_conflicting_value_is_omitted(self):
        self.change_unit()
        (row,) = filtered_observations({})
        row["section"] = "fintest"
        valid = dict(
            row,
            status="verified",
            correction_conflict=False,
            unit_conflict=False,
            data_state="value",
            value="50",
            numerator="1",
            denominator="2",
        )
        result = weighted_accuracy([row, valid])
        self.assertIsNone(result["value"])
        self.assertIn("расхождения", result["limitation"])
