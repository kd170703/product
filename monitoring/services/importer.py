"""Предпросмотр импорта отдельно от подтверждённой транзакционной записи."""

import logging
import hashlib
import io
import json
import zipfile
from pathlib import Path
from django.core.files.base import ContentFile
from django.core.exceptions import ValidationError
from django.db import InterfaceError, OperationalError, transaction
from django.utils import timezone
from openpyxl import load_workbook
from monitoring.models import (
    ImportBatch,
    Source,
    Publication,
    Topic,
    TopicAlias,
    Indicator,
    Study,
    Wave,
    Question,
    QuestionVersion,
    DataIssue,
)
from .adapters import AdapterError, csv_rows, parse_file, read_json, table_rows
from .observations import QuestionVersions, require_editor, write_observations, validate_record
from .registry_parser import parse_registry

logger = logging.getLogger(__name__)

MAX_FILE = 25 * 1024 * 1024
MAX_RECORDS = 100000


def generic_preview(path):
    path = Path(path)
    if path.suffix.lower() == ".json":
        value = read_json(path)
        if isinstance(value, list):
            value = {"observations": value}
        if not isinstance(value, dict):
            raise ValidationError("JSON должен содержать observations.")
        return value
    if path.suffix.lower() == ".csv":
        rows = [row for _, row in csv_rows(path, limit=MAX_RECORDS)]
    else:
        # A rejected header can leave the read-only row iterator partly consumed.
        with path.open("rb") as stream:
            wb = load_workbook(stream, data_only=True, read_only=True, keep_links=False)
            try:
                if not wb.active or not hasattr(wb.active, "iter_rows"):
                    raise ValidationError("Выберите лист с таблицей и сохраните файл заново.")
                records = wb.active.iter_rows(values_only=True)
                rows = [row for _, row in table_rows(records, limit=MAX_RECORDS)]
            finally:
                wb.close()
    if rows and "value" not in rows[0] and "data_state" not in rows[0]:
        raise ValidationError("Нет столбца value. Проверьте заголовки таблицы.")
    return {
        "schema_version": 1,
        "observations": rows,
        "issues": [],
        "summary": {"observations": len(rows)},
    }


def _row_code(row):
    code = row.get("indicator_code")
    if code is None or code == "":
        code = row.get("indicator_key")
    if code is None or isinstance(code, (list, dict, bool)):
        return ""
    return str(code).strip()


def indicator_map(payload, *, active=False):
    codes = {_row_code(r) for r in payload["observations"] if isinstance(r, dict)}
    qs = Indicator.objects.select_related("question")
    if active:
        qs = qs.filter(is_active=True)
    return qs.in_bulk(codes, field_name="code")


