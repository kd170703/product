import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from monitoring.models import (
    ImportBatch,
    Indicator,
    Observation,
    Publication,
    Question,
    QuestionVersion,
    Source,
)
from monitoring.services.adapters import AdapterError, parse_file
from monitoring.services.importer import (
    confirm_batch,
    create_preview,
    process_next_import,
    queue_confirmation,
    validate_preview,
)
from monitoring.services.observations import upsert_observation
from monitoring.services.workers import apply_payload


class ImportQuestionVersionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = get_user_model().objects.create_superuser(username="editor")
        cls.source = Source.objects.create(name="Учебный источник", adapter="csv")
        cls.publication = Publication.objects.create(source=cls.source, checksum="sample")
        other = Indicator.objects.create(code="other", name="Другой вопрос", section="fintest")
        cls.foreign = QuestionVersion.objects.create(
            question=Question.objects.create(indicator=other), version=1, text="Другой вопрос"
        )
        cls.indicator = Indicator.objects.create(
            code="quiz", name="Тест", section="fintest", unit="%"
        )
        cls.question = Question.objects.create(indicator=cls.indicator)
        cls.first = QuestionVersion.objects.create(question=cls.question, version=1, text="Раньше")
        cls.last = QuestionVersion.objects.create(question=cls.question, version=2, text="Сейчас")
        cls.row = dict(
            indicator_code=cls.indicator.code,
            territory="Москва",
            period_label="2025 год",
            period_start="2025-01-01",
            period_end="2025-12-31",
            period_kind="flow",
            unit="%",
            value=44,
            answer="Да",
        )

    def assert_saved_versions(self):
        rows = Observation.objects.order_by("question_version__version").values_list(
            "question_version_id", "answer_option__question_version_id", "current_version__value"
        )
        self.assertEqual(
            list(rows), [(self.first.pk, self.first.pk, 44), (self.last.pk, self.last.pk, 65)]
        )

    def test_csv_queue_writes_two_editions_for_the_same_dimensions(self):
        header = ",".join(self.row) + ",question_version\n"
        first = ",".join(map(str, self.row.values()))
        second = ",".join(map(str, dict(self.row, value=65).values()))
        content = header + first + ",1\n" + second + ",2\n"
        with tempfile.TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root):
            batch = create_preview(
                SimpleUploadedFile("test.csv", content.encode()),
                self.editor,
                kind="generic",
                enqueue=True,
            )
            self.assertEqual(process_next_import(), batch.pk)
            batch.refresh_from_db()
            self.assertEqual(batch.preview["errors"], [])
            self.client.force_login(self.editor)
            preview = self.client.get(reverse("monitoring:import_detail", args=[batch.pk]))
            self.assertContains(preview, "Версия вопроса № 1")
            self.assertContains(preview, "Версия вопроса № 2")
            self.assertTrue(queue_confirmation(batch, self.editor))
            self.assertEqual(process_next_import(), batch.pk)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "confirmed")
            self.assert_saved_versions()

    def test_worker_mapped_number_and_id_refer_to_correct_editions(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "poll.csv"
            path.write_text(
                f"N;ID;Вопрос;Доля\n1;;Да;44\n;{self.last.pk};Да;65\n", encoding="utf-8"
            )
            mapping = {
                **self.row,
                "fields": {
                    "question_version": "N",
                    "question_version_id": "ID",
                    "answer": "Вопрос",
                    "value": "Доля",
                },
            }
            payload = {"observations": parse_file(path, "csv", mapping)}
        self.assertEqual(apply_payload(payload, self.publication)["versions_created"], 2)
        self.assert_saved_versions()
        self.assertEqual(apply_payload(payload, self.publication)["unchanged"], 2)

    def test_worker_accepts_a_version_number_in_source_settings(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "poll.csv"
            path.write_text("answer,value\nДа,44\n", encoding="utf-8")
            mapping = {**self.row, "question_version": 1}
            payload = {"observations": parse_file(path, "csv", mapping)}
        apply_payload(payload, self.publication)
        self.assertEqual(Observation.objects.get().question_version_id, self.first.pk)

    def test_invalid_or_inconsistent_references_block_preview_and_write(self):
        for fields in [
            {"question_version": "v1"},
            {"question_version": 1.5},
            {"question_version": False},
            {"question_version": 0},
            {"question_version": 3},
            {"question_version_id": self.foreign.pk},
            {"question_version_id": 0},
            {"question_version_id": self.last.pk, "question_version": "1"},
        ]:
            with self.subTest(fields=fields):
                row = {**self.row, **fields}
                payload = validate_preview({"observations": [row]})
                self.assertEqual([e["row"] for e in payload["errors"]], [1])
                with self.assertRaises(ValidationError):
                    upsert_observation(row)
                with self.assertRaises(AdapterError):
                    apply_payload(payload, self.publication)
        self.assertFalse(Observation.objects.exists())

    def test_preview_identifies_aliases_for_duplicate_dimensions(self):
        for reference in [
            {"question_version_id": str(self.last.pk)},
            {"question_version": "02"},
            {"question_version": ""},
            {},
        ]:
            rows = [dict(self.row, question_version=2), {**self.row, **reference}]
            with self.subTest(reference=reference):
                errors = validate_preview({"observations": rows})["errors"]
                self.assertEqual([e["row"] for e in errors], [2])
                self.assertIn("Повторяющиеся измерения", errors[0]["message"])

    def test_preview_pins_latest_version_without_per_row_queries(self):
        rows = [dict(self.row, group=str(i)) for i in range(60)]
        with self.assertNumQueries(2):
            payload = validate_preview({"observations": rows})
        self.assertEqual(payload["errors"], [])
        batch = ImportBatch.objects.create(kind="generic", preview=payload)
        QuestionVersion.objects.create(question=self.question, version=3, text="Новая версия")
        confirm_batch(batch, self.editor)
        self.assertEqual(Observation.objects.filter(question_version=self.last).count(), 60)

    def test_proposed_question_versions_resolve_before_registration(self):
        indicator = {"key": "new", "name": "Новый вопрос", "section": "fintest", "unit": "%"}
        question = {"key": "v1", "indicator_key": "new", "version": 1, "text": "Вопрос"}
        row = dict(self.row, indicator_code="new", question_version=1, question_key="v1")
        payload = validate_preview(
            {"indicators": [indicator], "questions": [question], "observations": [row]}
        )
        self.assertEqual(payload["errors"], [])
        self.assertEqual(apply_payload(payload, self.publication)["versions_created"], 1)
        self.assertEqual(Observation.objects.get().question_version.text, "Вопрос")
        row["question_version"] = 2
        self.assertTrue(validate_preview({**payload, "observations": [row]})["errors"])

    def test_unknown_question_key_does_not_fall_back_to_latest_edition(self):
        row = dict(self.row, question_key="absent")
        payload = validate_preview({"observations": [row]})
        self.assertEqual([e["row"] for e in payload["errors"]], [1])

    def test_conflicting_registry_keys_block_import(self):
        questions = [{"indicator_key": "quiz", "key": "v1", "version": 1, "text": "Раньше"}]
        for row in [
            dict(self.row, question_key="v1", question_version=2),
            dict(self.row, question_key="v1", question_version_id=self.last.pk),
            dict(self.row, question_key="absent"),
        ]:
            with self.subTest(row=row):
                payload = validate_preview({"questions": questions, "observations": [row]})
                self.assertEqual([e["row"] for e in payload["errors"]], [1])
        conflicting = questions + [{**questions[0], "version": 2}]
        payload = validate_preview({"questions": conflicting, "observations": [self.row]})
        self.assertEqual(payload["errors"][0]["row"], 0)
