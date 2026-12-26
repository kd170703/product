"""Отдельный worker: очередь PostgreSQL, monthly scheduler, leases и advisory lock."""

import calendar
import hashlib
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.exceptions import ValidationError
from django.db import transaction, connection, IntegrityError
from django.db.models import Q
from django.utils import timezone
from monitoring.models import Source, LoadRun, Publication
from .adapters import discover, fetch_url, parse_file, AdapterError
from .reporting_series import FNS_PROFILE
from .importer import register_definitions, validate_preview, indicator_map, process_next_import
from .observations import write_observations, parse_date
from .calculations import recompute_formulas


logger = logging.getLogger(__name__)


def next_due(source, after=None):
    now = (after or timezone.now()).astimezone(ZoneInfo(source.timezone))
    hh = source.schedule_time
    if isinstance(hh, str):
        hh = datetime.strptime(hh, "%H:%M").time()
    if source.frequency == "manual":
        return None
    if source.frequency == "daily":
        due = now.replace(hour=hh.hour, minute=hh.minute, second=0, microsecond=0)
        return due if due > now else due + timedelta(days=1)
    day = min(source.schedule_day, calendar.monthrange(now.year, now.month)[1])
    due = now.replace(day=day, hour=hh.hour, minute=hh.minute, second=0, microsecond=0)
    if due <= now:
        y = now.year + (now.month == 12)
        m = 1 if now.month == 12 else now.month + 1
        due = due.replace(
            year=y, month=m, day=min(source.schedule_day, calendar.monthrange(y, m)[1])
        )
    return due


def enqueue_source(source, user=None, trigger="manual"):
    if reason := source.import_block_reason:
        raise ValidationError(reason)
    try:
        with transaction.atomic():
            return LoadRun.objects.create(source=source, requested_by=user, trigger=trigger)
    except IntegrityError:
        return LoadRun.objects.get(source=source, status__in=["queued", "running", "retry"])


def schedule_due(now=None):
    now = now or timezone.now()
    eligible = Source.objects.filter(
        Q(next_due__lte=now) | Q(next_due__isnull=True), enabled=True
    ).exclude(frequency="manual")
    count = 0
    for source_id in eligible.order_by("pk").values_list("pk", flat=True):
        with transaction.atomic():
            # Recheck after locking so a concurrent edit or scheduler can advance the date.
            source = (
                eligible.select_for_update(no_key=True, skip_locked=True)
                .filter(pk=source_id)
                .first()
            )
            if source is None:
                continue
            if source.import_block_reason:
                # Move past this slot without generating repeated incidents or a busy loop.
                source.next_due = next_due(source, now)
            elif source.next_due is None:
                source.next_due = next_due(source, now - timedelta(seconds=1))
            else:
                if not source.runs.filter(status__in=["queued", "running", "retry"]).exists():
                    enqueue_source(source, trigger="schedule")
                    count += 1
                source.next_due = next_due(source, now)
            source.save(update_fields=["next_due"])
    return count


@transaction.atomic
def claim_run():
    now = timezone.now()
    # A crashed worker's database lock is released; stale leases are retryable.
    for stale in LoadRun.objects.select_for_update(skip_locked=True).filter(
        status="running", lease_until__lt=now
    ):
        # A long import holding the session lock still owns the job.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s,%s)", [170703, stale.source_id])
                if not cursor.fetchone()[0]:
                    continue
        stale.next_attempt_at = now
        stale.lease_until = None
        if stale.attempts < 3:
            stale.status = "retry"
            stale.log += "\nИстёк срок исполнения. Задание возвращено в очередь."
        else:
            stale.status = "error"
            stale.finished_at = now
            message = "Истёк срок исполнения. Попытки исчерпаны."
            stale.log += "\n" + message
            Source.objects.filter(pk=stale.source_id).update(
                status="error", last_error=message, last_checked=now
            )
        stale.save()
    run = (
        LoadRun.objects.select_for_update(skip_locked=True)
        .filter(status__in=["queued", "retry"], next_attempt_at__lte=now)
        .order_by("created_at")
        .first()
    )
    if run:
        run.status = "running"
        run.attempts += 1
        run.started_at = now
        run.lease_until = now + timedelta(minutes=15)
        run.save()
    return run


def save_publication(source, content, url, title="", published_at=None, metadata=None):
    checksum = hashlib.sha256(content).hexdigest()
    publication = Publication.objects.filter(source=source, url=url, checksum=checksum).first()
    if publication:
        return publication, False
    from urllib.parse import urlsplit

    name = (
        Path(urlsplit(url).path).name if url.startswith(("http://", "https://")) else Path(url).name
    )
    if not name or "." not in name:
        name = "publication.xlsx"
    pub = Publication(
        source=source,
        url=url,
        title=title[:500] or name,
        checksum=checksum,
        published_at=parse_date(published_at),
        metadata=metadata or {},
    )
    pub.file.save(name, ContentFile(content), save=False)
    pub.save()
    return pub, True


