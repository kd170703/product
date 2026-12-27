from tempfile import TemporaryDirectory
from urllib.parse import parse_qs

from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from docx import Document
from openpyxl import load_workbook

from monitoring.models import Indicator, ReportSnapshot
from monitoring.services.observations import upsert_observation


class RespondentGroupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = get_user_model().objects.create_superuser(username="group-editor")
        indicator = Indicator.objects.create(
            code="QUIZ-GROUP", name="Какой ответ верный?", section="fintest", unit="%"
        )
        cls.record = {
            "indicator_code": indicator.code,
            "unit": "%",
            "period_label": "I квартал 2026",
            "period_kind": "flow",
            "period_start": "2026-01-01",
            "period_end": "2026-03-31",
            "territory": "Москва",
            "denominator": 10,
            "numerator": 8,
            "value": "80",
        }
        cls.chosen, _ = upsert_observation(dict(cls.record, group="Возраст 25+"))
        cls.other, _ = upsert_observation(
            dict(cls.record, group="Возраст 18–24", numerator=6, value="60")
        )
        cls.url = reverse("monitoring:section", args=["fintest"])
        cls.params = {"group": cls.chosen.group, "period_mode": "year", "period_year": "2026"}

    def setUp(self):
        self.client.force_login(self.editor)

    def test_all_groups_and_empty_choice_include_ungrouped_rows(self):
        upsert_observation(self.record)
        for query in ({}, {"group": ""}):
            response = self.client.get(self.url, query)
            self.assertEqual(response.context["total_count"], 3)
            self.assertContains(response, "выберите одну группу респондентов")
            self.assertNotIn("group", response.context["filters"])
            page = BeautifulSoup(response.content, "html.parser")
            options = page.select('select[name="group"] option')
            self.assertCountEqual(
                [o["value"] for o in options], ["", self.chosen.group, self.other.group]
            )
            captions = [p.get_text(" ", strip=True) for p in page.select(".chart-context")]
            for group in (self.chosen.group, self.other.group):
                self.assertTrue(any(f"Группа: {group}" in caption for caption in captions))

    def test_filtered_accuracy_status_links_and_chart_selection(self):
        response = self.client.get(self.url, self.params)
        self.assertEqual(response.context["accuracy"]["display"], "80")
        self.assertEqual([row["id"] for row in response.context["rows"]], [self.chosen.pk])
        self.assertEqual(response.context["total_count"], 1)
        self.assertEqual(response.context["charts"][0]["group"], self.chosen.group)
        page = BeautifulSoup(response.content, "html.parser")
        selected = page.select_one(
            '.dashboard-filter-details[open] select[name="group"] option[selected]'
        )
        self.assertEqual(selected["value"], self.chosen.group)
        self.assertIn(self.chosen.group, page.select_one(".chart-container")["aria-label"])
        for field in ("report_query", "pagination_query", "chart_pagination_query"):
            self.assertEqual(parse_qs(response.context[field])["group"], [self.chosen.group])
        for item in response.context["quality_choices"]:
            self.assertEqual(parse_qs(item["query"])["group"], [self.chosen.group])
        chart_url = reverse("monitoring:chart_data")
        params = dict(self.params, section="fintest", quality="verified")
        selection = self.client.post(
            chart_url,
            {"ids": [self.chosen.pk, self.other.pk]},
            content_type="application/json",
            query_params=params,
        )
        self.assertEqual(selection.json(), self.client.get(chart_url, params).json())
        self.assertEqual(selection.json()["charts"][0]["observation_ids"], [self.chosen.pk])

    def test_stale_filter_does_not_expand_selection_or_imply_missing_publications(self):
        Indicator.objects.update(quarterly_expected=True)
        filters = {
            "group": "Возраст 65+",
            "period_mode": "quarter",
            "period_year": "2026",
            "period_quarter": "1",
        }
        response = self.client.get(self.url, filters)
        self.assertEqual(response.context["total_count"], 0)
        self.assertFalse(response.context["awaiting"])
        self.assertContains(
            response, '<option value="Возраст 65+" selected>Возраст 65+</option>', html=True
        )

    def test_report_exports_and_comparison_use_the_same_group(self):
        url = reverse("monitoring:reports")
        report_query = self.client.get(self.url, self.params).context["report_query"]
        report = self.client.get(f"{url}?{report_query}")
        self.assertEqual(report.context["rows_count"], 1)
        form = BeautifulSoup(report.content, "html.parser").select_one(".report-selection form")
        fields = {i["name"]: i["value"] for i in form.select("input")}
        self.assertEqual(fields["group"], self.chosen.group)
        with TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root):
            self.assertRedirects(self.client.post(url, fields), url)
            snapshot = ReportSnapshot.objects.get()
            self.assertEqual(snapshot.filters["group"], self.chosen.group)
            self.assertEqual([r["id"] for r in snapshot.snapshot["rows"]], [self.chosen.pk])
            label = f"Группа респондентов: {self.chosen.group}"
            doc = Document(snapshot.docx_file.path)
            self.assertTrue(any(label in paragraph.text for paragraph in doc.paragraphs))
            book = load_workbook(snapshot.xlsx_file.path)
            self.assertIn(label, book["Сводка"]["B2"].value)
            self.assertEqual(book["Наблюдения"].max_row, 2)
            self.assertEqual(book["Наблюдения"]["N2"].value, self.chosen.group)
            book.close()
        self.assertIsNone(
            self.client.get(url, dict(snapshot.filters, group=self.other.group)).context["previous"]
        )
        self.assertIsNone(
            self.client.get(url, dict(snapshot.filters, group="")).context["previous"]
        )
        comparison = self.client.get(f"{url}?{report_query}").context["comparison_query"]
        self.assertEqual(parse_qs(comparison)["group"], [self.chosen.group])
        upsert_observation(dict(self.record, group=self.other.group, numerator=7, value="70"))
        self.assertContains(self.client.get(f"{url}?{comparison}"), "не изменились")
