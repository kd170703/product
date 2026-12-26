from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from monitoring.models import Indicator, Methodology, Source, Topic
from monitoring.services.adapters import PILOT_SOURCES
from monitoring.services.registry_parser import TOPICS
from monitoring.services.reporting_series import (
    CARDS,
    CARDS_PROFILE,
    DEPOSITS_CODE,
    FNS,
    FNS_PROFILE,
)
from monitoring.services.workers import next_due

PILOT_INDICATORS = {
    "cbr_deposits": (
        DEPOSITS_CODE,
        "Объём вкладов физических лиц без учёта счетов эскроу",
        "savings",
    ),
    "cbr_cards": (*CARDS["total"][:2], "money"),
    "rosstat_income": (
        "statistics-bff71aaa4044235797c4",
        "Среднедушевые денежные доходы населения Москвы",
        "budget",
    ),
    "fns_social": (*FNS[:2], "tax"),
}

LEGACY_MAPPINGS = {
    "cbr_cards": {
        "indicator_code": "statistics-11c84a45744e957b8a96",
        "definition_confirmed": False,
        "metric": "",
    },
    "fns_social": {
        "indicator_code": "statistics-8ce8b86021089b039f87",
        "structure_confirmed": False,
        "cells": [],
    },
}

EDITOR_PERMISSIONS = [
    "add_observation",
    "add_indicator",
    "change_indicator",
    "delete_indicator",
    "add_source",
    "change_source",
    "add_importbatch",
    "download_source_files",
    "add_reportsnapshot",
    "add_manualcorrection",
    "add_topic",
    "change_topic",
    "add_topicalias",
    "change_topicalias",
]


class Command(BaseCommand):
    help = "Создать недостающие справочники, роли и пилотные источники."

    def add_arguments(self, parser):
        parser.add_argument(
            "--update-sources",
            action="store_true",
            help="Подключить проверенные ряды вместо исходных незаполненных шаблонов карт и ФНС",
        )
        parser.add_argument(
            "--reset-roles", action="store_true", help="Восстановить стандартные права трёх групп"
        )

    @transaction.atomic
    def handle(self, *args, **options):
        topics = {}
        for order, (slug, name) in enumerate(TOPICS, 1):
            topics[slug], _ = Topic.objects.get_or_create(
                slug=slug,
                defaults={"name": name, "order": order},
            )

        permissions = Permission.objects.filter(content_type__app_label="monitoring")
        viewing = permissions.filter(codename__startswith="view_")
        roles = {
            "Просмотр": viewing,
            "Редактирование": viewing | permissions.filter(codename__in=EDITOR_PERMISSIONS),
            "Администрирование": permissions
            | Permission.objects.filter(content_type__app_label="auth"),
        }
        for name, defaults in roles.items():
            group, created = Group.objects.get_or_create(name=name)
            if options.get("reset_roles"):
                group.permissions.set(defaults)
            elif created:
                group.permissions.add(*defaults)

        for spec in PILOT_SOURCES:
            adapter = spec["adapter"]
            code, name, topic_slug = PILOT_INDICATORS[adapter]
            source = self._ensure_source(
                adapter,
                {
                    **spec,
                    "mapping": {**spec["mapping"], "indicator_code": code},
                    "enabled": True,
                    "frequency": "monthly",
                },
                indicator_code=LEGACY_MAPPINGS.get(adapter, {}).get("indicator_code", code),
            )
            if source is None:
                continue

            series = [(code, name, "")]
            if adapter in LEGACY_MAPPINGS:
                if options["update_sources"]:
                    self._upgrade_default(source, spec)
                expected = CARDS_PROFILE if adapter == "cbr_cards" else FNS_PROFILE
                if source.adapter != adapter or source.mapping.get("profile") != expected:
                    continue
                series = CARDS.values() if adapter == "cbr_cards" else [FNS]
            for series_code, title, definition in series:
                indicator, created = Indicator.objects.get_or_create(
                    code=series_code,
                    defaults={
                        "name": title,
                        "definition": definition,
                        "section": "statistics",
                        "unit": source.unit,
                        "period_kind": "stock" if adapter.startswith("cbr_") else "flow",
                        "source": source,
                    },
                )
                if created:
                    indicator.topics.add(topics[topic_slug])

        self._ensure_source(
            "registry_folder",
            {
                "name": "Согласованная папка · социология и финтест",
                "adapter": "folder",
                "frequency": "monthly",
                "mapping": {"folder": "", "format": "registry"},
                "enabled": False,
            },
        )
        Methodology.objects.get_or_create(
            code="irfk",
            version=1,
            defaults={
                "name": "ИРФК — проект методики",
                "approved": False,
                "description": (
                    "Для полного расчёта требуется согласовать финальную методику, состав компонентов, "
                    "нормирование и веса. Документы с исправлениями не являются утверждением."
                ),
            },
        )
        self.stdout.write(self.style.SUCCESS("Начальная настройка завершена."))

    def _upgrade_default(self, source, spec):
        """Only upgrade untouched, unused templates. Never relabel a historical series."""
        old = {
            **LEGACY_MAPPINGS[spec["adapter"]],
            "unit": spec["unit"],
            "territory": spec["territory"],
        }
        source.refresh_from_db(from_queryset=Source.objects.select_for_update())
        if (
            source.mapping != old
            or source.hold_reason
            or any(
                getattr(source, key) != spec[key]
                for key in ("adapter", "url", "publications_url", "territory", "unit")
            )
            or source.publications.exists()
        ):
            return
        source.mapping = spec["mapping"].copy()
        source.save(update_fields=["mapping"])
        self.stdout.write(f"Подключён проверенный ряд «{source.name}».")

    def _ensure_source(self, key, defaults, *, indicator_code=None):
        source = Source.objects.filter(bootstrap_key=key).first()
        if source is not None:
            return source

        legacy = self._legacy_sources(defaults, indicator_code)
        # A concurrent bootstrap may have assigned the key while we waited for a legacy row.
        source = Source.objects.filter(bootstrap_key=key).first()
        if source is not None:
            return source
        if len(legacy) > 1:
            self.stderr.write(
                self.style.WARNING(
                    f"Для «{defaults['name']}» найдено несколько подходящих источников. "
                    "Начальная настройка пропустила этот источник."
                )
            )
            return None
        if legacy:
            source = legacy[0]
            source.bootstrap_key = key
            source.save(update_fields=["bootstrap_key"])
            return source

        source, created = Source.objects.get_or_create(bootstrap_key=key, defaults=defaults)
        if created and source.enabled and source.frequency != "manual":
            source.next_due = next_due(source)
            source.save(update_fields=["next_due"])
        return source

    def _legacy_sources(self, defaults, indicator_code):
        # Claim only an unassigned row, even if another web process is bootstrapping.
        candidates = (
            Source.objects.select_for_update().filter(bootstrap_key__isnull=True).order_by("pk")
        )
        name_match = Q(name=defaults["name"])
        if indicator_code is None:
            named = list(candidates.filter(name_match)[:2])
            if named:
                return named
            registry_format = Q(mapping__format="registry") | ~Q(mapping__has_key="format")
            return list(candidates.filter(registry_format, adapter="folder")[:2])

        match = name_match | Q(mapping__indicator_code=indicator_code)
        linked_source_id = (
            Indicator.objects.filter(code=indicator_code)
            .values_list("source_id", flat=True)
            .first()
        )
        if linked_source_id is not None:
            linked = candidates.filter(
                match | Q(adapter=defaults["adapter"]), pk=linked_source_id
            ).first()
            if linked is not None:
                return [linked]
        return list(candidates.filter(match)[:2])
