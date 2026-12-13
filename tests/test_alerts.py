"""No Docker daemon, real mailers or credentials are used by these checks."""

import json
import os
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from email import message_from_bytes, policy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from monitoring.models import LoadRun, Source
from scripts import check_alerts


class FailedLoadsTests(TestCase):
    def failed_ids(self):
        output = StringIO()
        call_command("failed_loads", stdout=output)
        return json.loads(output.getvalue())

    def test_only_the_last_completed_job_per_enabled_source_counts(self):
        source = Source.objects.create(name="Синтетический источник", enabled=True)
        other = Source.objects.create(name="Другой источник", enabled=True)
        off = Source.objects.create(name="Отключённый источник", enabled=False)
        manual = Source.objects.create(name="По запросу", enabled=True, frequency="manual")
        LoadRun.objects.create(source=manual, status="error")
        LoadRun.objects.create(source=source, status="error", log="Данные из журнала")
        LoadRun.objects.create(source=off, status="error")
        LoadRun.objects.create(source=other, status="retry")
        retry = LoadRun.objects.create(source=source, status="retry")
        self.assertEqual(self.failed_ids(), [source.pk])
        retry.status = "success"
        retry.save()
        self.assertEqual(self.failed_ids(), [])


class AlertScriptTests(SimpleTestCase):
    def setUp(self):
        self.rows = [
            {"Service": service, "State": "running", "Health": "healthy"}
            for service in ("db", "web", "worker", "backup")
        ]
        self.compose = self.enterContext(patch.object(check_alerts, "compose"))
        self.run = self.enterContext(patch.object(check_alerts.subprocess, "run"))
        temporary = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(check_alerts, "ROOT", Path(temporary)))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def test_default_is_read_only_and_ignores_sensitive_data(self):
        self.rows[-1].update(Health="unhealthy", Command="private")
        self.rows.pop(2)
        self.compose.side_effect = ["\n".join(map(json.dumps, self.rows)), "[42]"]
        self.assertEqual(check_alerts.main([]), 1)
        for text in ("backup", "worker", "42"):
            self.assertIn(text, self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        self.assertFalse((check_alerts.ROOT / "work").exists())
        self.run.assert_not_called()

    def test_failed_checks_are_not_mistaken_for_recovery(self):
        self.compose.side_effect = [
            subprocess.TimeoutExpired("private", 30),
            json.dumps(self.rows),
            '["private"]',
        ]
        self.assertEqual(check_alerts.main([]), 1)
        self.assertEqual(check_alerts.main([]), 1)
        self.assertNotIn("private", self.output.getvalue() + self.errors.getvalue())

    def test_refuse_additional_recipients_before_any_checks(self):
        for separator in (", ", "\nBcc: "):
            with self.assertRaises(SystemExit) as error:
                check_alerts.main(["--mail", f"ops@example.org{separator}extra@example.org"])
            self.assertEqual(error.exception.code, 2)
        self.compose.assert_not_called()
        self.run.assert_not_called()
        self.assertNotIn("example.org", self.errors.getvalue())

    @skipUnless(os.name == "posix", "Host mail notifications use flock on Linux")
    def test_retry_after_mailer_failure_then_suppress_duplicates_and_send_recovery(self):
        self.compose.side_effect = [
            item
            for ids in ([], [3], [3], [3], [3, 5], [], [])
            for item in (json.dumps(self.rows), json.dumps(ids))
        ]
        self.run.side_effect = [OSError("private"), None, None, None]
        args = ["--mail", "ops@example.org"]
        self.assertEqual([check_alerts.main(args) for _ in range(7)], [0, 2, 1, 1, 1, 0, 0])
        self.assertEqual(self.run.call_count, 4)
        messages = [
            message_from_bytes(call.kwargs["input"], policy=policy.default)
            for call in self.run.call_args_list
        ]
        self.assertEqual(messages[1]["To"], "ops@example.org")
        self.assertIn("№ 3", messages[1].get_content())
        self.assertIn("№ 3, 5", messages[2].get_content())
        self.assertIn("снова проходят", messages[3].get_content())
        self.assertNotIn("private", self.output.getvalue() + self.errors.getvalue())
