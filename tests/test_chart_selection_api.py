from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse

from monitoring.models import Indicator
from monitoring.services.observations import upsert_observation


class ChartSelectionAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.viewer = User.objects.create_user("chart-selection-viewer")
        cls.viewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="monitoring",
                codename="view_observation",
            )
        )
        cls.unassigned = User.objects.create_user("chart-selection-unassigned")
        primary = Indicator.objects.create(
            code="CHART-A", name="Показатель А", section="statistics"
        )
        secondary = Indicator.objects.create(code="CHART-B", name="Показатель Б", section="fintest")

        def observation(indicator, **changes):
            values = {
                "indicator_code": indicator.code,
                "value": "14",
                "unit": "ед.",
                "territory": "Москва",
                "period_label": "I квартал 2026",
                "period_kind": "flow",
                "period_start": "2026-01-01",
                "period_end": "2026-03-31",
            }
            return upsert_observation({**values, **changes})[0]

        cls.selected = observation(primary)
        cls.outside_section = observation(secondary)
        cls.outside_territory = observation(primary, territory="Санкт-Петербург")
        cls.unselected = observation(
            primary,
            period_label="II квартал 2026",
            period_start="2026-04-01",
            period_end="2026-06-30",
        )

    def setUp(self):
        self.client.force_login(self.viewer)
        self.endpoint = reverse("monitoring:chart_data")

    def test_post_selection_intersects_query_filters_and_legacy_get_matches(self):
        filters = {"section": "statistics", "territory": "Москва"}
        selection = [str(self.selected.pk), self.outside_section.pk, self.outside_territory.pk]
        post = self.client.post(
            self.endpoint,
            {"ids": selection},
            content_type="application/json",
            query_params=filters,
        )
        legacy = self.client.get(self.endpoint, {**filters, "ids": ",".join(map(str, selection))})
        unselected = self.client.get(self.endpoint, filters)
        self.assertEqual(post.status_code, 200)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(post.json(), legacy.json())
        self.assertEqual(post.json()["observations_count"], 1)
        self.assertEqual(post.json()["charts"][0]["observation_ids"], [self.selected.pk])
        self.assertEqual(unselected.json()["observations_count"], 2)

    def test_ten_thousand_ids_fit_in_request_body(self):
        selection = [str(self.selected.pk), *(str(pk) for pk in range(1_000_000, 1_009_999))]
        response = self.client.post(
            self.endpoint, {"ids": selection}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["observations_count"], 1)
        self.assertEqual(response.json()["charts"][0]["observation_ids"], [self.selected.pk])

    def test_explicit_empty_selection_matches_no_observations(self):
        response = self.client.post(self.endpoint, {"ids": []}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["observations_count"], 0)
        self.assertEqual(response.json()["charts"], [])

    def test_invalid_selection_is_rejected_before_observations_are_read(self):
        invalid_ids = [True, 1.5, 0, -1, "1.0", "NaN", 2**63, str(2**63)]
        invalid_payloads = [
            {},
            [],
            {"ids": None},
            {"ids": "1"},
            *({"ids": [pk]} for pk in invalid_ids),
        ]
        with patch("monitoring.ui_views.filtered_observations") as observations:
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    response = self.client.post(
                        self.endpoint, payload, content_type="application/json"
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("error", response.json())
            count_limit = self.client.post(
                self.endpoint, {"ids": [1] * 10_001}, content_type="application/json"
            )
            self.assertEqual(count_limit.status_code, 400)
            self.assertEqual(self.client.get(self.endpoint, {"ids": "foo"}).status_code, 400)
            observations.assert_not_called()

    def test_content_type_json_parsing_and_body_size(self):
        wrong_type = self.client.post(self.endpoint, '{"ids": []}', content_type="text/plain")
        self.assertEqual(wrong_type.status_code, 415)
        malformed = self.client.post(self.endpoint, '{"ids":', content_type="application/json")
        self.assertEqual(malformed.status_code, 400)
        oversized = b'{"ids": []}' + b" " * (512 * 1024)
        response = self.client.post(self.endpoint, oversized, content_type="application/json")
        self.assertEqual(response.status_code, 413)

    def test_post_requires_csrf_and_the_read_permission(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.viewer)
        data = {"ids": [self.selected.pk]}
        self.assertEqual(
            client.post(self.endpoint, data, content_type="application/json").status_code, 403
        )

        client.get(reverse("monitoring:dashboard"))
        headers = {"X-CSRFToken": client.cookies["csrftoken"].value}
        self.assertEqual(
            client.post(
                self.endpoint, data, content_type="application/json", headers=headers
            ).status_code,
            200,
        )
        client.force_login(self.unassigned)
        self.assertEqual(
            client.post(
                self.endpoint, data, content_type="application/json", headers=headers
            ).status_code,
            403,
        )
