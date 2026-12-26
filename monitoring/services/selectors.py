from collections import defaultdict
from decimal import Decimal
from django.db.models import Q, Prefetch, FilteredRelation
from monitoring.models import Observation, ManualCorrection, Methodology, Indicator
from .periods import normalize_period_filters, _date
from .charts import chart_groups, chart_order, render_chart_groups
from .presentation import clean_public_data, format_source_location, friendly_period
from .reporting_series import OVERVIEW


def display_number(value):
    if value is None:
        return "Нет данных"
    text = format(Decimal(str(value)).normalize(), "f")
    whole, dot, fraction = text.partition(".")
    negative = whole.startswith("-")
    whole = f"{abs(int(whole)):,}".replace(",", " ")
    if negative:
        whole = "-" + whole
    return whole + ("," + fraction if dot else "")


def observation_queryset(filters, section=None, *, observation_ids=None):
    filters = normalize_period_filters(filters)
    qs = Observation.objects.filter(indicator__is_active=True, current_version__isnull=False)
    if observation_ids is not None:
        qs = qs.filter(pk__in=observation_ids)
    section = section or filters.get("section")
    if section:
        qs = qs.filter(indicator__section=section)
    if filters.get("topic"):
        qs = qs.filter(indicator__topics__slug=filters["topic"])
    if filters.get("territory"):
        qs = qs.filter(territory=filters["territory"])
    if filters.get("group"):
        qs = qs.filter(group=filters["group"])
    if filters.get("indicator"):
        qs = qs.filter(indicator__code=filters["indicator"])
    if filters.get("q"):
        qs = qs.filter(
            Q(indicator__name__icontains=filters["q"])
            | Q(answer__icontains=filters["q"])
            | Q(indicator__code__icontains=filters["q"])
        )
    if filters.get("_period_error"):
        return qs.none()
    if filters["period_mode"] in {"year", "quarter"}:
        qs = qs.filter(report_year=filters["period_year"])
        if filters["period_mode"] == "quarter":
            qs = qs.filter(report_quarter=filters["period_quarter"])
    elif filters["period_mode"] == "date":
        if filters.get("start"):
            qs = qs.filter(range_start__gte=_date(filters["start"]))
        if filters.get("end"):
            qs = qs.filter(range_end__lte=_date(filters["end"]))
    quality = filters.get("quality")
    if quality in QUALITY:
        qs = with_quality(qs).filter(quality=quality)
    return qs.order_by("indicator__code", "period_end", "pk")


QUALITY = {
    "verified": "Проверено",
    "pending": "Ждут проверки",
    "missing": "Нет данных",
    "conflict": "Расхождения",
    "na": "Неприменимо",
}


def with_unit_conflict(qs):
    """Match numeric corrections whose original unit differs from the current source."""
    from django.db.models import F

    return with_quality(qs).annotate(
        unit_conflict=Q(applied__pk__isnull=False, applied__data_state="value")
        & ~Q(applied__based_on__unit=F("current_version__unit"))
    )


def with_quality(qs):
    from django.db.models import Case, CharField, Value, When
    from django.db.models.functions import Coalesce

    # At most one active correction per observation (one_active_correction).
    return qs.annotate(
        applied=FilteredRelation("corrections", condition=Q(corrections__active=True)),
        effective_state=Coalesce("applied__data_state", "current_version__data_state"),
    ).annotate(
        quality=Case(
            When(
                Q(applied__conflict=True) | Q(current_version__status="conflict"),
                then=Value("conflict"),
            ),
            When(effective_state="missing", then=Value("missing")),
            When(effective_state="na", then=Value("na")),
            default="current_version__status",
            output_field=CharField(),
        )
    )


def detailed(qs):
    return qs.select_related(
        "indicator",
        "current_version__publication__source",
        "current_version__methodology",
        "question_version",
        "wave",
    ).prefetch_related(
        "indicator__topics",
        Prefetch(
            "corrections",
            queryset=ManualCorrection.objects.filter(active=True)
            .select_related("based_on")
            .only("observation_id", "value", "data_state", "conflict", "reason", "based_on__unit"),
        ),
    )


def filtered_observations(filters, section=None, *, observation_ids=None):
    qs = observation_queryset(filters, section, observation_ids=observation_ids)
    return serialize_observations(detailed(qs))


def effective_measurement(version, correction):
    if correction is None:
        return version.value, version.data_state, False
    if correction.unit_conflict(version):
        return None, "missing", True
    return correction.value, correction.data_state, False