@transaction.atomic
def apply_payload(payload, publication):
    payload = validate_preview(payload)
    if payload.get("errors"):
        raise AdapterError(f"Проверка данных: {payload['errors'][:5]}")
    waves, qvs = register_definitions(payload, publication.source)
    by_issue = {i.get("key"): i for i in payload.get("issues", []) if isinstance(i, dict)}
    known = indicator_map(payload, active=True)
    count = unchanged = 0
    records = []
    for raw in payload["observations"]:
        r = dict(raw)
        r["indicator_code"] = r.get("indicator_code") or r.get("indicator_key")
        if r["indicator_code"] not in known:
            continue
        r["unit"] = r.get("unit") or "Не уточнено"
        r["issues"] = [
            by_issue[x].get("message", x) if isinstance(x, str) and x in by_issue else str(x)
            for x in r.get("issues", [])
        ]
        if r.get("question_key") in qvs:
            r["question_version_id"] = qvs[r["question_key"]].pk
        if r.get("study_key") in waves:
            r["wave_id"] = waves[r["study_key"]].pk
        records.append(r)
    _, count, unchanged = write_observations(records, known, publication)
    return {"versions_created": count, "unchanged": unchanged}


def _folder_payloads(source):
    root = settings.IMPORT_WATCH_DIR.resolve()
    sub = (root / str(source.mapping.get("folder", ""))).resolve()
    if not sub.is_relative_to(root):
        raise AdapterError("Папка должна находиться внутри IMPORT_WATCH_DIR.")
    if not sub.is_dir():
        raise AdapterError("Согласованная папка ещё не создана: " + str(sub))
    paths = sorted(
        p
        for p in sub.iterdir()
        if p.suffix.lower() in [".xlsx", ".csv", ".json"]
        and p.is_file()
        and p.resolve().is_relative_to(root)
    )
    if not paths:
        raise AdapterError("В согласованной папке нет XLSX/CSV/JSON.")
    from .registry_parser import parse_registry
    from .importer import generic_preview

    for p in paths:
        if p.stat().st_size > 25 * 1024 * 1024:
            raise AdapterError("Файл папки превышает 25 МБ.")
        content = p.read_bytes()
        pub, new = save_publication(source, content, "folder:" + p.name, p.name)
        if new:
            yield (
                pub,
                parse_registry(pub.file.path)
                if source.mapping.get("format", "registry") == "registry"
                else generic_preview(pub.file.path),
            )
        elif not pub.metadata.get("applied"):
            yield (
                pub,
                parse_registry(pub.file.path)
                if source.mapping.get("format", "registry") == "registry"
                else generic_preview(pub.file.path),
            )


def execute_run(run):
    source = run.source
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s,%s)", [170703, source.pk])
        locked = cursor.fetchone()[0]
    if not locked:
        LoadRun.objects.filter(pk=run.pk, status="running", attempts=run.attempts).update(
            status="retry",
            log=run.log + "\nИсточник уже обрабатывается другим процессом.",
            lease_until=None,
            next_attempt_at=timezone.now() + timedelta(seconds=30),
        )
        run.refresh_from_db()
        return run
    try:
        # A previous attempt can resume after the claim was reassigned.
        if not LoadRun.objects.filter(pk=run.pk, status="running", attempts=run.attempts).exists():
            run.refresh_from_db()
            return run
        return _execute_locked(run, source)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s,%s)", [170703, source.pk])


class _RunPaused(Exception):
    """A deliberate change of configuration is not a failed download."""


def _check_run_allowed(run, source):
    if reason := source.import_block_reason:
        raise _RunPaused(reason)
    if run.trigger == "schedule" and (not source.enabled or source.frequency == "manual"):
        raise _RunPaused("Расписание выключено.")


