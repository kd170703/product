import json
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from monitoring.models import (
    DataIssue,
    Formula,
    ImportBatch,
    Indicator,
    LoadRun,
    Methodology,
    Observation,
    Source,
)
from monitoring.services.calculations import recompute_formulas
from monitoring.services.importer import full_preview, process_next_import, validate_preview
from monitoring.services.observations import apply_correction, upsert_observation
from monitoring.services.workers import claim_run


class WorkspaceIntegrityTests(TestCase):
    def setUp(self):
        self.editor = get_user_model().objects.create_superuser(username="reviewer")
        self.client.force_login(self.editor)
        self.indicator = Indicator.objects.create(
            code="SAMPLE", name="Учебный показатель", section="statistics", unit="ед."
        )
        self.row = dict(
            indicator_code="SAMPLE",
            territory="Москва",
            period_label="I квартал 2026",
            period_start="2026-01-01",
            period_end="2026-03-31",
            period_kind="flow",
            unit="ед.",
            value="0",
        )

    def test_import_confirmation_is_queued_paged_and_idempotent(self):
        with TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root):
            rows = [dict(self.row, group=str(i)) for i in range(101)]
            file = SimpleUploadedFile("test.json", json.dumps(rows).encode())
            self.client.post(reverse("monitoring:imports"), {"kind": "generic", "file": file})
            batch = ImportBatch.objects.get()
            url = reverse("monitoring:import_detail", args=[batch.pk])
            self.assertEqual(batch.status, "parsing")
            self.assertContains(self.client.get(url), "data-import-pending")
            self.assertEqual(process_next_import(), batch.pk)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "preview")
            self.assertEqual(batch.pages.count(), 2)
            self.assertNotIn("observations", batch.preview)
            self.assertEqual(len(full_preview(batch)["observations"]), 101)
            response = self.client.get(url, {"page": 2})
            self.assertEqual(response.context["preview_rows"][0]["number"], 101)
            self.assertFalse(Observation.objects.exists())
            for _ in range(2):
                self.client.post(url, {"action": "confirm"})
            self.assertFalse(Observation.objects.exists())
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(process_next_import(), batch.pk)
            self.assertLess(len(queries), 60)
            self.assertIsNone(process_next_import())
            batch.refresh_from_db()
            self.assertEqual(batch.status, "confirmed")
            self.assertEqual(Observation.objects.count(), 101)
            self.assertEqual(batch.confirmed_by, self.editor)

    def test_validation_reads_indicator_catalog_once(self):
        rows = [dict(self.row, group=str(i)) for i in range(60)]
        with self.assertNumQueries(1):
            self.assertEqual(validate_preview({"observations": rows})["errors"], [])

    def test_issue_cannot_be_overwritten(self):
        issue = DataIssue.objects.create(code="test", description="Сверка")
        for reason in ("Исходная причина", "Замена"):
            self.client.post(
                reverse("monitoring:resolve_issue", args=[issue.pk]), {"resolution": reason}
            )
        issue.refresh_from_db()
        self.assertEqual(issue.resolution, "Исходная причина")
        self.assertEqual(issue.resolved_by, self.editor)
        self.assertIsNotNone(issue.resolved_at)

    def test_correction_rolls_back_on_calculation_failure(self):
        obs, _ = upsert_observation(self.row)
        with patch(
            "monitoring.observation_actions.recompute_formulas",
            side_effect=ValidationError("Сбой расчёта"),
        ):
            response = self.client.post(
                reverse("monitoring:observation_detail", args=[obs.pk]),
                {"action": "correct", "reason": "Проверка", "data_state": "value", "value": "4"},
            )
        self.assertContains(response, "Сбой расчёта")
        self.assertFalse(obs.corrections.exists())

    def test_status_matches_across_table_charts_and_report(self):
        obs, _ = upsert_observation(self.row)
        upsert_observation(dict(self.row, group="Б", status="conflict", value="1"))
        upsert_observation(dict(self.row, group="В", value=None, data_state="missing"))
        params = {"period_mode": "quarter", "period_year": "2026", "period_quarter": "1"}
        for quality in ("verified", "conflict", "missing"):
            query = dict(params, quality=quality)
            response = self.client.get(reverse("monitoring:dashboard"), query)
            self.assertContains(response, "Готовность квартала")
            self.assertEqual(response.context["total_count"], 3)
            self.assertEqual(len(response.context["rows"]), 1)
            charts = self.client.get(reverse("monitoring:chart_data"), query)
            self.assertEqual(charts.json()["observations_count"], 1)
            report = self.client.get(reverse("monitoring:reports"), query)
            self.assertEqual(report.context["rows_count"], 1)
        apply_correction(obs, None, "missing", "Ошибка публикации", self.editor)
        report = self.client.get(reverse("monitoring:reports"), dict(params, quality="missing"))
        self.assertEqual(report.context["rows_count"], 2)

    def test_only_explicitly_expected_indicators_are_missing(self):
        self.indicator.quarterly_expected = True
        self.indicator.save()
        Indicator.objects.create(code="OTHER", name="Годовой", section="statistics")
        params = {"period_mode": "quarter", "period_year": "2026", "period_quarter": "1"}
        url = reverse("monitoring:dashboard")
        self.assertEqual(list(self.client.get(url, params).context["awaiting"]), [self.indicator])
        upsert_observation(self.row)
        self.assertFalse(self.client.get(url, params).context["awaiting"])

    def test_missed_lease_records_failure_for_source_and_run(self):
        source = Source.objects.create(name="Синтетический источник")
        run = LoadRun.objects.create(
            source=source, status="running", attempts=3, lease_until=timezone.now() - timedelta(1)
        )
        self.assertIsNone(claim_run())
        source.refresh_from_db()
        run.refresh_from_db()
        self.assertIsNotNone(run.finished_at)
        self.assertIsNone(run.lease_until)
        self.assertEqual(source.status, "error")

    def test_calculations_keep_unsanitized_groups_and_undated_periods(self):
        target = Indicator.objects.create(code="OUT", name="Итого", section="irfk", unit="ед.")
        method = Methodology.objects.create(code="test", name="Сумма", version=1, approved=True)
        Formula.objects.create(
            indicator=target,
            methodology=method,
            expression={"operation": "sum", "components": ["SAMPLE"]},
        )
        for group in ("А", "А требует проверки"):
            for label in ("Волна 1", "Волна 2"):
                upsert_observation(
                    dict(
                        self.row,
                        group=group,
                        period_label=label,
                        period_start=None,
                        period_end=None,
                    )
                )
        self.assertEqual(recompute_formulas({"other"})["versions_created"], 0)
        self.assertEqual(recompute_formulas({"SAMPLE"})["versions_created"], 4)
        self.assertEqual(
            target.observations.filter(current_version__data_state="missing").count(), 4
        )
        self.assertEqual(
            target.observations.order_by().values("group", "period_label").distinct().count(), 4
        )

    def test_compare_report_only_on_request_and_only_with_same_filters(self):
        from monitoring.models import ReportSnapshot
        from monitoring.services.exports import build_snapshot
        from monitoring.services.selectors import filtered_observations

        obs, _ = upsert_observation(self.row)
        upsert_observation(dict(self.row, group="Б"))
        upsert_observation(dict(self.row, group="В"))
        params = {"period_mode": "year", "period_year": "2026", "quality": "verified"}
        snapshot = build_snapshot(filtered_observations(params), params)
        report = ReportSnapshot.objects.create(title="Первый", filters=params, snapshot=snapshot)
        url = reverse("monitoring:reports")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertContains(response, f"Сравнить с версией № {report.pk}")
        self.assertFalse(any('"monitoring_reportsnapshot"."snapshot"' in q["sql"] for q in queries))
        self.assertNotContains(self.client.get(url), "Сравнить с версией")
        query = dict(params, compare="1")
        self.assertContains(self.client.get(url, query), "не изменились")
        apply_correction(obs, "12", "value", "Уточнение", self.editor)
        method = Methodology.objects.create(code="method", version=1, name="Формула")
        upsert_observation(dict(self.row, group="Б", methodology_id=method.pk, value="2"))
        upsert_observation(dict(self.row, group="В", status="conflict", value="3"))
        upsert_observation(dict(self.row, group="Г"))
        response = self.client.get(url, query)
        self.assertEqual(response.context["changes"].paginator.count, 4)
        for label in (
            "Ручная правка",
            "0 ед. → 12 ед.",
            "Изменилась методика",
            "Добавлено в выборку",
            "Выбыло из выборки",
        ):
            self.assertContains(response, label)
        report.refresh_from_db()
        self.assertEqual(report.snapshot, snapshot)

    def test_batch_formula_chain_uses_persisted_inputs(self):
        from monitoring.services.observations import write_observations

        method = Methodology.objects.create(
            code="chain", version=1, name="Умножение", approved=True
        )
        for code, component in (("OUTPUT", "INTERMEDIATE"), ("INTERMEDIATE", "SAMPLE")):
            target = Indicator.objects.create(code=code, name=code, section="irfk", unit="ед.")
            Formula.objects.create(
                indicator=target,
                methodology=method,
                expression={"operation": "sum", "components": [component], "multiplier": "2"},
            )
        rows = [dict(self.row, group=str(i), value="3") for i in range(75)]
        write_observations(rows, {"SAMPLE": self.indicator})
        with CaptureQueriesContext(connection) as queries:
            result = recompute_formulas({"SAMPLE"})
        self.assertEqual(result["versions_created"], 150)
        self.assertLess(len(queries), 45)
        self.assertEqual(
            Observation.objects.filter(indicator__code="OUTPUT", current_version__value=12).count(),
            75,
        )
        self.assertEqual(recompute_formulas({"SAMPLE"})["versions_created"], 0)
