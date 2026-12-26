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
        self.run_loop(once=options["once"], interval=options["interval"])

    def run_loop(self, *, once=False, interval=15, stop=None):
        """A local desktop session can drain the worker before stopping its database."""
        from monitoring.management.commands.cleanup_auth import cleanup_auth_records

        heartbeat = Path(gettempdir()) / "monitoring-worker.ok"
        next_cleanup = 0
        interval = max(1, min(interval, 60))
        while stop is None or not stop.is_set():
            try:
                close_old_connections()
                result = worker_tick()
                if stop is None:
                    heartbeat.touch()
                if stop is None and (result.get("run") or result.get("batch")):
                    self.stdout.write(str(result))
                if time.monotonic() >= next_cleanup:
                    cleanup_auth_records()
                    next_cleanup = time.monotonic() + 3600
            except Exception:
                logger.exception("Worker iteration failed")
                if once:
                    raise
            if once:
                return
            if stop is None:
                time.sleep(interval)
            else:
                stop.wait(interval)