def validate_preview(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("observations"), list):
        raise ValidationError("Нет списка observations.")
    if len(payload["observations"]) > MAX_RECORDS:
        raise ValidationError("Слишком много записей. Разделите файл.")
    payload.pop("paged", None)
    if not isinstance(payload.get("summary", {}), dict):
        raise ValidationError("Поле summary должно быть объектом.")
    for field in ("indicators", "topics", "topic_aliases", "studies", "questions"):
        entries = payload.get(field, [])
        if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
            raise ValidationError(f"Поле {field} должно быть списком объектов.")
        if any(
            isinstance(item.get(key), (dict, list)) for item in entries for key in ("key", "code")
        ):
            raise ValidationError(f"Проверьте код или ключ в поле {field}.")
    issues = payload.setdefault("issues", [])
    if not isinstance(issues, list):
        raise ValidationError("issues должен быть списком.")
    payload["errors"] = []
    seen_dimensions = set()
    if not payload["observations"]:
        payload["errors"].append({"row": 0, "message": "В файле нет наблюдений для импорта."})
    for issue in issues:
        if isinstance(issue, dict) and any(
            isinstance(issue.get(k), (dict, list)) for k in ("key", "code")
        ):
            raise ValidationError("Проверьте код замечания в issues.")
        if isinstance(issue, dict) and issue.get("severity") == "error":
            payload["errors"].append(
                {
                    "row": 0,
                    "message": issue.get("message") or issue.get("description") or str(issue),
                }
            )
    proposed = {i.get("key") or i.get("code"): i for i in payload.get("indicators", [])}
    known = indicator_map(payload)
    versions = QuestionVersions(known)
    try:
        versions.include_definitions(payload.get("questions", []))
    except ValidationError as exc:
        payload["errors"].append({"row": 0, "message": exc.message})
    except (KeyError, TypeError, AttributeError):
        payload["errors"].append({"row": 0, "message": "Проверьте структуру описаний вопросов."})
    for n, raw in enumerate(payload["observations"], 1):
        try:
            if not isinstance(raw, dict):
                raise ValidationError("Запись должна быть объектом с полями показателя.")
            raw = dict(raw)
            payload["observations"][n - 1] = raw
            code = _row_code(raw)
            if not code:
                raise ValidationError("Не указан код показателя.")
            raw["indicator_code"] = code
            if isinstance(raw.get("issues"), str):
                raw["issues"] = [raw["issues"]] if raw["issues"] else []
            if raw.get("issues") is None:
                raw.pop("issues", None)
            indicator = known.get(code)
            if indicator is None and code in proposed:
                spec = proposed[code]
                indicator = Indicator(
                    code=code,
                    unit=spec.get("unit") or "",
                    section=spec.get("section", "statistics"),
                    name=spec.get("name", code),
                )
            if code and indicator is None:
                raise ValidationError(f"Неизвестный показатель: {code}")
            if "value" not in raw and raw.get("data_state") not in ("missing", "na"):
                raise ValidationError(
                    "Нет поля value. Явно укажите число или статус отсутствия данных."
                )
            checked = validate_record({**raw, "unit": raw.get("unit") or "Не уточнено"}, indicator)
            number, _ = versions.resolve(checked)
            if number is not None:
                # A newer edition may be created between preview and confirmation.
                payload["observations"][n - 1] = {**raw, "question_version": number}
            dimensions = (
                checked["indicator_code"],
                checked["territory"],
                str(checked["period_start"]),
                str(checked["period_end"]),
                checked["period_label"]
                if not checked["period_start"] and not checked["period_end"]
                else "",
                checked["period_kind"],
                checked.get("group") or "",
                checked.get("answer") or "",
                number,
                str(raw.get("study_key") or raw.get("wave_id") or ""),
            )
            if dimensions in seen_dimensions:
                raise ValidationError(
                    "Повторяющиеся измерения внутри файла. Сверьте дубли до подтверждения импорта."
                )
            seen_dimensions.add(dimensions)
        except ValidationError as exc:
            payload["errors"].append({"row": n, "message": " ".join(exc.messages)})
        except (TypeError, ValueError):
            payload["errors"].append({"row": n, "message": "Проверьте типы полей записи."})
    payload.setdefault("summary", {})["observations"] = len(payload["observations"])
    payload["summary"]["errors"] = len(payload["errors"])
    return json.loads(json.dumps(payload, ensure_ascii=False, default=str))


def create_preview(file, user, kind="registry", source=None, *, enqueue=False):
    require_editor(user)
    content = file.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        raise ValidationError("Размер файла превышает 25 МБ.")
    name = Path(getattr(file, "name", "import.xlsx")).name
    if Path(name).suffix.lower() not in [".xlsx", ".csv", ".json"]:
        raise ValidationError("Допустимы XLSX, CSV и JSON.")
    if Path(name).suffix.lower() == ".xlsx":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                members = archive.infolist()
                if len(members) > 10000 or sum(x.file_size for x in members) > 120 * 1024 * 1024:
                    raise ValidationError("Слишком большой распакованный Excel. Разделите файл.")
        except zipfile.BadZipFile:
            raise ValidationError("Некорректный файл XLSX.") from None
    batch = ImportBatch(
        kind=kind, created_by=user, source=source, checksum=hashlib.sha256(content).hexdigest()
    )
    batch.file.save(name, ContentFile(content), save=False)
    if enqueue:
        batch.status = "parsing"
        batch.result = {"filename": name}
    batch.save()
    if enqueue:
        return batch
    return parse_batch(batch, name)


