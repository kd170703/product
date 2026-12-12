import logging
import time
from pathlib import Path
from tempfile import gettempdir

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from monitoring.services.workers import worker_tick

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Обработчик импортов и плановых проверок источников."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=int, default=15)

    def handle(self, *args, **options):
        from monitoring.management.commands.cleanup_auth import cleanup_auth_records

        heartbeat = Path(gettempdir()) / "monitoring-worker.ok"
        next_cleanup = 0
        while True:
            try:
                close_old_connections()
                result = worker_tick()
                heartbeat.touch()
                if result.get("run") or result.get("batch"):
                    self.stdout.write(str(result))
                if time.monotonic() >= next_cleanup:
                    cleanup_auth_records()
                    next_cleanup = time.monotonic() + 3600
            except Exception:
                logger.exception("Worker iteration failed")
                if options["once"]:
                    raise
            if options["once"]:
                return
            time.sleep(max(1, min(options["interval"], 60)))
