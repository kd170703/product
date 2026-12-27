from unittest.mock import patch

from bs4 import BeautifulSoup
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from monitoring.models import Indicator, ReportSnapshot, Topic
from monitoring.services.exports import _filters_description, build_snapshot
from monitoring.services.observations import (
    apply_correction,
    upsert_observation,
    resolve_correction,
)
from monitoring.services.selectors import filtered_observations


class ReportSelectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = User.objects.create_superuser("report-editor")
        cls.url = reverse("monitoring:reports")
        Indicator.objects.create(code="survey", section="statistics", name="Данные", unit="шт.")
        cls.row = dict(
            indicator_code="survey",
            territory="Москва",
            unit="шт.",
            period_label="I квартал 2026",
            period_kind="flow",
            period_start="2026-01-01",
            period_end="2026-03-31",
            value=0,
        )
        cls.obs, _ = upsert_observation(cls.row)

    def setUp(self):
        self.client.force_login(self.editor)

    def form(self, **params):
        response = self.client.get(self.url, params)
        html = BeautifulSoup(response.content, "html.parser")
        return {i["name"]: i["value"] for i in html.select(".report-selection form input[name]")}

    def test_warning_and_verified_shortcut_keep_report_scope(self):
        upsert_observation(dict(self.row, group="Группа 2", status="pending", value=8))
        params = dict(period_mode="quarter", period_year=2026, period_quarter=1, territory="Москва")
        response = self.client.get(self.url, params)
        self.assertEqual(
            response.context["report_counts"], dict(total=2, verified=1, pending=1, conflicts=0)
        )
        self.assertContains(response, "Эти строки войдут в оба документа")
        self.assertContains(response, "Только проверенные · 1")
        url = self.url + "?" + response.context["verified_query"]
        verified = self.client.get(url)
        self.assertEqual(verified.context["rows_count"], 1)
        self.assertEqual(verified.context["filters"]["territory"], "Москва")
        self.assertEqual(str(verified.context["filters"]["period_quarter"]), "1")
        self.assertNotContains(verified, "Эти строки войдут")
        unfiltered = self.client.get(self.url + "?" + verified.context["all_statuses_query"])
        self.assertEqual(unfiltered.context["rows_count"], 2)
        self.assertEqual(unfiltered.context["filters"], response.context["filters"])

    @patch("monitoring.services.exports.generate_report")
    def test_stale_report_is_not_published_even_if_count_is_unchanged(self, generate):
        fields = self.form(period_mode="quarter", period_year=2026, period_quarter=1)
        upsert_observation(dict(self.row, value=7))
        stale = self.client.post(self.url, fields)
        self.assertContains(stale, "Состав выборки или версии данных изменились")
        self.assertEqual(stale.context["rows_count"], 1)
        self.assertNotEqual(fields["selection_stamp"], stale.context["selection_stamp"])
        generate.assert_not_called()
        fields["selection_stamp"] = stale.context["selection_stamp"]
        self.assertEqual(self.client.post(self.url, fields).status_code, 302)
        generate.assert_called_once()

    @patch("monitoring.services.exports.generate_report")
    def test_active_correction_or_changed_filters_require_refresh(self, generate):
        fields = self.form()
        self.assertContains(
            self.client.post(self.url, dict(fields, territory="Москва")),
            "Проверьте обновлённые данные",
        )
        apply_correction(self.obs, 1, "value", "Письмо", self.editor)
        self.assertContains(self.client.post(self.url, fields), "Проверьте обновлённые данные")
        generate.assert_not_called()
        current = self.form(quality="verified")
        self.assertEqual(self.client.post(self.url, current).status_code, 302)
        self.assertEqual(generate.call_args.args[0][0]["value_display"], "1")
        self.assertIn("Статус: Проверено", _filters_description({"quality": "verified"}))

    @patch("monitoring.services.exports.generate_report")
    def test_confirmed_correction_is_part_of_preview_state(self, generate):
        correction = apply_correction(self.obs, 4, "value", "Сверка", self.editor)
        upsert_observation(dict(self.row, value=6))
        fields = self.form()
        self.issue()
        resolve_correction(correction, "correction", "Проверено", self.editor)
        self.assertContains(self.client.post(self.url, fields), "Проверьте обновлённые данные")
        self.assertContains(self.client.get(self.url, {"compare": "1"}), "Поправка подтверждена")
        generate.assert_not_called()

    def issue(self):
        filters = {"period_mode": "all"}
        ReportSnapshot.objects.create(
            title="Проверка",
            filters=filters,
            snapshot=build_snapshot(filtered_observations(filters), filters),
        )

    @patch("monitoring.services.exports.generate_report")
    def test_topic_and_indicator_edits_are_visible_even_with_unchanged_values(self, generate):
        self.issue()
        fields = self.form()
        self.obs.indicator.topics.add(Topic.objects.create(name="Новая тема", slug="new"))
        self.assertContains(self.client.post(self.url, fields), "Проверьте обновлённые данные")
        current = self.form()
        Indicator.objects.filter(code="survey").update(name="Новое название")
        self.assertContains(self.client.post(self.url, current), "Проверьте обновлённые данные")
        generate.assert_not_called()
        changes = self.client.get(self.url, {"compare": "1"})
        self.assertContains(changes, "Изменились темы")
        self.assertContains(changes, "Изменился паспорт показателя")
        self.assertEqual(self.client.post(self.url, self.form()).status_code, 302)

    def test_empty_date_filter_never_publishes_all_rows(self):
        invalid = {"period_mode": "date", "start": "", "end": ""}
        for endpoint in [self.url, reverse("monitoring:dashboard")]:
            response = self.client.get(endpoint, invalid)
            self.assertContains(response, "хотя бы одну границу")
        self.assertEqual(self.client.post(self.url, invalid).context["rows_count"], 0)
        self.assertFalse(ReportSnapshot.objects.exists())
        self.assertEqual(
            self.client.get(self.url, dict(invalid, end="2026-06-30")).context["rows_count"], 1
        )
        self.assertEqual(
            self.client.get(self.url, dict(invalid, start="2026-01-01")).context["rows_count"], 1
        )