def parse_batch(batch, name, *, paged=False):
    from monitoring.models import ImportPreviewPage

    kind, source = batch.kind, batch.source
    try:
        if kind == "registry":
            payload = parse_registry(batch.file.path)
            previous = (
                ImportBatch.objects.filter(checksum=batch.checksum, kind=kind, status="confirmed")
                .order_by("pk")
                .first()
            )
            canonical_name = (
                previous.preview.get("files", [{}])[0].get("name")
                if previous and previous.preview.get("files")
                else name
            )

            def stable_file_names(obj):
                if isinstance(obj, dict):
                    for key, value in obj.items():
                        if key == "file" and isinstance(value, str):
                            obj[key] = canonical_name
                        else:
                            stable_file_names(value)
                elif isinstance(obj, list):
                    for item in obj:
                        stable_file_names(item)

            stable_file_names(payload)
            for item in payload.get("files", []):
                item["name"] = canonical_name
        elif source is not None:
            config = {**source.mapping, "territory": source.territory, "unit": source.unit}
            if (
                source.adapter == "rosstat_income"
                and config.get("structure_confirmed") is False
                and not config.get("cells")
                and not source.hold_reason.strip()
            ):
                from .rosstat_preview import review_saved_income

                payload = {
                    "observations": review_saved_income(batch.file.path, config),
                    "issues": [],
                    "income_review": True,
                }
            else:
                payload = {
                    "observations": parse_file(batch.file.path, source.adapter, config),
                    "issues": [],
                }
        else:
            payload = generic_preview(batch.file.path)
        batch.preview = validate_preview(payload)
        if paged:
            records = batch.preview.pop("observations")
            batch.preview["paged"] = True
            ImportPreviewPage.objects.bulk_create(
                [
                    ImportPreviewPage(batch=batch, number=i // 100 + 1, rows=records[i : i + 100])
                    for i in range(0, len(records), 100)
                ],
                batch_size=25,
            )
        batch.status = "preview"
        batch.save(update_fields=["preview", "status"])
    except (OperationalError, InterfaceError):
        raise
    except Exception as exc:
        if isinstance(exc, (ValidationError, AdapterError)):
            message = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        else:
            logger.exception("Import preview failed (batch=%s)", batch.pk)
            message = "Не удалось прочитать файл. Проверьте формат и целостность документа."
        batch.status = "error"
        batch.result = {"error": message[:500]}
        batch.save(update_fields=["status", "result"])
        raise ValidationError(message[:500]) from exc
    return batch


def create_gpt_preview(payload, user, file=None):
    require_editor(user)
    batch = ImportBatch(kind="gpt", created_by=user, preview=validate_preview(payload))
    if file:
        file.seek(0)
        batch.file.save(Path(file.name).name, file, save=False)
    batch.save()
    return batch


def register_definitions(payload, source):
    topic_map = {}
    for n, t in enumerate(payload.get("topics", []), 1):
        key = t.get("key") or t.get("slug")
        topic, _ = Topic.objects.get_or_create(slug=key, defaults={"name": t["name"], "order": n})
        topic_map[key] = topic
    topic_map.update({t.slug: t for t in Topic.objects.all()})
    for a in payload.get("topic_aliases", []):
        key = a.get("topic_key") or a.get("topic")
        if key in topic_map:
            TopicAlias.objects.get_or_create(
                name=a.get("alias") or a.get("name"), defaults={"topic": topic_map[key]}
            )
    studies = {}
    waves = {}
    for s in payload.get("studies", []):
        key = s.get("key") or s["code"]
        study, _ = Study.objects.get_or_create(
            code=key, defaults={"name": s["name"], "description": s.get("notes") or ""}
        )
        studies[key] = study
        label = s.get("wave")
        if label:
            wave, _ = Wave.objects.get_or_create(
                study=study,
                code=label[:150],
                defaults={
                    "name": label,
                    "start": s.get("period_start"),
                    "end": s.get("period_end"),
                    "base": s.get("base"),
                },
            )
            waves[key] = wave
    for i in payload.get("indicators", []):
        code = i.get("key") or i.get("code")
        ind, _ = Indicator.objects.get_or_create(
            code=code,
            defaults={
                "name": i["name"],
                "unit": i.get("unit") or "",
                "section": i.get("section") or i.get("category") or "statistics",
                "period_kind": i.get("metric_kind") or "unknown",
                "source": source,
                "definition": i.get("definition") or "",
                "notes": i.get("notes") or "",
            },
        )
        for t in i.get("topics", []):
            if t in topic_map:
                ind.topics.add(topic_map[t])
    qvs = {}
    for q in payload.get("questions", []):
        ind = Indicator.objects.get(code=q["indicator_key"])
        study = studies.get(q.get("study_key"))
        question, _ = Question.objects.get_or_create(
            indicator=ind,
            defaults={
                "study": study,
                "multiple_choice": True
                if q.get("multiple_choice") in [True, "yes"]
                else False
                if q.get("multiple_choice") in [False, "no"]
                else None,
            },
        )
        version, _ = QuestionVersion.objects.get_or_create(
            question=question,
            version=q.get("version", 1),
            defaults={"text": q["text"], "notes": q.get("notes") or ""},
        )
        if version.text != q["text"]:
            # Existing question versions are never silently overwritten.
            raise ValidationError(
                "Текст существующей версии вопроса изменён. Создайте новую версию вопроса."
            )
        qvs[q["key"]] = version
    return waves, qvs


@transaction.atomic
def confirm_batch(batch, user):
    require_editor(user)
    batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == "confirmed":
        return batch.result
    if batch.status != "preview":
        raise ValidationError("Этот импорт нельзя подтвердить.")
    payload = validate_preview(full_preview(batch))
    if payload.get("errors"):
        raise ValidationError(f"Исправьте {len(payload['errors'])} ошибок до импорта.")
    source = batch.source
    if source is None:
        source, _ = Source.objects.get_or_create(
            name="Исходный Excel-реестр"
            if batch.kind == "registry"
            else ("Предложения GPT" if batch.kind == "gpt" else "Ручной импорт"),
            defaults={
                "adapter": "registry" if batch.kind == "registry" else "xlsx",
                "frequency": "manual",
            },
        )
    publication = batch.publication
    if publication is None and batch.file:
        content = batch.file.read()
        batch.file.close()
        checksum = hashlib.sha256(content).hexdigest()
        if batch.checksum and checksum != batch.checksum:
            raise ValidationError("Исходный файл изменился после проверки. Загрузите его повторно.")
        publication = Publication.objects.filter(source=source, url="", checksum=checksum).first()
        if not publication:
            publication = Publication(
                source=source, url="", title=Path(batch.file.name).name, checksum=checksum
            )
            publication.file.save(Path(batch.file.name).name, ContentFile(content), save=False)
            publication.save()
    waves, qvs = register_definitions(payload, source)
    by_issue = {i.get("key"): i for i in payload.get("issues", []) if isinstance(i, dict)}
    known = indicator_map(payload, active=True)
    created = unchanged = skipped_deleted = 0
    records = []
    for raw in payload["observations"]:
        r = dict(raw)
        r["indicator_code"] = r.get("indicator_code") or r.get("indicator_key")
        if r["indicator_code"] not in known:
            skipped_deleted += 1
            continue
        r["unit"] = r.get("unit") or "Не уточнено"
        r["issues"] = [
            by_issue[x].get("message", str(x)) if isinstance(x, str) and x in by_issue else str(x)
            for x in r.get("issues", [])
        ]
        # A proposal is always explicitly reviewed; presence of source warnings remains visible.
        if batch.kind == "gpt" or payload.get("income_review"):
            r["status"] = "pending"
        if r.get("question_key") in qvs:
            r["question_version_id"] = qvs[r["question_key"]].pk
        if r.get("study_key") in waves:
            r["wave_id"] = waves[r["study_key"]].pk
        records.append(r)
    _, created, unchanged = write_observations(
        records, known, publication, user, "gpt" if batch.kind == "gpt" else "manual"
    )
    for i in payload.get("issues", []):
        if not isinstance(i, dict):
            i = {"code": "warning", "message": str(i)}
        DataIssue.objects.get_or_create(
            batch=batch,
            code=i.get("key") or i.get("code", "warning"),
            defaults={
                "description": i.get("message") or i.get("description") or str(i),
                "severity": i.get("severity", "warning"),
                "references": [i.get("source", {})],
            },
        )
    from .calculations import recompute_formulas

    calculations = recompute_formulas(set(known))
    batch.source = source
    batch.publication = publication
    batch.status = "confirmed"
    batch.confirmed_at = timezone.now()
    batch.result = {
        "versions_created": created,
        "unchanged": unchanged,
        "skipped_deleted": skipped_deleted,
        "issues": len(payload.get("issues", [])),
        "calculations": calculations,
    }
    batch.save()
    return batch.result


def full_preview(batch):
    if not batch.preview.get("paged"):
        return batch.preview
    data = dict(batch.preview)
    data.pop("paged")
    pages = batch.pages.order_by("number").values_list("rows", flat=True)
    data["observations"] = [row for page in pages.iterator() for row in page]
    if len(data["observations"]) != data["summary"]["observations"]:
        raise ValidationError("Часть записей предпросмотра недоступна. Загрузите файл заново.")
    return data


@transaction.atomic
def queue_confirmation(batch, user):
    require_editor(user)
    current = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if current.status in ("applying", "confirmed"):
        return False
    if current.status != "preview" or current.preview.get("errors"):
        raise ValidationError("Подтвердить можно только проверенный файл без ошибок.")
    current.confirmed_by = user
    current.status = "applying"
    current.save(update_fields=["confirmed_by", "status"])
    return True


@transaction.atomic
def process_next_import():
    """The row lock is the claim. A lost connection rolls the whole attempt back."""
    batch = (
        ImportBatch.objects.select_for_update(skip_locked=True)
        .filter(status__in=["parsing", "applying"])
        .order_by("pk")
        .first()
    )
    if not batch:
        return None
    try:
        with transaction.atomic():
            if batch.status == "parsing":
                parse_batch(batch, batch.result["filename"], paged=True)
            else:
                user = batch.confirmed_by
                if not user or not user.is_active:
                    raise ValidationError("Учетная запись редактора недоступна.")
                require_editor(user)
                batch.status = "preview"
                batch.save(update_fields=["status"])
                confirm_batch(batch, user)
    except Exception as exc:
        if isinstance(exc, (OperationalError, InterfaceError)):
            raise
        if isinstance(exc, ValidationError):
            message = " ".join(exc.messages)[:500]
        else:
            logger.exception("Import failed (batch=%s)", batch.pk)
            message = "Не удалось обработать файл. Проверьте формат и права редактора."
        batch.status = "error"
        batch.result = {"error": message}
        batch.save(update_fields=["status", "result"])
    return batch.pk
