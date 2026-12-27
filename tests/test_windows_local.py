"""Platform-independent guards for the Windows launcher and the portable archive."""

import os
import stat
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts import desktop_backup, windows_local


class DesktopTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.source = self.root / "my backup.zip"

    def write_zip(self, entries):
        with zipfile.ZipFile(self.source, "x") as archive:
            for label, content in entries:
                archive.writestr(label, content)

    def test_roundtrip_documents_and_no_overwriting(self):
        documents = [
            ("database.dump", b"PGDMP"),
            ("media/reports/2026/12/Квартал 1.docx", b"test"),
        ]
        self.write_zip(documents)
        desktop_backup.extract_backup(self.source, self.stage)
        for label, content in documents:
            self.assertEqual((self.stage / label).read_bytes(), content)
        with self.assertRaises(FileExistsError):
            desktop_backup.extract_backup(self.source, self.stage)

    def test_refuses_to_replace_any_previous_installation(self):
        for label in ("owner.key", "database.key", "django.key", "pgdata", "media"):
            with self.subTest(label=label), patch("builtins.input") as prompt:
                previous = self.stage / label
                previous.write_bytes(b"saved")
                with self.assertRaisesRegex(RuntimeError, "Ничего не заменено"):
                    windows_local.restore(self.stage, None)
                prompt.assert_not_called()
                self.assertEqual(previous.read_bytes(), b"saved")
                previous.unlink()

    def test_unexpected_and_unsafe_entries_are_rejected_before_extraction(self):
        link = zipfile.ZipInfo("media/pointer")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for label in (
            "owner.key",
            "pgdata/PG_VERSION",
            "/media/x",
            "media/../../x",
            "media/a\\..\\x",
            "media/C:/x",
            "media/doc.docx:other",
            "media/folder./x",
            "media/NUL.txt",
            "media/A.txt",
            link,
        ):
            with self.subTest(label=label):
                self.write_zip([("database.dump", b"db"), ("media/a.txt", b"a"), (label, b"b")])
                with self.assertRaises(RuntimeError):
                    desktop_backup.extract_backup(self.source, self.stage)
                self.assertEqual(list(self.stage.iterdir()), [])
                self.source.unlink()

    def test_empty_or_missing_dump(self):
        for entries in [[("media/document", b"saved")], [("database.dump", b"")]]:
            self.write_zip(entries)
            with self.assertRaisesRegex(RuntimeError, "копии базы"):
                desktop_backup.extract_backup(self.source, self.stage)
            self.source.unlink()

    def test_incomplete_documents_fail_validation(self):
        conn = Mock()
        conn.execute.return_value = [("",), ("reports/doc.xlsx",)]
        media = self.stage / "media"
        with self.assertRaisesRegex(RuntimeError, "doc.xlsx"):
            desktop_backup.check_files(conn, media)
        (media / "reports").mkdir(parents=True)
        (media / "reports/doc.xlsx").write_bytes(b"test")
        desktop_backup.check_files(conn, media)
        conn.execute.return_value = [("../database.key",)]
        with self.assertRaises(RuntimeError):
            desktop_backup.check_files(conn, media)

    def test_launcher_isolates_settings_and_keeps_keys(self):
        env = {
            "POSTGRES_HOST": "db.example",
            "PGSERVICE": "server",
            "DJANGO_DEBUG": "1",
            "OPENAI_ENABLED": "1",
            "OPENAI_API_KEY": "example",
        }
        data = self.stage / "pgdata"
        with patch.dict(os.environ, env, clear=True):
            windows_local.configure(self.stage, data)
            self.assertEqual(os.environ["POSTGRES_HOST"], "127.0.0.1")
            self.assertEqual(os.environ["OPENAI_ENABLED"], "0")
            self.assertNotIn("OPENAI_API_KEY", os.environ)
            self.assertNotIn("PGSERVICE", os.environ)
            self.assertEqual(os.environ["DJANGO_DEBUG"], "0")
            keys = {path: path.read_bytes() for path in self.stage.glob("*.key")}
            self.assertEqual(len(set(keys.values())), 3)
            data.mkdir()
            (data / "PG_VERSION").write_text("16")
            windows_local.configure(self.stage, data)
            self.assertTrue(all(path.read_bytes() == key for path, key in keys.items()))
            (self.stage / "owner.key").unlink()
            with self.assertRaisesRegex(RuntimeError, "owner.key"):
                windows_local.configure(self.stage, data)
            self.assertFalse((self.stage / "owner.key").exists())

    def test_launcher_cmd_files_are_dos_text_in_archives(self):
        for name in ("Start.cmd", "Backup.cmd", "Restore.cmd"):
            contents = (windows_local.ROOT / name).read_bytes()
            self.assertIn(b"\r\n", contents)
            self.assertNotIn(b"\n", contents.replace(b"\r\n", b""))