def _execute_locked(run, source):
    log = []
    result = {"versions_created": 0, "unchanged": 0, "files_checked": 0, "publications_created": 0}
    try:
        source.refresh_from_db()
        _check_run_allowed(run, source)
        config = {**source.mapping, "territory": source.territory, "unit": source.unit}
        if source.adapter == "folder":
            items = _folder_payloads(source)
        else:
            candidates = discover(source)
            dated_fns = source.adapter == "fns_social" and config.get("profile") == FNS_PROFILE
            if (
                source.adapter in ("fns_social", "rosstat_income")
                and len(candidates) > 1
                and not (dated_fns and all(c.get("report_year") for c in candidates))
            ):
                raise AdapterError(
                    "Найдено несколько выпусков с общей картой ячеек. "
                    "Выберите один файл и укажите direct_only=true для его периода."
                )

            def online_items():
                for item in candidates:
                    file_config = dict(config)
                    if dated_fns and (year := item.get("report_year")):
                        file_config["report_year"] = year
                        if source.publications.filter(
                            metadata__applied=True,
                            metadata__report_year=year,
                            published_at__gt=item["published_at"],
                        ).exists():
                            raise AdapterError(
                                f"За {year} год уже загружена более новая редакция 5-ДДК."
                            )
                    mapping_hash = hashlib.sha256(
                        json.dumps(
                            [source.adapter, file_config], sort_keys=True, ensure_ascii=False
                        ).encode()
                    ).hexdigest()
                    run.lease_until = timezone.now() + timedelta(minutes=15)
                    run.save(update_fields=["lease_until"])
                    download = fetch_url(item["url"])
                    pub, new = save_publication(
                        source,
                        download.content,
                        item["url"],
                        item.get("title", ""),
                        item.get("published_at"),
                        {
                            "etag": download.etag,
                            "last_modified": download.last_modified,
                            "final_url": download.url,
                        },
                    )
                    result["files_checked"] += 1
                    result["publications_created"] += int(new)
                    if (
                        not new
                        and pub.metadata.get("applied")
                        and pub.metadata.get("mapping_hash", mapping_hash) == mapping_hash
                    ):
                        log.append(f"Без изменений: {item['url']} ({pub.checksum[:12]})")
                        continue
                    records = parse_file(pub.file.path, source.adapter, file_config)
                    pub.metadata["mapping_hash"] = mapping_hash
                    if dated_fns:
                        pub.metadata["report_year"] = records[0]["provenance"]["report_year"]
                    for record in records:
                        record["provenance"] = {
                            **record.get("provenance", {}),
                            "url": item["url"],
                            "file": Path(pub.file.name).name,
                        }
                    yield pub, {"observations": records, "issues": []}

            items = online_items()
        for pub, payload in items:
            run.lease_until = timezone.now() + timedelta(minutes=15)
            run.save(update_fields=["lease_until"])
            with transaction.atomic():
                current = Source.objects.select_for_update(no_key=True).get(pk=source.pk)
                _check_run_allowed(run, current)
                if any(
                    getattr(current, field) != getattr(source, field)
                    for field in (
                        "adapter",
                        "mapping",
                        "territory",
                        "unit",
                        "url",
                        "publications_url",
                    )
                ):
                    raise _RunPaused("Настройки изменились во время загрузки. Повторите проверку.")
                applied = apply_payload(payload, pub)
                touched = {
                    r.get("indicator_code") or r.get("indicator_key")
                    for r in payload["observations"]
                }
                result["calculations"] = recompute_formulas(touched)
                pub.metadata = {**pub.metadata, "applied": True, "result": applied}
                pub.save(update_fields=["metadata"])
            result["versions_created"] += applied["versions_created"]
            result["unchanged"] += applied["unchanged"]
            if pub.published_at and (
                not source.last_publication_date or pub.published_at > source.last_publication_date
            ):
                source.last_publication_date = pub.published_at
            log.append(
                f"{pub.title}: новых версий {applied['versions_created']}, без изменений {applied['unchanged']}. SHA256 {pub.checksum}"
            )
        result.setdefault("calculations", {"versions_created": 0, "limitations": []})
        run.status = "success"
        run.finished_at = timezone.now()
        source.last_success = run.finished_at
        source.status = "success"
        source.last_error = ""
    except _RunPaused as exc:
        run.status = "skipped"
        run.finished_at = timezone.now()
        log.append(str(exc))
    except Exception as exc:
        logger.exception("Source processing failed (run=%s source=%s)", run.pk, source.pk)
        message = (
            str(exc)
            if isinstance(exc, (AdapterError, ValidationError, ValueError))
            else "Не удалось обработать источник."
        )
        log.append(message)
        run.status = "retry" if run.attempts < 3 else "error"
        run.next_attempt_at = timezone.now() + timedelta(
            seconds=min(300, 30 * 2 ** (run.attempts - 1))
        )
        if run.status == "error":
            run.finished_at = timezone.now()
        source.status = "error"
        source.last_error = message
    finally:
        with transaction.atomic():
            if run.status != "skipped":
                source.last_checked = timezone.now()
                source.save(
                    update_fields=[
                        "last_checked",
                        "last_success",
                        "last_publication_date",
                        "status",
                        "last_error",
                    ]
                )
            run.result = result
            run.log += "\n".join(log) + "\n"
            run.lease_until = None
            run.save()
    return run


def worker_tick():
    batch_id = process_next_import()
    scheduled = schedule_due()
    run = claim_run()
    if run:
        execute_run(run)
    return {"scheduled": scheduled, "run": run.pk if run else None, "batch": batch_id}
