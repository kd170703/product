from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from monitoring.models import DataIssue, ImportBatch, Indicator, LoadRun, ReportSnapshot, Source


class ArchiveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser("archivist")
        source = Source.objects.create(name="Синтетический источник")
        cls.imports = ImportBatch.objects.bulk_create([ImportBatch() for _ in range(61)])
        ReportSnapshot.objects.bulk_create([ReportSnapshot(title=f"Выпуск {i}") for i in range(61)])
        LoadRun.objects.bulk_create(
            [LoadRun(source=source, status="success", log=f"Запуск {i}") for i in range(101)]
        )
        for model in (ImportBatch, ReportSnapshot, LoadRun):
            model.objects.update(created_at=timezone.now())

    def setUp(self):
        self.client.force_login(self.user)

    def test_older_reports_and_imports_are_reachable_in_stable_order(self):
        url = reverse("monitoring:reports")
        first = self.client.get(url, {"q": "test", "compare": "1"})
        self.assertContains(first, "q=test&amp;compare=1&amp;page=4#report-archive")
        self.assertEqual(first.context["reports"][0].title, "Выпуск 60")
        self.assertContains(self.client.get(url, {"page": 4}), "Выпуск 0")
        history = self.client.get(reverse("monitoring:imports"), {"page": 2})
        self.assertContains(history, f"Открыть импорт № {self.imports[0].pk}")
        self.assertEqual(len(history.context["batches"]), 11)

    def test_old_log_and_issue_filters(self):
        url = reverse("monitoring:sources")
        response = self.client.get(url, {"tab": "logs", "page": 3})
        self.assertContains(response, "Запуск 0")
        self.assertContains(response, "tab=logs&amp;page=2#load-log")
        DataIssue.objects.bulk_create(
            [DataIssue(code=str(i), severity="error", description=f"Запись {i}") for i in range(51)]
        )
        DataIssue.objects.create(code="note", severity="info", description="Только справка")
        issues = self.client.get(url, {"tab": "issues", "severity": "error"})
        self.assertContains(issues, "tab=issues&amp;severity=error&amp;page=2#issue-list")
        self.assertNotContains(issues, "Только справка")

    def test_search_indicators_by_name_or_code_beyond_old_limit(self):
        Indicator.objects.bulk_create(
            [
                Indicator(code=f"i{i:04}", name=f"Группа {i:04}", section="statistics")
                for i in range(1001)
            ]
        )
        url = reverse("monitoring:sources")
        for query in ("i1000", "Группа 1000"):
            result = self.client.get(url, {"tab": "indicators", "q": query})
            self.assertContains(result, "Группа 1000")
            self.assertEqual(result.context["indicators"].paginator.count, 1)
        result = self.client.get(url, {"tab": "indicators", "q": "группы-нет"})
        self.assertContains(result, "Совпадений нет")
        self.assertNotContains(result, "Реестр показателей пуст")
        self.assertContains(self.client.get(url, {"tab": "indicators", "page": 21}), "Группа 1000")

    def test_missing_file_returns_404_without_loading_the_snapshot(self):
        report = ReportSnapshot.objects.create(title="Архив", docx_file="reports/missing.docx")
        url = reverse("monitoring:download", args=["report", report.pk, "docx"])
        with (
            TemporaryDirectory() as root,
            self.settings(MEDIA_ROOT=root),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(any('."snapshot"' in query["sql"] for query in queries))
