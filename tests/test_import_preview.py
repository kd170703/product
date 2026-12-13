from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from monitoring.models import ImportBatch, Indicator
from monitoring.services.importer import validate_preview


class ImportPreviewTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(username="preview-editor")
        self.client.force_login(user)
        Indicator.objects.create(code="demo", name="Занятия", section="statistics", unit="шт.")
        self.row = {"period_label": "2025", "territory": "Город", "unit": "шт.", "value": 0}

    def preview(self, row, **fields):
        payload = validate_preview({"observations": [row], **fields})
        batch = ImportBatch.objects.create(kind="generic", preview=payload)
        return self.client.get(reverse("monitoring:import_detail", args=[batch.pk]))

    def test_preview_displays_either_indicator_identifier(self):
        for field in ("indicator_code", "indicator_key"):
            with self.subTest(field=field):
                response = self.preview({**self.row, field: "demo"})
                self.assertContains(response, "Занятия")
                self.assertContains(response, '<div class="cell-meta">demo</div>', html=True)

    def test_missing_identifier_displays_validation_error(self):
        response = self.preview(self.row)
        self.assertContains(response, "Не указан код показателя.")
        self.assertContains(response, "Не сопоставлен")

    def test_issue_can_have_a_key_or_code(self):
        response = self.preview(
            {**self.row, "indicator_key": "demo"},
            issues=[
                {"key": "period", "message": "Сверьте период"},
                {"code": "unit", "message": "Сверьте единицу"},
            ],
        )
        self.assertContains(response, '<span class="code-inline">period</span>', html=True)
        self.assertContains(response, '<span class="code-inline">unit</span>', html=True)
