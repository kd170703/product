from importlib import import_module
from io import StringIO
from tempfile import TemporaryDirectory

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from monitoring.models import ImportBatch, Indicator, Publication, ReportSnapshot, Source
from monitoring.services.observations import upsert_observation


def permission(codename):
    return Permission.objects.get(content_type__app_label="monitoring", codename=codename)


class SourceAccessTests(TestCase):
    def test_bulk_refresh_only_enqueues_enabled_official_connections_once(self):
        from monitoring.models import LoadRun

        url = reverse("monitoring:refresh_official")
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertFalse(LoadRun.objects.exists())
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(url).status_code, 405)
        for _ in range(2):
            self.assertRedirects(self.client.post(url), reverse("monitoring:sources") + "?tab=logs")
        self.assertCountEqual(
            LoadRun.objects.values_list("source__adapter", flat=True),
            ["cbr_cards", "cbr_deposits", "fns_social"],
        )
        self.assertContains(
            self.client.get(reverse("monitoring:sources") + "?tab=logs"), "data-source-pending"
        )

    def test_bulk_refresh_skips_paused_or_edited_sites(self):
        from monitoring.models import LoadRun

        self.client.force_login(self.editor)
        Source.objects.filter(adapter="cbr_cards").update(hold_reason="Пауза")
        Source.objects.filter(adapter="cbr_deposits").update(url="https://example.org/other.xlsx")
        Source.objects.filter(adapter="fns_social").update(enabled=False)
        self.assertRedirects(
            self.client.post(reverse("monitoring:refresh_official")), reverse("monitoring:sources")
        )
        self.assertFalse(LoadRun.objects.exists())

    @classmethod
    def setUpTestData(cls):
        call_command("bootstrap", stdout=StringIO())
        cls.viewer = get_user_model().objects.create_user("viewer", is_staff=True)
        cls.viewer.groups.add(Group.objects.get(name="Просмотр"))
        cls.editor = get_user_model().objects.create_user("editor", is_staff=True)
        cls.editor.groups.add(Group.objects.get(name="Редактирование"))
        cls.admin = get_user_model().objects.create_user("admin", is_staff=True)
        cls.admin.groups.add(Group.objects.get(name="Администрирование"))

    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=root))
        publication = Publication.objects.create(
            source=Source.objects.create(name="Справочник"),
            file=SimpleUploadedFile("publication.csv", b"raw publication"),
            checksum="abc",
        )
        self.batch = ImportBatch.objects.create(
            file=SimpleUploadedFile("internal.csv", b"raw upload"),
            preview={"observations": [{"indicator_code": "UNPUBLISHED", "value": "3"}]},
        )
        self.report = ReportSnapshot.objects.create(
            title="Отчёт",
            docx_file=SimpleUploadedFile("report.docx", b"docx"),
            xlsx_file=SimpleUploadedFile("report.xlsx", b"xlsx"),
            snapshot={"rows": [{"provenance": {"text": "PRIVATE_NOTE"}}]},
        )
        indicator = Indicator.objects.create(
            code="KNOWN", name="Пример", section="statistics", unit="ед."
        )
        self.observation, _ = upsert_observation(
            {
                "indicator_code": indicator.code,
                "value": "1",
                "unit": indicator.unit,
                "territory": "Москва",
                "period_label": "2025",
                "provenance": {"text": "PRIVATE_NOTE"},
            },
            publication=publication,
        )
        self.card = reverse("monitoring:observation_detail", args=[self.observation.pk])
        self.publication = reverse(
            "monitoring:download", args=["publication", publication.pk, "original"]
        )
        self.original = reverse("monitoring:download", args=["batch", self.batch.pk, "original"])
        self.preview = reverse("monitoring:download", args=["batch", self.batch.pk, "preview"])
        self.detail = reverse("monitoring:import_detail", args=[self.batch.pk])
        self.admin_pages = [
            reverse("admin:monitoring_importbatch_change", args=[self.batch.pk]),
            reverse("admin:monitoring_publication_change", args=[publication.pk]),
        ]

    def assert_file(self, url, expected):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        self.assertEqual(b"".join(response.streaming_content), expected)

    def test_viewer_can_download_reports_but_not_raw_files_or_preview(self):
        self.client.force_login(self.viewer)
        reports = self.client.get(reverse("monitoring:reports"))
        for fmt in ["docx", "xlsx"]:
            url = reverse("monitoring:download", args=["report", self.report.pk, fmt])
            self.assertContains(reports, url)
            self.assert_file(url, fmt.encode())
        for url in [self.publication, self.original, self.preview, self.detail, *self.admin_pages]:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        history = self.client.get(reverse("monitoring:imports"))
        self.assertContains(history, "История импортов")
        self.assertNotContains(history, "internal.csv")
        self.assertNotContains(history, self.detail)
        self.assertNotContains(history, "UNPUBLISHED")
        card = self.client.get(self.card)
        self.assertNotContains(card, self.publication)
        self.assertNotContains(card, "PRIVATE_NOTE")
        for model, pk in [
            ("observationversion", self.observation.current_version_id),
            ("reportsnapshot", self.report.pk),
        ]:
            url = reverse(f"admin:monitoring_{model}_change", args=[pk])
            self.assertNotContains(self.client.get(url), "PRIVATE_NOTE")

    def test_default_editor_and_admin_can_read_sources_and_upload(self):
        for user in [self.editor, self.admin]:
            with self.subTest(user=user):
                self.client.force_login(user)
                self.assert_file(self.original, b"raw upload")
                self.assert_file(self.publication, b"raw publication")
                self.assertContains(self.client.get(self.card), self.publication, count=2)
                self.assertContains(self.client.get(self.preview), "UNPUBLISHED")
                self.assertContains(self.client.get(self.detail), "UNPUBLISHED")
                self.assertContains(self.client.get(reverse("monitoring:imports")), self.detail)
                for url in self.admin_pages:
                    self.assertEqual(self.client.get(url).status_code, 200, url)
                response = self.client.post(
                    reverse("monitoring:imports"),
                    {"kind": "generic", "file": SimpleUploadedFile("file.json", b"[]")},
                )
                batch = ImportBatch.objects.get(created_by=user)
                self.assertRedirects(response, reverse("monitoring:import_detail", args=[batch.pk]))

    def test_source_permission_requires_workspace_access_and_does_not_grant_editing(self):
        user = get_user_model().objects.create_user("custom")
        user.user_permissions.add(permission("download_source_files"))
        self.client.force_login(user)
        self.assertEqual(self.client.get(self.original).status_code, 403)
        self.assertEqual(self.client.get(self.detail).status_code, 403)
        user.user_permissions.add(permission("view_observation"))
        self.assert_file(self.original, b"raw upload")
        self.assertContains(self.client.get(self.detail), self.preview)
        self.assertEqual(self.client.post(self.detail, {"action": "confirm"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("monitoring:imports")).status_code, 403)

    def test_editor_with_source_permission_revoked_cannot_start_or_confirm_import(self):
        group = Group.objects.get(name="Редактирование")
        group.permissions.remove(permission("download_source_files"))
        call_command("bootstrap", stdout=StringIO())
        self.client.force_login(self.editor)
        for name in ["imports", "gpt"]:
            url = reverse("monitoring:" + name)
            self.assertNotContains(self.client.get(url), 'enctype="multipart/form-data"')
            self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(self.client.post(self.detail, {"action": "confirm"}).status_code, 403)
        self.assertEqual(self.client.get(self.preview).status_code, 403)


class SourcePermissionMigrationTests(TestCase):
    def test_upgrade_preserves_existing_grants_and_skips_custom_roles(self):
        role = Group.objects.create(name="Редактирование")
        admin = Group.objects.create(name="Администрирование")
        custom = Group.objects.create(name="Своя группа")
        for group in [role, admin, custom]:
            group.permissions.add(permission("view_observation"), permission("add_observation"))
        extra = permission("change_methodology")
        role.permissions.add(extra)
        permission("download_source_files").delete()
        migration = import_module("monitoring.migrations.0007_source_file_permissions")
        migration.grant_source_access(apps, connection.schema_editor())
        access = permission("download_source_files")
        self.assertIn(access, role.permissions.all())
        self.assertIn(access, admin.permissions.all())
        self.assertIn(extra, role.permissions.all())
        self.assertNotIn(access, custom.permissions.all())

        role.permissions.clear()
        migration.grant_source_access(apps, connection.schema_editor())
        self.assertFalse(role.permissions.exists())