def serialize_observations(observations):
    rows = []
    for obs in observations:
        v = obs.current_version
        if not v:
            continue
        corrections = list(obs.corrections.all())
        c = corrections[0] if corrections else None
        value, state, unit_conflict = effective_measurement(v, c)
        issues = list(v.issues)
        if unit_conflict:
            issues.append(
                f"Единица изменилась с «{c.based_on.unit}» на «{v.unit}». "
                "До сверки ручной поправки значение не приводится."
            )
        elif c and c.conflict:
            issues.append("Применена ручная поправка. Источник обновился после её внесения.")
        publication = v.publication
        provenance = v.provenance or {}
        source_url = (
            provenance.get("url")
            or (publication.url if publication else "")
            or (publication.source.url if publication else "")
        )
        source_url = source_url if str(source_url).startswith(("https://", "http://")) else ""
        source_name = (
            publication.source.name if publication else provenance.get("label") or "Ручная запись"
        )
        source_detail = format_source_location(provenance, separator=" · ")
        status = "conflict" if unit_conflict or (c and c.conflict) else v.status
        topics = [{"slug": t.slug, "name": t.name} for t in obs.indicator.topics.all()]
        rows.append(
            {
                "id": obs.pk,
                "indicator_id": obs.indicator_id,
                "indicator_code": obs.indicator.code,
                "indicator_name": obs.indicator.name,
                "section": obs.indicator.section,
                "section_label": obs.indicator.get_section_display(),
                "topics": topics,
                "topics_display": ", ".join(t["name"] for t in topics),
                "value": str(value) if value is not None else None,
                "original_value": str(v.value) if v.value is not None else None,
                "unit_conflict": unit_conflict,
                "value_display": "Сверьте единицы"
                if unit_conflict
                else display_number(value)
                if state == "value"
                else ("Неприменимо" if state == "na" else "Нет данных"),
                "data_state": state,
                "unit": v.unit,
                "territory": obs.territory,
                "period_start": obs.period_start.isoformat() if obs.period_start else None,
                "period_end": obs.period_end.isoformat() if obs.period_end else None,
                "period_label": obs.period_label,
                "period_kind": obs.period_kind,
                "period_kind_label": obs.get_period_kind_display(),
                "group": obs.group,
                "answer": obs.answer,
                "numerator": str(v.numerator) if v.numerator is not None and not c else None,
                "denominator": str(v.denominator) if v.denominator is not None and not c else None,
                "base": v.base,
                "source_name": source_name,
                "source_url": source_url,
                "source_detail": source_detail,
                "publication_id": publication.pk if publication else None,
                "publication_date": (
                    v.publication_date or (publication.published_at if publication else None)
                ).isoformat()
                if (v.publication_date or (publication.published_at if publication else None))
                else None,
                "loaded_at": v.created_at.isoformat(),
                "last_checked": publication.source.last_checked.isoformat()
                if publication and publication.source.last_checked
                else None,
                "provenance": provenance,
                "status": status,
                "status_label": {
                    "pending": "Ждёт проверки",
                    "verified": "Проверено",
                    "conflict": "Расхождение",
                }[status],
                "status_class": {"pending": "warning", "verified": "success", "conflict": "danger"}[
                    status
                ],
                "has_correction": bool(c),
                "correction_id": c.pk if c else None,
                "correction_reason": c.reason if c else "",
                "correction_conflict": c.conflict if c else False,
                "version_id": v.pk,
                "observation_version_id": v.pk,
                "version_number": v.number,
                "method_version_id": v.methodology_id,
                "method": v.get_method_display(),
                "issues": issues,
                "question_version_id": obs.question_version_id,
                "wave_id": obs.wave_id,
            }
        )
    return clean_public_data(rows)


