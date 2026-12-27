from unittest.mock import patch

from bs4 import BeautifulSoup
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from monitoring.models import Indicator
from monitoring.services.observations import (
    apply_correction,
    review_observation,
    upsert_observation,
)


class ObservationReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = User.objects.create_superuser("reviewer")
        cls.viewer = User.objects.create_user("reader")
        cls.viewer.user_permissions.add(Permission.objects.get(codename="view_observation"))
        indicator = Indicator.objects.create(
            code="review", section="statistics", name="Доход", unit="₽"
        )
        cls.row = dict(
            indicator_code=indicator.code,
            territory="Москва",
            value=0,
            unit="₽",
            period_start="2026-04-01",
            period_end="2026-06-30",
            period_label="II квартал 2026",
            period_kind="flow",
            status="pending",
        )
        cls.obs, _ = upsert_observation(cls.row)
        cls.url = reverse("monitoring:observation_detail", args=[cls.obs.pk])

    def setUp(self):
        self.client.force_login(self.editor)
        self.data = {
            "action": "review",
            "source_version": str(self.obs.current_version_id),
            "reason": "Сверено с таблицей",
            "correction_id": "",
        }

    def test_editor_can_review_zero_from_detail_just_once(self):
        form = BeautifulSoup(self.client.get(self.url).content, "html.parser").select_one(
            ".source-review form"
        )
        self.assertEqual(
            form.select_one("[name=source_version]")["value"], self.data["source_version"]
        )
        self.assertTrue(form.select_one("textarea[name=reason][required]"))
        self.assertRedirects(self.client.post(self.url, self.data), self.url)
        self.obs.refresh_from_db()
        version = self.obs.current_version
        self.assertEqual(
            (version.status, version.value, version.created_by), ("verified", 0, self.editor)
        )
        self.assertEqual(version.reason, self.data["reason"])
        self.assertNotContains(self.client.get(self.url), "Подтвердить проверку")
        self.assertContains(self.client.post(self.url, self.data), "Источник обновился")
        self.assertEqual(self.obs.versions.count(), 2)

    def test_viewing_does_not_allow_review(self):
        self.client.force_login(self.viewer)
        self.assertNotContains(self.client.get(self.url), "Подтвердить проверку")
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.assertEqual(self.obs.versions.count(), 1)

    def test_reason_and_current_source_version_are_required(self):
        self.assertContains(
            self.client.post(self.url, dict(self.data, reason="  ")), "Укажите обоснование"
        )
        self.assertContains(
            self.client.post(self.url, {"action": "review", "reason": "сверено"}),
            "Источник обновился",
        )
        upsert_observation(dict(self.row, value=7))
        self.assertContains(self.client.post(self.url, self.data), "Источник обновился")
        with self.assertRaisesMessage(ValidationError, "Источник обновился"):
            review_observation(self.obs, "Более старая запись", self.editor)
        self.assertEqual(self.obs.versions.count(), 2)

    def test_parallel_correction_is_not_overwritten_or_resolved_from_old_page(self):
        old = apply_correction(self.obs, 2, "value", "Первая", self.editor)
        current = apply_correction(self.obs, 4, "value", "Следующая", self.editor)
        for action in ("correct", "resolve", "review"):
            data = dict(
                self.data,
                action=action,
                correction_id=old.pk,
                value="7",
                data_state="value",
                choice="source",
            )
            self.assertContains(self.client.post(self.url, data), "Поправка уже изменена")
            self.assertEqual(self.obs.corrections.get(active=True).pk, current.pk)
        self.assertEqual(self.obs.versions.count(), 1)

    def test_conflict_requires_resolution_before_review(self):
        correction = apply_correction(self.obs, 2, "value", "Заметка", self.editor)
        current, _ = upsert_observation(dict(self.row, value=3))
        data = dict(
            self.data, correction_id=correction.pk, source_version=current.current_version_id
        )
        self.assertNotContains(self.client.get(self.url), "Подтвердить проверку")
        self.assertContains(self.client.post(self.url, data), "Сначала разрешите расхождение")
        self.assertEqual(self.obs.versions.count(), 2)

    def test_dependent_computation_and_review_are_atomic(self):
        with patch(
            "monitoring.observation_actions.recompute_formulas",
            side_effect=ValidationError("Сбой расчёта"),
        ):
            self.assertContains(self.client.post(self.url, self.data), "Сбой расчёта")
        self.assertEqual(self.obs.versions.count(), 1)
