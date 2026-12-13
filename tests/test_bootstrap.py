from io import StringIO

from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from monitoring.models import Indicator, Source


class BootstrapTests(TestCase):
    def run_bootstrap(self):
        output = StringIO()
        call_command("bootstrap", stdout=output, stderr=output)
        return output.getvalue()

    def test_existing_role_grants_survive_repeated_bootstrap(self):
        self.run_bootstrap()
        viewer = Group.objects.get(name="Просмотр")
        editor = Group.objects.get(name="Редактирование")
        admin = Group.objects.get(name="Администрирование")
        view_observation = Permission.objects.get(
            content_type__app_label="monitoring", codename="view_observation"
        )
        add_observation = Permission.objects.get(
            content_type__app_label="monitoring", codename="add_observation"
        )
        change_group = Permission.objects.get(
            content_type__app_label="auth", codename="change_group"
        )

        self.assertIn(view_observation, viewer.permissions.all())
        self.assertNotIn(add_observation, viewer.permissions.all())
        self.assertIn(add_observation, editor.permissions.all())
        self.assertIn(change_group, admin.permissions.all())

        viewer.permissions.remove(view_observation)
        viewer.permissions.add(change_group)
        editor.permissions.clear()
        admin.permissions.remove(change_group)
        self.run_bootstrap()

        self.assertNotIn(view_observation, viewer.permissions.all())
        self.assertIn(change_group, viewer.permissions.all())
        self.assertFalse(editor.permissions.exists())
        self.assertNotIn(change_group, admin.permissions.all())

    def test_seeded_sources_keep_edited_names_and_settings(self):
        self.run_bootstrap()
        pilot = Source.objects.get(bootstrap_key="cbr_deposits")
        folder = Source.objects.get(bootstrap_key="registry_folder")
        self.assertIsNotNone(pilot.next_due)
        self.assertIsNone(folder.next_due)

        pilot.name = "Обновлённое название вкладов"
        pilot.adapter = "xlsx"
        pilot.mapping = {"sheet": "Москва"}
        pilot.frequency = "manual"
        pilot.next_due = None
        pilot.save()
        folder.name = "Выгрузки исследований"
        folder.mapping = {"folder": "surveys", "format": "registry"}
        folder.save()
        expected = list(Source.objects.order_by("pk").values())

        self.run_bootstrap()

        self.assertEqual(list(Source.objects.order_by("pk").values()), expected)

    def test_legacy_sources_are_adopted_without_changing_user_configuration(self):
        legacy_due = timezone.now()
        pilot = Source.objects.create(
            name="Вклады Москвы",
            adapter="cbr_deposits",
            mapping={"sheet": "Москва"},
            enabled=True,
            frequency="daily",
            next_due=legacy_due,
        )
        Indicator.objects.create(
            name="Вклады",
            section="statistics",
            code="statistics-1b7998ed9bdc00979be2",
            source=pilot,
        )
        folder = Source.objects.create(
            name="Выгрузки исследований",
            adapter="folder",
            mapping={"folder": "surveys"},
        )

        self.run_bootstrap()
        self.run_bootstrap()

        self.assertEqual(Source.objects.count(), 5)
        pilot.refresh_from_db()
        folder.refresh_from_db()
        self.assertEqual(pilot.bootstrap_key, "cbr_deposits")
        self.assertEqual(pilot.name, "Вклады Москвы")
        self.assertEqual(pilot.mapping, {"sheet": "Москва"})
        self.assertEqual(pilot.frequency, "daily")
        self.assertEqual(pilot.next_due, legacy_due)
        self.assertEqual(folder.bootstrap_key, "registry_folder")
        self.assertEqual(folder.name, "Выгрузки исследований")
        self.assertEqual(folder.mapping, {"folder": "surveys"})
        self.assertIsNone(folder.next_due)

    def test_ambiguous_legacy_folder_keeps_existing_sources_without_a_duplicate(self):
        for folder in ("surveys", "fintest"):
            Source.objects.create(
                name=folder, adapter="folder", mapping={"folder": folder, "format": "registry"}
            )

        output = self.run_bootstrap()

        self.assertIn("найдено несколько подходящих источников", output)
        self.assertEqual(Source.objects.filter(adapter="folder").count(), 2)
        self.assertFalse(Source.objects.filter(bootstrap_key="registry_folder").exists())