def weighted_accuracy(rows):
    results = [r for r in rows if r["section"] == "fintest"]
    if any(r.get("status") == "conflict" or r.get("correction_conflict") for r in results):
        return {
            "value": None,
            "limitation": "Сначала разрешите расхождения: конфликтующие результаты не агрегируются.",
        }
    usable = [r for r in results if r.get("data_state") == "value"]
    if not usable:
        return {"value": None, "limitation": "Нет результатов финтеста для выбранных фильтров."}
    if len({r["territory"] for r in usable}) > 1:
        return {
            "value": None,
            "limitation": "Для сводной доли выберите одну территорию: пересечение совокупностей не подтверждено.",
        }
    if len({r["group"] for r in usable}) > 1:
        return {"value": None, "limitation": "Для сводной доли выберите одну группу респондентов."}
    question_versions = defaultdict(set)
    for r in usable:
        question_versions[r["indicator_code"]].add(r.get("question_version_id"))
    if any(len(v) > 1 for v in question_versions.values()):
        return {
            "value": None,
            "limitation": "Разные версии одного вопроса не объединяются без подтверждения сопоставимости.",
        }
    if any(r.get("numerator") is None or r.get("denominator") is None for r in usable):
        return {
            "value": None,
            "limitation": "Сводная точная доля недоступна: нужны исходные количества правильных ответов и всех ответов. Опубликованные округлённые проценты не восстанавливают числитель.",
        }
    dimensions = defaultdict(list)
    for r in usable:
        dimensions[
            (
                r["indicator_code"],
                r.get("question_version_id"),
                r["territory"],
                r["group"],
                r["answer"],
            )
        ].append(r)
    for group in dimensions.values():
        periods = sorted([(r["period_start"], r["period_end"]) for r in group], key=str)
        if any(not a or not b for a, b in periods):
            return {"value": None, "limitation": "Периоды требуют уточнения."}
        for (a, b), (c, d) in zip(periods, periods[1:]):
            if c <= b:
                return {
                    "value": None,
                    "limitation": "Пересекающиеся периоды одного вопроса не суммируются.",
                }
    den = sum(Decimal(r["denominator"]) for r in usable)
    if den <= 0:
        return {"value": None, "limitation": "Нулевой знаменатель: сводная доля неприменима."}
    result = sum(Decimal(r["numerator"]) for r in usable) / den * 100
    return {
        "value": str(result),
        "display": display_number(round(result, 2)),
        "numerator": str(sum(Decimal(r["numerator"]) for r in usable)),
        "denominator": str(den),
        "limitation": "",
    }


def chart_rows(qs):
    """One projection for charts and formula inputs, including the active correction."""
    values = with_unit_conflict(qs).values(
        "id",
        "wave_id",
        "question_version_id",
        "territory",
        "period_start",
        "period_end",
        "period_label",
        "period_kind",
        "group",
        "answer",
        "indicator__code",
        "indicator__name",
        "indicator__section",
        "current_version_id",
        "current_version__unit",
        "current_version__status",
        "current_version__value",
        "current_version__numerator",
        "current_version__denominator",
        "current_version__publication__source__name",
        "current_version__publication__source__url",
        "current_version__publication__url",
        "current_version__provenance",
        "applied__pk",
        "applied__value",
        "applied__conflict",
        "unit_conflict",
        "effective_state",
    )
    for entry in values.iterator(chunk_size=1000):
        corrected = entry["applied__pk"] is not None
        value = entry["applied__value"] if corrected else entry["current_version__value"]
        conflict = entry["unit_conflict"]
        provenance = entry["current_version__provenance"] or {}
        yield {
            "id": entry["id"],
            "wave_id": entry["wave_id"],
            "version_id": entry["current_version_id"],
            "formula_id": provenance.get("formula_id"),
            "indicator_code": entry["indicator__code"],
            "indicator_name": entry["indicator__name"],
            "section": entry["indicator__section"],
            "unit": entry["current_version__unit"],
            "territory": entry["territory"],
            "period_start": entry["period_start"].isoformat() if entry["period_start"] else None,
            "period_end": entry["period_end"].isoformat() if entry["period_end"] else None,
            "period_label": friendly_period(entry["period_label"]),
            "period_kind": entry["period_kind"],
            "group": entry["group"],
            "answer": entry["answer"],
            "question_version_id": entry["question_version_id"],
            "value": None if conflict else value,
            "data_state": "missing" if conflict else entry["effective_state"],
            "status": "conflict"
            if conflict or entry["applied__conflict"]
            else entry["current_version__status"],
            "numerator": None if corrected else entry["current_version__numerator"],
            "denominator": None if corrected else entry["current_version__denominator"],
            "source_name": entry["current_version__publication__source__name"]
            or provenance.get("label")
            or "Ручная запись",
            "source_url": provenance.get("url")
            or entry["current_version__publication__url"]
            or entry["current_version__publication__source__url"]
            or "",
        }


INLINE_CHART_LIMIT = 200


def chart_gallery(points, chart_number):
    from django.core.paginator import Paginator

    groups = sorted(chart_groups(points), key=chart_order)
    page = Paginator(groups, 4).get_page(chart_number)
    page.object_list = clean_public_data(
        [
            {k: v for k, v in chart.items() if k != "rows"}
            for chart in render_chart_groups(page.object_list)
        ]
    )
    return {"chart_page": page, "charts": page.object_list}


