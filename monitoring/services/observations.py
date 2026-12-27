"""Единственный путь записи наблюдений: проверка, идемпотентность, версии."""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import transaction
from django.utils import timezone
from monitoring.models import (
    Indicator,
    Observation,
    ObservationVersion,
    ManualCorrection,
    QuestionVersion,
    AnswerOption,
    Wave,
)


def require_editor(user):
    if (
        not user
        or not user.is_authenticated
        or not (user.is_superuser or user.has_perm("monitoring.add_observation"))
    ):
        raise PermissionDenied("Для изменения данных нужна роль редактора.")


def decimal_or_none(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValidationError("Логическое значение не является числом.")
    try:
        number = Decimal(str(value).replace("\u00a0", "").replace(" ", "").replace(",", "."))
        if not number.is_finite():
            raise ValueError()
        if abs(number) >= Decimal("1e20"):
            raise ValueError()
        if number.as_tuple().exponent < -8:
            number = number.quantize(Decimal(".00000001"))
        return number
    except (InvalidOperation, ValueError):
        raise ValidationError(f"Некорректное число: {value}") from None


def parse_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        text = str(value).strip()
        if len(text) > 10 and text[10] in (" ", "T"):
            return datetime.fromisoformat(text).date()
        return date.fromisoformat(text)
    except ValueError:
        raise ValidationError(f"Некорректная дата: {value}. Нужен YYYY-MM-DD.") from None


_TEXT_FIELDS = {
    name: model._meta.get_field(name)
    for model, names in (
        (Observation, ("territory", "period_label", "group", "answer")),
        (ObservationVersion, ("unit", "base")),
    )
    for name in names
}


def validate_record(record, indicator=None):
    r = dict(record)
    code = r.get("indicator_code") or r.get("indicator_key")
    if not code:
        raise ValidationError("Не указан код показателя.")
    if indicator is None:
        try:
            indicator = Indicator.objects.get(code=code)
        except Indicator.DoesNotExist:
            raise ValidationError(f"Неизвестный показатель: {code}") from None
    r["indicator_code"] = code
    r["value"] = decimal_or_none(r.get("value"))
    r["data_state"] = r.get("data_state") or ("missing" if r["value"] is None else "value")
    if r["data_state"] not in ["value", "missing", "na"]:
        raise ValidationError("Неизвестный статус значения.")
    if (r["data_state"] == "value") != (r["value"] is not None):
        raise ValidationError("Число необходимо только для состояния «Значение».")
    for name, spec in _TEXT_FIELDS.items():
        value = r.get(name)
        if value is None:
            continue
        if isinstance(value, (list, dict, bool)):
            raise ValidationError(f"Поле «{spec.verbose_name}» должно содержать текст.")
        if len(str(value)) > spec.max_length:
            raise ValidationError(f"Поле «{spec.verbose_name}» длиннее {spec.max_length} символов.")
        r[name] = str(value)
    if not isinstance(r.get("issues", []), list):
        raise ValidationError("Поле issues должно быть списком замечаний.")
    for name in ("source", "provenance"):
        if r.get(name) is not None and not isinstance(r[name], (str, dict)):
            raise ValidationError(f"Поле {name} должно содержать текст или объект источника.")
    for field in ["unit", "territory", "period_label"]:
        if not str(r.get(field) or "").strip():
            raise ValidationError(f"Не заполнено обязательное поле: {field}.")
    r["period_start"] = parse_date(r.get("period_start"))
    r["period_end"] = parse_date(r.get("period_end"))
    r["publication_date"] = parse_date(r.get("publication_date"))
    if r["period_start"] and r["period_end"] and r["period_start"] > r["period_end"]:
        raise ValidationError("Начало периода позже конца.")
    r["period_kind"] = r.get("period_kind") or r.get("metric_kind") or "unknown"
    if r["period_kind"] not in ["stock", "flow", "cumulative", "unknown"]:
        r["period_kind"] = "unknown"
    for f in ["numerator", "denominator"]:
        r[f] = decimal_or_none(r.get(f))
    if r["denominator"] is not None and r["denominator"] < 0:
        raise ValidationError("Знаменатель не может быть отрицательным.")
    if r["numerator"] is not None and (r["denominator"] is None or r["denominator"] <= 0):
        raise ValidationError("Для числителя нужен положительный знаменатель.")
    if r["numerator"] is not None and (r["numerator"] < 0 or r["numerator"] > r["denominator"]):
        raise ValidationError("Числитель должен быть от 0 до знаменателя.")
    issues = list(r.get("issues") or [])
    if not (r["period_start"] or r["period_end"]):
        issues.append("Период не приведён к датам; требуется сверка.")
    if r["period_kind"] == "unknown":
        issues.append("Тип периода не определён в источнике.")
    if indicator.unit and indicator.unit != r["unit"]:
        issues.append(f"Единица паспорта «{indicator.unit}» отличается от «{r['unit']}».")
    r["issues"] = list(dict.fromkeys(str(i) for i in issues))
    r["status"] = (
        "conflict"
        if r.get("status") == "conflict" or r.get("verification") == "conflict"
        else (
            "pending"
            if r["issues"]
            or r.get("status") == "pending"
            or r.get("verification") in ["pending", "review", "needs_review", "unverified"]
            else "verified"
        )
    )
    return r


def _hash(obj):
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _positive_number(value, field):
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    number = int(text) if text.isdecimal() and len(text) <= 19 else 0
    if number < 1:
        raise ValidationError(f"Поле {field} должно содержать целое положительное число.")
    return number


class QuestionVersions:
    """Resolve the same indicator-scoped edition for preview, duplicates and storage."""

    def __init__(self, indicators):
        codes = {i.question.pk: i.code for i in indicators.values() if hasattr(i, "question")}
        self.by_id = {}
        self.by_number = {}
        # Only previews use file-local keys. Writers receive the resolved database ID.
        self.by_key = None
        self.latest = {}
        versions = QuestionVersion.objects.filter(question_id__in=codes).values_list(
            "question_id", "version", "pk"
        )
        for question_id, number, pk in versions:
            code = codes[question_id]
            self.by_number[code, number] = pk
            self.by_id[pk] = (code, number)
            self.latest[code] = max(number, self.latest.get(code, 0))

    def include_definitions(self, definitions):
        """The registry can declare editions that receive a database ID on confirmation."""
        self.by_key = {}
        for question in definitions:
            number = _positive_number(question.get("version", 1), "version")
            if number is None or number > 2147483647:
                raise ValidationError("Неверный номер версии вопроса.")
            code = question["indicator_key"]
            edition = (code, number)
            key = question["key"]
            if key in self.by_key and self.by_key[key] != edition:
                raise ValidationError("Один ключ указывает на разные версии вопроса.")
            self.by_key[key] = edition
            self.by_number.setdefault(edition, None)
            self.latest[code] = max(number, self.latest.get(code, 0))

    def resolve(self, row):
        code = row["indicator_code"]
        number = _positive_number(row.get("question_version"), "question_version")
        pk = _positive_number(row.get("question_version_id"), "question_version_id")
        if pk is not None:
            if pk not in self.by_id or self.by_id[pk][0] != code:
                raise ValidationError(f"Для показателя «{code}» нет версии вопроса с ID {pk}.")
            if number is not None and (code, number) != self.by_id[pk]:
                raise ValidationError("Номер и ID версии вопроса не совпадают.")
            number = self.by_id[pk][1]
        key = row.get("question_key")
        if key and self.by_key is not None:
            if key not in self.by_key:
                raise ValidationError("Ключ вопроса отсутствует в описаниях файла.")
            proposed = self.by_key[key]
            if proposed[0] != code or (number is not None and proposed[1] != number):
                raise ValidationError("Ключ вопроса не соответствует показателю или версии.")
            number = proposed[1]
        if number is None:
            number = self.latest.get(code)
        if number is not None and (code, number) not in self.by_number:
            raise ValidationError(f"Для показателя «{code}» нет версии вопроса № {number}.")
        return number, self.by_number.get((code, number))


def _prepare(record, indicator, question_versions, answer_option, wave_for):
    r = validate_record(record, indicator)
    _, version_id = question_versions.resolve(r)
    option = None
    answer = r.get("answer") or ""
    if version_id and answer:
        option = answer_option(version_id, answer)
    wave = None
    if r.get("wave_id"):
        wave = wave_for(r["wave_id"])
    dim = {
        "indicator": indicator.pk,
        "question_version": version_id,
        "option": option.pk if option else answer,
        "wave": wave.pk if wave else None,
        "territory": r["territory"],
        "start": r["period_start"],
        "end": r["period_end"],
        "kind": r["period_kind"],
        "group": r.get("group") or "",
    }
    # Raw label is a dimension only when there are no machine-readable dates.
    if not r["period_start"] and not r["period_end"]:
        dim["raw_period"] = r["period_label"]

    return (
        _hash(dim),
        {
            "indicator": indicator,
            "question_version_id": version_id,
            "answer_option": option,
            "wave": wave,
            "territory": r["territory"],
            "period_start": r["period_start"],
            "period_end": r["period_end"],
            "period_label": r["period_label"],
            "period_kind": r["period_kind"],
            "group": r.get("group") or "",
            "answer": answer,
        },
        r,
    )


def _version(obs, r, publication, user, method):
    provenance = r.get("provenance") or r.get("source") or {}
    if isinstance(provenance, str):
        provenance = {"text": provenance}
    if r.get("raw_value") is not None:
        provenance = {**provenance, "raw_value": r["raw_value"]}
    if r.get("source_references"):
        provenance = {**provenance, "source_references": r["source_references"]}
    if r.get("answer_count") is not None:
        provenance = {**provenance, "answer_count": r["answer_count"]}
    content = {
        "value": r["value"],
        "data_state": r["data_state"],
        "unit": r["unit"],
        "numerator": r["numerator"],
        "denominator": r["denominator"],
        "base": str(r["base"]) if r.get("base") is not None else "",
        "provenance": provenance,
        "issues": r["issues"],
        "publication_checksum": publication.checksum if publication else None,
        "status": r["status"],
        "publication_date": r.get("publication_date")
        or (publication.published_at if publication else None),
        "methodology_id": r.get("methodology_id"),
    }
    digest = _hash(content)
    if obs.current_version and (
        obs.current_version.content_hash == digest
        or obs.current_version.provenance.get("_source_hash") == digest
    ):
        return None
    current = obs.current_version
    if (
        current
        and publication
        and current.publication
        and current.publication.checksum == publication.checksum
    ):
        # Display wording can change across app releases without becoming a new source observation.
        same_fields = (
            current.value == r["value"]
            and current.data_state == r["data_state"]
            and current.unit == r["unit"]
            and current.numerator == r["numerator"]
            and current.denominator == r["denominator"]
            and current.base == (str(r["base"]) if r.get("base") is not None else "")
            and current.publication_date
            == (parse_date(r.get("publication_date")) or publication.published_at)
            and current.methodology_id == r.get("methodology_id")
        )
        same_location = all(
            current.provenance.get(k) == provenance.get(k)
            for k in ["file", "sheet", "cell", "page", "url", "raw_value", "answer_count"]
        )
        if same_fields and same_location:
            return None
    if (
        obs.current_version
        and publication
        and obs.current_version.publication
        and publication.source_id != obs.current_version.publication.source_id
    ):
        r["status"] = "conflict"
        r["issues"].append(
            "Разные источники дают наблюдение с одинаковыми измерениями. Требуется сверка."
        )
    return ObservationVersion(
        observation=obs,
        number=(obs.current_version.number + 1 if obs.current_version else 1),
        value=r["value"],
        data_state=r["data_state"],
        unit=r["unit"],
        numerator=r["numerator"],
        denominator=r["denominator"],
        base=str(r["base"]) if r.get("base") is not None else "",
        publication=publication,
        publication_date=parse_date(r.get("publication_date"))
        or (publication.published_at if publication else None),
        provenance=provenance,
        method=method,
        status=r["status"],
        issues=r["issues"],
        content_hash=digest,
        created_by=user,
        reason=r.get("reason") or "",
        methodology_id=r.get("methodology_id"),
    )


@transaction.atomic
def write_observations(records, indicators, publication=None, user=None, method="auto"):
    """Lock by stable key and keep the same audit and conflict rules for UI and files."""
    from functools import lru_cache
    from itertools import batched

    if method in ("manual", "gpt"):
        require_editor(user)

    question_versions = QuestionVersions(indicators)

    @lru_cache(maxsize=2048)
    def answer_option(version_id, answer):
        return AnswerOption.objects.get_or_create(
            question_version_id=version_id, code=_hash(answer)[:32], defaults={"label": answer}
        )[0]

    @lru_cache(maxsize=2048)
    def wave_for(pk):
        return Wave.objects.get(pk=pk)

    created = unchanged = 0
    last = None
    seen = set()
    for chunk in batched(records, 500):
        candidates = []
        pending = {}
        for record in chunk:
            code = record.get("indicator_code") or record.get("indicator_key")
            indicator = indicators[code]
            if not indicator.is_active:
                raise ValidationError("Показатель удалён из активного реестра.")
            key, defaults, row = _prepare(
                record, indicator, question_versions, answer_option, wave_for
            )
            if key in seen:
                raise ValidationError(
                    "После сопоставления справочников найдены повторяющиеся наблюдения."
                )
            seen.add(key)
            obs = Observation(dimension_key=key, **defaults)
            obs.set_calendar()
            candidates.append(obs)
            pending[key] = row
        candidates.sort(key=lambda obs: obs.dimension_key)
        Observation.objects.bulk_create(candidates, ignore_conflicts=True)
        locked = (
            Observation.objects.filter(dimension_key__in=pending)
            .select_for_update(of=("self",))
            .select_related("current_version__publication")
            .order_by("dimension_key")
        )
        versions = []
        changed = []
        for obs in locked:
            last = obs
            version = _version(obs, pending.pop(obs.dimension_key), publication, user, method)
            if version is None:
                unchanged += 1
            else:
                versions.append(version)
                changed.append(obs)
        if pending:
            raise ValidationError("Не все наблюдения удалось сопоставить.")
        if versions:
            ObservationVersion.objects.bulk_create(versions)
            for obs, version in zip(changed, versions, strict=True):
                obs.current_version = version
            Observation.objects.bulk_update(changed, ["current_version"])
            ManualCorrection.objects.filter(observation__in=changed, active=True).update(
                conflict=True
            )
            created += len(changed)
    return last, created, unchanged


def upsert_observation(record, publication=None, user=None, method="auto", *, indicator=None):
    if method in ("manual", "gpt"):
        require_editor(user)
    code = record.get("indicator_code") or record.get("indicator_key")
    if indicator is None or indicator.code != code:
        indicator = Indicator.objects.select_related("question").get(code=code)
    obs, created, _ = write_observations([record], {code: indicator}, publication, user, method)
    return obs, bool(created)


@transaction.atomic
def apply_correction(obs, value, data_state, reason, user):
    require_editor(user)
    expected_version = obs.current_version_id
    obs = Observation.objects.select_for_update().get(pk=obs.pk)
    if obs.current_version_id != expected_version:
        raise ValidationError("Источник обновился. Сверьте значение и единицу измерения.")
    if not obs.current_version:
        raise ValidationError("Нет исходной версии.")
    if not str(reason).strip():
        raise ValidationError("Укажите обоснование поправки.")
    value = decimal_or_none(value)
    if data_state not in ["value", "missing", "na"] or (
        (data_state == "value") != (value is not None)
    ):
        raise ValidationError("Проверьте число и состояние данных.")
    obs.corrections.filter(active=True).update(
        active=False,
        resolved_by=user,
        resolved_at=timezone.now(),
        resolution="Заменена новой ручной поправкой",
    )
    return ManualCorrection.objects.create(
        observation=obs,
        based_on=obs.current_version,
        value=value,
        data_state=data_state,
        reason=reason,
        created_by=user,
    )


@transaction.atomic
def resolve_correction(correction, choice, reason, user, *, expected_version=None):
    require_editor(user)
    if choice not in ["source", "correction"] or not reason.strip():
        raise ValidationError("Нужны решение и обоснование.")
    # Match the lock order used by imports. Compare units before changing based_on.
    obs = Observation.objects.select_for_update().get(pk=correction.observation_id)
    if expected_version is not None and obs.current_version_id != expected_version:
        raise ValidationError("Источник обновился. Сверьте значение и единицу измерения.")
    try:
        correction = ManualCorrection.objects.select_for_update().get(pk=correction.pk, active=True)
    except ManualCorrection.DoesNotExist:
        raise ValidationError("Поправка уже изменена. Обновите страницу.") from None
    if choice == "correction" and correction.unit_conflict(obs.current_version):
        raise ValidationError(
            "Единица измерения изменилась. Выберите источник или внесите новую поправку."
        )
    correction.active = choice == "correction"
    correction.conflict = False
    correction.resolution = reason
    correction.resolved_by = user
    correction.resolved_at = timezone.now()
    if correction.active:
        correction.based_on = obs.current_version
    correction.save()
    return correction


@transaction.atomic
def review_observation(obs, reason, user):
    require_editor(user)
    if not reason.strip():
        raise ValidationError("Укажите обоснование проверки и решение по замечаниям.")
    expected_version = obs.current_version_id
    obs = Observation.objects.select_for_update().get(pk=obs.pk)
    if obs.current_version_id != expected_version:
        raise ValidationError("Источник обновился. Сверьте значение и единицу измерения.")
    v = obs.current_version
    if not v:
        raise ValidationError("Нет исходной версии.")
    provenance = {
        **v.provenance,
        "_source_hash": v.provenance.get("_source_hash", v.content_hash),
        "review": {"author_id": user.pk, "reason": reason, "at": timezone.now().isoformat()},
    }
    new = ObservationVersion.objects.create(
        observation=obs,
        number=v.number + 1,
        value=v.value,
        data_state=v.data_state,
        unit=v.unit,
        numerator=v.numerator,
        denominator=v.denominator,
        base=v.base,
        publication=v.publication,
        publication_date=v.publication_date,
        provenance=provenance,
        method="manual",
        methodology=v.methodology,
        status="verified",
        issues=v.issues,
        content_hash=_hash({"previous": v.content_hash, "review": provenance["review"]}),
        created_by=user,
        reason=reason,
    )
    obs.current_version = new
    obs.save(update_fields=["current_version"])
    return new
