from datetime import datetime, timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from monitoring.models import LoadRun, Source
from monitoring.services.workers import claim_run, enqueue_source, execute_run, schedule_due


class SourceSchedulingTests(TestCase):
    now = datetime(2026, 1, 4, 8, tzinfo=timezone.utc)
    scheduled = datetime(2026, 1, 5, 6, tzinfo=timezone.utc)

    @classmethod
    def setUpTestData(cls):
        cls.editor = get_user_model().objects.create_user("schedule-editor")
        cls.editor.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="monitoring",
                codename__in=["view_observation", "add_observation", "add_source", "change_source"],
            )
        )
        cls.source = Source.objects.create(
            name="Источник",
            url="https://example.org/data.xlsx",
            enabled=True,
            next_due=cls.scheduled,
            status="error",
            last_checked=cls.now,
            last_error="Ошибка предыдущей проверки",
        )

    def setUp(self):
        self.client.force_login(self.editor)
        self.edit_url = reverse("monitoring:source_update", args=[self.source.pk])
        self.form_data = {
            "name": self.source.name,
            "url": self.source.url,
            "adapter": "xlsx",
            "mapping": "{}",
            "territory": "Москва",
            "frequency": "monthly",
            "schedule_day": "5",
            "schedule_time": "09:00",
            "timezone": "Europe/Moscow",
            "enabled": "on",
        }

    def test_title_edit_keeps_due_date_and_worker_status(self):
        self.assertRedirects(
            self.client.post(self.edit_url, {**self.form_data, "name": "Новое название"}),
            reverse("monitoring:sources"),
            fetch_redirect_response=False,
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.name, "Новое название")
        self.assertEqual(self.source.next_due, self.scheduled)
        self.assertEqual(self.source.status, "error")
        self.assertEqual(self.source.last_checked, self.now)
        self.assertEqual(self.source.last_error, "Ошибка предыдущей проверки")
        self.assertFalse(LoadRun.objects.exists())

    def test_new_and_reenabled_sources_get_next_calendar_slot(self):
        Source.objects.filter(pk=self.source.pk).update(enabled=False, next_due=None)
        with patch("monitoring.services.workers.timezone") as clock:
            clock.now.return_value = self.now
            data = {**self.form_data, "name": "Новый источник"}
            self.assertEqual(
                self.client.post(reverse("monitoring:source_create"), data).status_code, 302
            )
            self.assertEqual(self.client.post(self.edit_url, self.form_data).status_code, 302)
        self.source.refresh_from_db()
        self.assertEqual(self.source.next_due, self.scheduled)
        self.assertEqual(Source.objects.get(name="Новый источник").next_due, self.scheduled)
        self.assertFalse(LoadRun.objects.exists())

    def test_changing_schedule_uses_updated_timezone_and_calendar(self):
        data = {**self.form_data, "schedule_day": "8", "schedule_time": "11:30", "timezone": "UTC"}
        with patch("monitoring.services.workers.timezone") as clock:
            clock.now.return_value = self.now
            self.assertEqual(self.client.post(self.edit_url, data).status_code, 302)
            self.source.refresh_from_db()
            self.assertEqual(
                self.source.next_due, datetime(2026, 1, 8, 11, 30, tzinfo=timezone.utc)
            )

            self.assertEqual(
                self.client.post(self.edit_url, {**data, "frequency": "daily"}).status_code, 302
            )
            self.source.refresh_from_db()
            self.assertEqual(
                self.source.next_due, datetime(2026, 1, 4, 11, 30, tzinfo=timezone.utc)
            )
        self.assertFalse(LoadRun.objects.exists())

    def test_disabling_and_switching_to_manual_clear_due_date(self):
        for change in ({"enabled": ""}, {"frequency": "manual"}):
            with self.subTest(change=change):
                Source.objects.filter(pk=self.source.pk).update(
                    enabled=True,
                    frequency="monthly",
                    next_due=self.scheduled,
                )
                self.assertEqual(
                    self.client.post(self.edit_url, {**self.form_data, **change}).status_code, 302
                )
                self.source.refresh_from_db()
                self.assertIsNone(self.source.next_due)

        self.assertFalse(LoadRun.objects.exists())
        self.assertEqual(
            self.client.post(
                reverse("monitoring:enqueue_source", args=[self.source.pk])
            ).status_code,
            302,
        )
        self.assertEqual(LoadRun.objects.get(source=self.source).trigger, "manual")
        self.source.refresh_from_db()
        self.assertIsNone(self.source.next_due)

    def test_unconfirmed_sources_do_not_schedule_or_claim_approval_from_text(self):
        for adapter, settings in [
            ("cbr_cards", {"definition_confirmed": "false", "metric": "total"}),
            ("cbr_cards", {"definition_confirmed": True, "metric": ""}),
            (
                "fns_social",
                {
                    "structure_confirmed": "true",
                    "cells": [{"value_cell": "B1", "period_start": "2025-01-01"}],
                },
            ),
            ("rosstat_income", {"structure_confirmed": True, "cells": []}),
        ]:
            with self.subTest(adapter=adapter, settings=settings):
                Source.objects.filter(pk=self.source.pk).update(
                    adapter=adapter, mapping=settings, next_due=self.now
                )
                self.assertEqual(schedule_due(self.now), 0)
                self.source.refresh_from_db()
                self.assertEqual(self.source.next_due, self.scheduled)
                response = self.client.get(reverse("monitoring:sources"))
                self.assertContains(response, "Нужна настройка")
                self.assertNotContains(response, "Проверить сейчас")
                self.client.post(reverse("monitoring:enqueue_source", args=[self.source.pk]))
                self.assertFalse(LoadRun.objects.exists())

    def test_confirmed_source_can_be_scheduled_even_with_legacy_hint(self):
        Source.objects.filter(pk=self.source.pk).update(
            adapter="cbr_cards",
            next_due=self.now,
            mapping={
                "metric": "credit",
                "definition_confirmed": True,
                "hold_reason": "Старая подсказка",
            },
        )
        self.assertEqual(schedule_due(self.now), 1)
        response = self.client.get(reverse("monitoring:sources"))
        self.assertContains(response, "Проверить сейчас")
        self.assertNotContains(response, "Старая подсказка")

    def test_explicit_pause_prevents_new_jobs_and_stops_pending_run_before_download(self):
        enqueue_source(self.source)
        run = claim_run()
        _ = run.source  # Cache the old settings before the edit.
        Source.objects.filter(pk=self.source.pk).update(hold_reason="Сверка", next_due=self.now)
        self.assertEqual(schedule_due(self.now), 0)
        with patch("monitoring.services.workers.discover") as discover:
            self.assertEqual(execute_run(run).status, "skipped")
            discover.assert_not_called()
        self.assertIn("Сверка", run.log)
        self.assertIsNone(run.lease_until)
        self.assertIsNotNone(run.finished_at)
        self.assertIsNone(claim_run())
        self.source.refresh_from_db()
        self.assertEqual(self.source.last_checked, self.now)
        self.assertEqual(self.source.last_error, "Ошибка предыдущей проверки")

    def test_schedule_is_checked_again_after_job_creation(self):
        enqueue_source(self.source, trigger="schedule")
        Source.objects.filter(pk=self.source.pk).update(enabled=False)
        with patch("monitoring.services.workers.discover") as discover:
            self.assertEqual(execute_run(claim_run()).status, "skipped")
            discover.assert_not_called()

    def test_scheduling_rolls_back_enqueue_if_saving_due_date_fails(self):
        Source.objects.filter(pk=self.source.pk).update(next_due=self.now)
        with patch.object(Source, "save", side_effect=RuntimeError("schedule write failed")):
            with self.assertRaisesRegex(RuntimeError, "schedule write failed"):
                schedule_due(self.now)
        self.assertFalse(LoadRun.objects.exists())
        self.source.refresh_from_db()
        self.assertEqual(self.source.next_due, self.now)

        self.assertEqual(schedule_due(self.now), 1)
        self.assertEqual(schedule_due(self.now), 0)
        self.assertEqual(LoadRun.objects.get(source=self.source).trigger, "schedule")
        self.source.refresh_from_db()
        self.assertEqual(self.source.next_due, self.scheduled)
