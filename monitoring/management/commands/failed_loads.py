"""Report only source IDs to the optional host-side alert script."""

import json

from django.core.management.base import BaseCommand

from monitoring.models import LoadRun


class Command(BaseCommand):
    help = "Номера источников с активным расписанием, чья последняя загрузка завершилась ошибкой."

    def handle(self, *args, **options):
        # Keep an existing incident open during retries. Only a terminal run replaces it.
        latest = (
            LoadRun.objects.filter(source__enabled=True, status__in=["success", "error"])
            .exclude(source__frequency="manual")
            .order_by("source_id", "-created_at", "-pk")
            .distinct("source_id")
            .values_list("source_id", "status")
        )
        return json.dumps([pk for pk, status in latest if status == "error"])