def latest_overview():
    """One verified Moscow value per headline series, irrespective of its cadence."""
    from django.db.models import F

    series = Q()
    for code, (source, _) in OVERVIEW.items():
        series |= Q(indicator__code=code, indicator__source__bootstrap_key=source)
    latest = (
        with_unit_conflict(observation_queryset({}, section="statistics"))
        .filter(
            series,
            territory="Москва",
            group="",
            answer="",
            period_end__isnull=False,
            current_version__publication__source_id=F("indicator__source_id"),
            current_version__publication__url__startswith="https://",
            quality="verified",
            effective_state="value",
            unit_conflict=False,
        )
        .order_by("indicator__code", "-period_end", "-pk")
        .distinct("indicator__code")
    )
    rows = {r["indicator_code"]: r for r in serialize_observations(detailed(latest))}
    return [
        {
            **rows[code],
            "title": title,
            "period_label": friendly_period(rows[code]["period_label"]),
        }
        for code, (_, title) in OVERVIEW.items()
        if code in rows
    ]


def dashboard_payload(filters, section=None, *, page_number=None, chart_number=None):
    from django.core.paginator import Paginator
    from django.db.models import Count
    from urllib.parse import urlencode

    filters = normalize_period_filters(filters)
    unfiltered = {k: v for k, v in filters.items() if k != "quality"}
    base = observation_queryset(unfiltered, section)
    quality = filters.get("quality")
    statuses = with_quality(base)
    totals = dict(statuses.order_by().values_list("quality").annotate(total=Count("pk")))
    selection = statuses.filter(quality=quality) if quality in QUALITY else base
    awaiting = []
    # Quarterly expectations apply to the indicator, not to individual respondent groups.
    if (
        filters["period_mode"] == "quarter"
        and not filters.get("_period_error")
        and not filters.get("q")
        and not filters.get("group")
    ):
        expected = Indicator.objects.filter(is_active=True, quarterly_expected=True)
        for key, field in (
            ("indicator", "code"),
            ("section", "section"),
            ("topic", "topics__slug"),
        ):
            if filters.get(key):
                expected = expected.filter(**{field: filters[key]})
        if filters.get("territory"):
            expected = expected.filter(
                Q(source__territory=filters["territory"]) | Q(source__isnull=True)
            )
        awaiting = expected.exclude(pk__in=base.order_by().values("indicator_id")).select_related(
            "source"
        )
    page = Paginator(detailed(selection), 50).get_page(page_number)
    rows = serialize_observations(page.object_list)
    for row in rows:
        row["period_label"] = friendly_period(row["period_label"])
    page.object_list = rows
    # A register page needs only its 50 observations. Keep the small-selection
    # fallback and explicit chart pagination available without JavaScript.
    defer_charts = chart_number is None and page.paginator.count > INLINE_CHART_LIMIT
    points = chart_rows(selection)
    accuracy = {}
    if section == "fintest":
        points = list(points)
        accuracy = weighted_accuracy(points)
    gallery = (
        {"chart_page": None, "charts": []} if defer_charts else chart_gallery(points, chart_number)
    )
    choices = []
    for key, label in [("all", "Все записи"), *QUALITY.items()]:
        count = totals.get(key, 0) if key != "all" else sum(totals.values())
        params = dict(unfiltered)
        if key != "all":
            params["quality"] = key
        if count or key == quality or key == "all":
            choices.append(
                {
                    "label": label,
                    "count": count,
                    "active": (quality or "all") == key,
                    "query": urlencode({k: v for k, v in params.items() if not k.startswith("_")}),
                }
            )
    warnings = [filters["_period_error"]] if filters.get("_period_error") else []
    if section == "irfk" and not Methodology.objects.filter(approved=True, code="irfk").exists():
        warnings.append(
            "Полный ИРФК не рассчитан: необходимы согласованная версия методики и полный набор компонентов."
        )
    return {
        "rows": rows,
        "page_obj": page,
        "stats": {"observations": page.paginator.count},
        **gallery,
        "defer_charts": defer_charts,
        "warnings": warnings,
        "accuracy": accuracy,
        "quality_choices": choices,
        "awaiting": awaiting,
        "total_count": sum(totals.values()),
        "selected_quality": QUALITY.get(quality),
        "limitation": "Возрастные срезы появятся при загрузке соответствующих групп респондентов."
        if section == "sociology" and not selection.filter(group__icontains="возраст").exists()
        else "",
    }
