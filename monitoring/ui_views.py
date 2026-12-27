"""Authenticated Russian workspace; observation writes go through domain services."""

import json
from urllib.parse import urlencode
from functools import wraps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from .services.workers import next_due
from .services.calculations import recompute_formulas
from .observation_actions import process_action
from .permissions import require_source_files
from django.http import JsonResponse, UnreadablePostError
from .services.periods import normalize_period_filters, period_label_for_filters
from .services.presentation import clean_public_data, clean_public_text
from .services.charts import build_chart_specs
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from .models import (
    Indicator,
    Observation,
    Source,
    Topic,
    TopicAlias,
    ImportBatch,
    LoadRun,
    DataIssue,
    ReportSnapshot,
    SECTIONS,
)
from .forms import (
    IndicatorForm,
    ObservationForm,
    SourceForm,
    ImportForm,
    TopicForm,
    TopicAliasForm,
    GptForm,
)
from .services.observations import require_editor, upsert_observation
from .services.selectors import (
    filtered_observations,
    chart_gallery,
    chart_rows,
    dashboard_payload,
    latest_overview,
    observation_queryset,
    with_quality,
    with_unit_conflict,
    QUALITY,
)


def viewer_required(view):
    @wraps(view)
    @login_required
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser and not request.user.has_perm(
            "monitoring.view_observation"
        ):
            raise PermissionDenied(
                "Для доступа нужна роль просмотра, редактирования или администрирования."
            )
        return view(request, *args, **kwargs)

    return wrapped


def editor_required(view):
    @wraps(view)
    @login_required
    def wrapped(request, *args, **kwargs):
        require_editor(request.user)
        return view(request, *args, **kwargs)

    return wrapped


def _permission(request, name):
    if not request.user.is_superuser and not request.user.has_perm("monitoring." + name):
        raise PermissionDenied("Недостаточно прав для изменения этого справочника.")


def _filters(data):
    allowed = [
        "q",
        "quality",
        "topic",
        "territory",
        "group",
        "start",
        "end",
        "section",
        "indicator",
        "period_mode",
        "period_year",
        "period_quarter",
        "period",
        "year",
        "quarter",
    ]
    return normalize_period_filters(
        {key: str(data.get(key, "")).strip() for key in allowed if str(data.get(key, "")).strip()}
    )


def _filter_context(filters):
    years = set(range(2024, timezone.localdate().year + 2))
    years.update(
        Observation.objects.filter(indicator__is_active=True, report_year__isnull=False)
        .order_by()
        .values_list("report_year", flat=True)
        .distinct()
    )
    return {
        "period_caption": period_label_for_filters(filters),
        "selected_quality": QUALITY.get(filters.get("quality")),
        "filters": filters,
        "has_filters": any(
            v and not (k == "period_mode" and v == "all") for k, v in filters.items()
        ),
        "topics": Topic.objects.all(),
        "period_years": sorted(years, reverse=True),
        "respondent_groups": observation_queryset({}, filters.get("section"))
        .exclude(group="")
        .values_list("group", flat=True)
        .order_by("group")
        .distinct(),
        "territories": Observation.objects.filter(indicator__is_active=True)
        .values_list("territory", flat=True)
        .distinct()
        .order_by("territory"),
    }


def _error_text(error):
    if isinstance(error, ValidationError):
        return "; ".join(error.messages)
    return str(error)


@viewer_required
def dashboard(request, section=None):
    if section and section not in dict(SECTIONS):
        from django.http import Http404

        raise Http404("Раздел не найден.")
    filters = _filters(request.GET)
    if section:
        filters["section"] = section
    chart_query = request.GET.copy()
    chart_query.pop("chart_page", None)
    chart_query.pop("chart_fragment", None)
    if request.GET.get("chart_fragment") == "1":
        points = chart_rows(observation_queryset(filters, section))
        return render(
            request,
            "monitoring/includes/chart_gallery.html",
            {
                **chart_gallery(points, request.GET.get("chart_page")),
                "chart_pagination_query": chart_query.urlencode(),
            },
        )
    payload = dashboard_payload(
        filters,
        section,
        page_number=request.GET.get("page"),
        chart_number=request.GET.get("chart_page"),
    )
    rows = payload["rows"]
    page = payload["page_obj"]
    table_query = request.GET.copy()
    table_query.pop("page", None)
    context = {
        **payload,
        **_filter_context(filters),
        "active": section or "dashboard",
        "page_title": dict(SECTIONS).get(section, "Обзор мониторинга"),
        "dashboard_has_filters": any(
            v and not (k == "period_mode" and v == "all")
            for k, v in filters.items()
            if k != "section" or not section
        ),
        "rows": page.object_list,
        "page_obj": page,
        "pagination_query": table_query.urlencode(),
        "chart_pagination_query": chart_query.urlencode(),
        "report_query": urlencode({k: v for k, v in filters.items() if not k.startswith("_")}),
    }
    if not rows and not section and not context["dashboard_has_filters"]:
        context["has_official_sources"] = bool(_official_sources())
    if rows and section in (None, "statistics") and not context["dashboard_has_filters"]:
        context["latest_values"] = latest_overview()
    if section == "fintest":
        accuracy = payload.get("accuracy", {})
        context["limitation"] = accuracy.get("limitation") or (
            "Сводная доля правильных ответов: "
            + str(accuracy.get("display", ""))
            + " %. Расчёт по точным числителям и знаменателям."
        )
    if section == "quiz" and not rows:
        context["limitation"] = (
            "Источник онлайн-зачёта пока не предоставлен. Добавьте опубликованные результаты вручную или импортируйте согласованную выгрузку."
        )
    return render(request, "monitoring/dashboard.html", context)


@viewer_required
def observation_detail(request, pk):
    obs = get_object_or_404(
        Observation.objects.select_related(
            "indicator", "current_version__publication__source", "question_version", "wave__study"
        ),
        pk=pk,
        indicator__is_active=True,
    )
    if request.method == "POST":
        require_editor(request.user)
    active_correction = (
        obs.corrections.filter(active=True).select_related("created_by", "based_on").first()
    )
    success, correction_form, resolution_form = process_action(request, obs, active_correction)
    if success:
        return redirect("monitoring:observation_detail", pk=pk)
    rows = filtered_observations({}, observation_ids=[obs.pk])
    row = next((r for r in rows if r["id"] == obs.pk), None)
    return render(
        request,
        "monitoring/observation_detail.html",
        {
            "active": obs.indicator.section,
            "observation": obs,
            "row": row,
            "versions": obs.versions.select_related(
                "created_by", "publication__source", "methodology"
            ),
            "corrections": obs.corrections.select_related(
                "created_by", "resolved_by", "based_on"
            ).order_by("-created_at"),
            "active_correction": active_correction,
            "correction_form": correction_form,
            "resolution_form": resolution_form,
            "provenance_text": json.dumps(
                clean_public_data(obs.current_version.provenance), ensure_ascii=False, indent=2
            )
            if obs.current_version
            else "",
        },
    )


@editor_required
def observation_create(request):
    form = ObservationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        r = dict(form.cleaned_data)
        r["indicator_code"] = r.pop("indicator").code
        question = r.pop("question_version", None)
        wave = r.pop("wave", None)
        if question:
            r["question_version_id"] = question.pk
        if wave:
            r["wave_id"] = wave.pk
        r["provenance"] = {
            "url": r.pop("source_url", ""),
            "detail": r.pop("source_detail", ""),
            "label": "Ручной ввод",
        }
        r["status"] = "pending"
        try:
            with transaction.atomic():
                obs, changed = upsert_observation(r, user=request.user, method="manual")
                recompute_formulas({obs.indicator.code})
            messages.success(
                request,
                "Наблюдение сохранено."
                if changed
                else "Такое наблюдение уже сохранено; дубль не создан.",
            )
            return redirect("monitoring:observation_detail", pk=obs.pk)
        except (ValidationError, Indicator.DoesNotExist) as exc:
            form.add_error(None, _error_text(exc))
    return render(
        request,
        "monitoring/form.html",
        {
            "form": form,
            "page_title": "Добавить наблюдение",
            "page_description": "Укажите опубликованное значение, период и источник. История изменений сохранится.",
            "active": "dashboard",
            "back_url": reverse("monitoring:dashboard"),
        },
    )


@editor_required
def indicator_edit(request, pk=None):
    _permission(request, "change_indicator" if pk else "add_indicator")
    instance = get_object_or_404(Indicator, pk=pk, is_active=True) if pk else None
    form = IndicatorForm(request.POST or None, instance=instance)
    if instance and instance.observations.exists():
        form.fields["code"].disabled = True
        form.fields["code"].help_text = "Код показателя с наблюдениями сохраняется постоянным."
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Паспорт показателя сохранён.")
        return redirect(reverse("monitoring:sources") + "?tab=indicators")
    return render(
        request,
        "monitoring/form.html",
        {
            "form": form,
            "page_title": "Паспорт показателя" if pk else "Новый показатель",
            "page_description": "Определение, единицы и тематические связи хранятся отдельно от значений.",
            "active": "sources",
            "back_url": reverse("monitoring:sources") + "?tab=indicators",
        },
    )


def _official_sources(sources=None):
    """Keep disabled, manual and custom connections out of a bulk refresh."""
    from .services.adapters import PILOT_SOURCES

    specs = {spec["adapter"]: spec for spec in PILOT_SOURCES}
    if sources is None:
        sources = Source.objects.filter(bootstrap_key__in=list(specs))
    return [
        source
        for source in sources
        if source.enabled
        and source.frequency != "manual"
        and source.bootstrap_key in specs
        and source.bootstrap_key == source.adapter
        and source.publications_url == specs[source.adapter]["publications_url"]
        and source.url == specs[source.adapter]["url"]
        and not source.import_block_reason
    ]


@require_POST
@editor_required
def refresh_official(request):
    from .services.workers import enqueue_source

    with transaction.atomic():
        sources = _official_sources(
            Source.objects.select_for_update().filter(bootstrap_key__isnull=False).order_by("pk")
        )
        for source in sources:
            enqueue_source(source, user=request.user)
    if not sources:
        messages.warning(request, "Нет активных официальных источников. Проверьте подключения.")
        return redirect("monitoring:sources")
    messages.success(
        request, f"Источников на проверке — {len(sources)}. Результаты появятся в журнале."
    )
    return redirect(reverse("monitoring:sources") + "?tab=logs")


@viewer_required
def sources(request):
    tab = request.GET.get("tab", "sources")
    if tab not in ["sources", "indicators", "topics", "issues", "logs"]:
        tab = "sources"
    page = request.GET.get("page")
    context = {
        "active": "sources",
        "tab": tab,
        "source_count": Source.objects.count(),
        "issue_count": DataIssue.objects.filter(resolved=False).count(),
    }
    if tab == "sources":
        context["sources"] = Source.objects.all()
        context["official_count"] = len(_official_sources(context["sources"]))
    elif tab == "indicators":
        search = request.GET.get("q", "").strip()
        indicators = (
            Indicator.objects.filter(is_active=True)
            .select_related("source")
            .prefetch_related("topics")
            .order_by("section", "code", "pk")
        )
        if search:
            indicators = indicators.filter(Q(code__icontains=search) | Q(name__icontains=search))
        context["indicator_search"] = search
        context["indicators"] = Paginator(indicators, 50).get_page(page)
    elif tab == "topics":
        context["topics"] = Topic.objects.prefetch_related("aliases")
        context["aliases"] = TopicAlias.objects.select_related("topic")
    elif tab == "issues":
        issues = DataIssue.objects.select_related("indicator", "resolved_by").order_by(
            "resolved", "-pk"
        )
        severity = request.GET.get("severity", "")
        if severity in ("info", "warning", "error"):
            issues = issues.filter(severity=severity)
        issue_page = Paginator(issues, 50).get_page(page)
        for issue in issue_page.object_list:
            issue.description = clean_public_text(issue.description)
            issue.references = clean_public_data(issue.references)
        context.update(issues=issue_page, severity=severity)
    else:
        runs = LoadRun.objects.select_related("source", "requested_by").order_by(
            "-created_at", "-pk"
        )
        context["runs"] = Paginator(runs, 50).get_page(page)
        context["checking_sources"] = any(
            run.status in ("queued", "running", "retry") for run in context["runs"]
        )
    return render(request, "monitoring/sources.html", context)


@editor_required
def source_edit(request, pk=None):
    _permission(request, "change_source" if pk else "add_source")
    if request.method == "POST":
        with transaction.atomic():
            instance = (
                get_object_or_404(Source.objects.select_for_update(no_key=True), pk=pk)
                if pk
                else None
            )
            form = SourceForm(request.POST, instance=instance)
            if form.is_valid():
                source = form.save(commit=False)
                changes = set(form.changed_data)
                schedule_fields = {
                    "enabled",
                    "frequency",
                    "schedule_day",
                    "schedule_time",
                    "timezone",
                }
                if not source.enabled or source.frequency == "manual":
                    if source.next_due is not None:
                        source.next_due = None
                        changes.add("next_due")
                elif not pk or changes & schedule_fields:
                    source.next_due = next_due(source)
                    changes.add("next_due")
                source.save(update_fields=changes if pk else None)
                messages.success(request, "Источник и параметры проверки сохранены.")
                return redirect("monitoring:sources")
    else:
        instance = get_object_or_404(Source, pk=pk) if pk else None
        form = SourceForm(instance=instance)
    return render(
        request,
        "monitoring/form.html",
        {
            "form": form,
            "page_title": "Настройка источника" if pk else "Новый источник",
            "page_description": "Адрес, загрузчик и расписание проверки. Состояние загрузки доступно в журнале.",
            "active": "sources",
            "back_url": reverse("monitoring:sources"),
        },
    )


@require_POST
@editor_required
def enqueue_source(request, pk):
    from .services.workers import enqueue_source as enqueue

    source = get_object_or_404(Source, pk=pk)
    try:
        enqueue(source, user=request.user)
        messages.success(
            request, "Проверка добавлена в очередь. Результат появится в журнале обновлений."
        )
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
        return redirect(reverse("monitoring:sources") + f"#source-{source.pk}")
    return redirect(reverse("monitoring:sources") + "?tab=logs")


@editor_required
def topic_edit(request, pk=None):
    _permission(request, "change_topic" if pk else "add_topic")
    form = TopicForm(request.POST or None, instance=get_object_or_404(Topic, pk=pk) if pk else None)
    if pk:
        form.fields["slug"].disabled = True
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Тематическая рубрика сохранена.")
        return redirect(reverse("monitoring:sources") + "?tab=topics")
    return render(
        request,
        "monitoring/form.html",
        {
            "form": form,
            "page_title": "Тематическая рубрика",
            "active": "sources",
            "back_url": reverse("monitoring:sources") + "?tab=topics",
        },
    )


@editor_required
def alias_create(request):
    _permission(request, "add_topicalias")
    form = TopicAliasForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Вариант названия сопоставлен с канонической темой.")
        return redirect(reverse("monitoring:sources") + "?tab=topics")
    return render(
        request,
        "monitoring/form.html",
        {
            "form": form,
            "page_title": "Соответствие названий тем",
            "active": "sources",
            "back_url": reverse("monitoring:sources") + "?tab=topics",
        },
    )


@require_POST
@editor_required
@transaction.atomic
def resolve_issue(request, pk):
    issue = get_object_or_404(DataIssue.objects.select_for_update(), pk=pk)
    if issue.resolved:
        messages.info(request, "Решение уже сохранено.")
        return redirect(reverse("monitoring:sources") + "?tab=issues")
    reason = request.POST.get("resolution", "").strip()
    if not reason:
        messages.error(request, "Для закрытия вопроса необходимо обоснование.")
    else:
        issue.resolved = True
        issue.resolution = reason
        issue.resolved_by = request.user
        issue.resolved_at = timezone.now()
        issue.save(update_fields=["resolved", "resolution", "resolved_by", "resolved_at"])
        messages.success(
            request, "Решение по вопросу проверки сохранено. Значения наблюдений не изменены."
        )
    return redirect(reverse("monitoring:sources") + "?tab=issues")


@viewer_required
def imports(request):
    source_id = request.GET.get("source", "")
    selected_source = None
    if source_id.isascii() and source_id.isdecimal() and len(source_id) <= 18:
        selected_source = Source.objects.exclude(adapter="folder").filter(pk=source_id).first()
    initial = {"kind": "source", "source": selected_source} if selected_source else {}
    form = ImportForm(request.POST or None, request.FILES or None, initial=initial)
    if request.method == "POST":
        require_editor(request.user)
        require_source_files(request.user)
        if form.is_valid():
            from .services.importer import create_preview

            try:
                kind = form.cleaned_data["kind"]
                batch = create_preview(
                    form.cleaned_data["file"],
                    request.user,
                    enqueue=True,
                    kind="registry" if kind == "registry" else "generic",
                    source=form.cleaned_data["source"] if kind == "source" else None,
                )
                return redirect("monitoring:import_detail", pk=batch.pk)
            except ValidationError as exc:
                form.add_error(None, _error_text(exc))
    return render(
        request,
        "monitoring/imports.html",
        {
            "active": "imports",
            "form": form,
            "selected_source": selected_source,
            "batches": Paginator(
                ImportBatch.objects.select_related("source", "created_by")
                .defer("preview")
                .order_by("-created_at", "-pk"),
                50,
            ).get_page(request.GET.get("page")),
        },
    )


@viewer_required
def import_detail(request, pk):
    require_source_files(request.user)
    batch = get_object_or_404(
        ImportBatch.objects.select_related("source", "created_by", "publication"), pk=pk
    )
    if request.method == "POST":
        require_editor(request.user)
        if request.POST.get("action") == "confirm":
            from .services.importer import queue_confirmation

            try:
                if queue_confirmation(batch, request.user):
                    messages.success(
                        request, "Импорт поставлен в очередь. Результат появится на этой странице."
                    )
                return redirect("monitoring:import_detail", pk=pk)
            except ValidationError as exc:
                messages.error(request, _error_text(exc))
    preview = batch.preview or {}
    preview = clean_public_data(preview)
    observations = preview.get("observations", [])
    issues = preview.get("issues", [])
    issue_messages = {
        issue.get("key") or issue.get("code"): issue.get("message") or issue.get("description")
        for issue in issues
        if isinstance(issue, dict)
    }
    indicators = {
        i.get("key") or i.get("code"): i.get("name") for i in preview.get("indicators", [])
    }
    rows = []
    count = (
        preview.get("summary", {}).get("observations", 0)
        if preview.get("paged")
        else len(observations)
    )
    preview_page = Paginator(range(count), 100).get_page(request.GET.get("page"))
    if preview.get("paged"):
        page_data = (
            batch.pages.filter(number=preview_page.number).values_list("rows", flat=True).first()
        )
        preview_page.object_list = clean_public_data(page_data or [])
    else:
        preview_page.object_list = (
            observations[preview_page.start_index() - 1 : preview_page.end_index()] if count else []
        )
    codes = {
        str(row.get("indicator_code") or row.get("indicator_key") or "")
        for row in preview_page
        if isinstance(row, dict)
    }
    names = dict(
        Indicator.objects.filter(is_active=True, code__in=codes).values_list("code", "name")
    )
    for i, raw in enumerate(preview_page, preview_page.start_index()):
        row = dict(raw) if isinstance(raw, dict) else {}
        code = str(row.get("indicator_code") or row.get("indicator_key") or "")
        row["indicator_name"] = indicators.get(code) or names.get(code) or code or "Не сопоставлен"
        row["number"] = i
        source = row.get("source") or row.get("provenance") or {}
        if isinstance(source, dict):
            parts = [source.get("file"), source.get("sheet"), source.get("cell")]
            if source.get("page"):
                parts.append(f"стр. {source['page']}")
            row["source_display"] = " · ".join(str(part) for part in parts if part)
            if not row["source_display"] and source:
                row["source_display"] = (
                    source.get("text")
                    or source.get("url")
                    or json.dumps(source, ensure_ascii=False)
                )
        else:
            row["source_display"] = str(source)
        row["issue_display"] = [
            (issue_messages.get(issue) or issue) if isinstance(issue, str) else issue
            for issue in (row["issues"] if isinstance(row.get("issues"), list) else [])
        ]
        rows.append(row)
    return render(
        request,
        "monitoring/import_detail.html",
        {
            "active": "gpt" if batch.kind == "gpt" else "imports",
            "batch": batch,
            "preview": preview,
            "preview_rows": rows,
            "observations_count": count,
            "preview_page": preview_page,
            "rows_limited": False,
            "issue_total": len(issues),
            "issues": issues[:100],
            "errors": preview.get("errors", []),
        },
    )


@viewer_required
def reports(request):
    from .services.report_changes import export_stamp, preview_stamp

    filters = _filters(request.POST if request.method == "POST" else request.GET)
    if request.method == "POST":
        require_editor(request.user)
        rows = filtered_observations(filters)
        from .services.exports import generate_report

        if not rows:
            messages.error(
                request,
                "Для выбранных фильтров нет наблюдений. Измените срез перед выпуском отчёта.",
            )
        elif request.POST.get("selection_stamp") != export_stamp(filters, rows):
            messages.warning(
                request,
                "Состав выборки или версии данных изменились. Проверьте обновлённые данные перед выпуском отчёта.",
            )
        else:
            try:
                generate_report(
                    rows,
                    filters,
                    author=request.user,
                    word_layout=request.POST.get("word_layout", "full"),
                )
                messages.success(
                    request,
                    "Версия отчёта сохранена. Word и Excel содержат зафиксированный срез данных.",
                )
                return redirect("monitoring:reports")
            except (ValidationError, ValueError) as exc:
                messages.error(request, _error_text(exc))
    selection = observation_queryset(filters)
    compare = request.method == "GET" and request.GET.get("compare") == "1"
    previous = (
        ReportSnapshot.objects.filter(filters=filters)
        .order_by("-created_at", "-pk")
        .only("pk", "snapshot" if compare else "created_at")
        .first()
    )
    changes = None
    if compare and previous:
        from .services.report_changes import changes_since

        changes = changes_since(previous, selection, request.GET.get("change_page"))
    report_counts = with_quality(selection).aggregate(
        total=Count("pk"),
        verified=Count("pk", filter=Q(quality="verified")),
        pending=Count("pk", filter=Q(quality="pending")),
        conflicts=Count("pk", filter=Q(quality="conflict")),
    )
    rows_count = report_counts["total"]
    can_publish = request.user.has_perm("monitoring.add_observation")
    scope = [
        dict(SECTIONS).get(filters.get("section")),
        filters.get("indicator"),
        filters.get("territory"),
        filters.get("group"),
        QUALITY.get(filters.get("quality")),
        f"Поиск «{filters['q']}»" if filters.get("q") else "",
    ]
    if filters.get("topic"):
        topic = Topic.objects.filter(slug=filters["topic"]).first()
        scope.append(topic.name if topic else filters["topic"])
    return render(
        request,
        "monitoring/reports.html",
        {
            "active": "reports",
            **_filter_context(filters),
            "rows_count": rows_count,
            "report_counts": report_counts,
            "verified_query": urlencode({**filters, "quality": "verified"}),
            "all_statuses_query": urlencode({k: v for k, v in filters.items() if k != "quality"}),
            "selection_stamp": preview_stamp(filters, selection)
            if can_publish and rows_count
            else "",
            "report_scope": " · ".join(filter(None, scope)),
            "period_error": filters.get("_period_error"),
            "unit_conflict": with_unit_conflict(selection)
            .filter(unit_conflict=True)
            .only("pk")
            .first(),
            "previous": previous,
            "compare": compare,
            "comparison_query": urlencode({**filters, "compare": "1"}),
            "changes": changes,
            "reports": Paginator(
                ReportSnapshot.objects.select_related("created_by")
                .defer("snapshot")
                .order_by("-created_at", "-pk"),
                20,
            ).get_page(request.GET.get("page")),
        },
    )


@viewer_required
def gpt(request):
    configured = settings.OPENAI_ENABLED and bool(settings.OPENAI_API_KEY)
    form = GptForm(request.POST or None, request.FILES or None)
    if request.method == "POST":
        require_editor(request.user)
        require_source_files(request.user)
        if not configured:
            form.add_error(
                None,
                "Для извлечения администратор должен задать OPENAI_API_KEY и OPENAI_MODEL на сервере.",
            )
        elif form.is_valid():
            from .services.gpt import (
                extract_text,
                extract_records,
                ExtractionError,
                ConfigurationError,
            )
            from .services.importer import create_gpt_preview

            try:
                text = form.cleaned_data.get("text") or ""
                uploaded = form.cleaned_data.get("file")
                if uploaded:
                    text = extract_text(uploaded) + (
                        "\n\nДополнительный текст:\n" + text if text else ""
                    )
                catalog = Indicator.objects.filter(is_active=True)
                if form.cleaned_data.get("section"):
                    catalog = catalog.filter(section=form.cleaned_data["section"])
                proposals = extract_records(text, form.cleaned_data["instruction"], catalog)
                batch = create_gpt_preview(proposals, request.user, file=uploaded)
                messages.info(
                    request,
                    "Предложения извлечены. Проверьте каждую запись и вопросы перед подтверждением. В базу наблюдений пока ничего не записано.",
                )
                return redirect("monitoring:import_detail", pk=batch.pk)
            except (ExtractionError, ConfigurationError, ValidationError) as exc:
                form.add_error(None, _error_text(exc))
    return render(
        request,
        "monitoring/gpt.html",
        {
            "active": "gpt",
            "configured": configured,
            "external_enabled": settings.OPENAI_ENABLED,
            "form": form,
            "model_name": settings.OPENAI_MODEL if configured else "",
        },
    )


def csrf_failure(request, reason=""):
    return render(request, "monitoring/csrf_error.html", status=403)


MAX_CHART_SELECTION = 10_000
MAX_CHART_REQUEST_BYTES = 512 * 1024
MAX_OBSERVATION_PK = 2**63 - 1  # Observation uses PostgreSQL's BigAutoField.


def _parse_chart_ids(values):
    if not isinstance(values, list):
        raise ValueError("Ожидался список идентификаторов наблюдений.")
    if len(values) > MAX_CHART_SELECTION:
        raise ValueError("Для диаграмм можно выбрать до 10 000 наблюдений.")

    selected = set()
    for value in values:
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            digits = value.lstrip("0")
            if not digits or len(digits) > len(str(MAX_OBSERVATION_PK)):
                raise ValueError("Некорректный идентификатор наблюдения.")
            value = int(digits)
        if type(value) is not int or not 1 <= value <= MAX_OBSERVATION_PK:
            raise ValueError("Некорректный идентификатор наблюдения.")
        selected.add(value)
    return selected


@viewer_required
@require_http_methods(["GET", "HEAD", "POST"])
def chart_data(request):
    raw_ids = None
    if request.method == "POST":
        if request.content_type != "application/json":
            return JsonResponse(
                {"error": "Отправьте список наблюдений в формате JSON."}, status=415
            )
        try:
            body = request.read(MAX_CHART_REQUEST_BYTES + 1)
            if len(body) > MAX_CHART_REQUEST_BYTES:
                return JsonResponse(
                    {"error": "Список наблюдений превышает допустимый размер."}, status=413
                )
            payload = json.loads(body)
        except (ValueError, RecursionError, UnreadablePostError):
            return JsonResponse(
                {"error": "Не удалось прочитать список наблюдений в формате JSON."}, status=400
            )
        if isinstance(payload, dict):
            raw_ids = payload.get("ids")
    elif query_ids := request.GET.get("ids"):
        raw_ids = [value.strip() for value in query_ids.split(",") if value]

    selected = None
    if request.method == "POST" or raw_ids is not None:
        try:
            selected = _parse_chart_ids(raw_ids)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    filters = _filters(request.GET)
    rows = list(chart_rows(observation_queryset(filters, observation_ids=selected)))
    specs = build_chart_specs(rows, request.GET.get("chart_kind", "auto"))
    return JsonResponse(
        {
            "charts": [
                clean_public_data({key: value for key, value in spec.items() if key != "rows"})
                for spec in specs
            ],
            "observations_count": len(rows),
            "chart_count": len(specs),
            "message": "" if specs else "В этой выборке нет числовых значений для диаграммы.",
        },
        json_dumps_params={"ensure_ascii": False},
    )


@editor_required
def indicator_delete(request, pk):
    _permission(request, "delete_indicator")
    indicator = get_object_or_404(Indicator, pk=pk, is_active=True)
    if request.method == "POST":
        with transaction.atomic():
            indicator.is_active = False
            indicator.deleted_at = timezone.now()
            indicator.deleted_by = request.user
            indicator.save(update_fields=["is_active", "deleted_at", "deleted_by"])
            recompute_formulas({indicator.code})
        messages.success(request, "Показатель удалён из реестра.")
        return redirect(reverse("monitoring:sources") + "?tab=indicators")
    return render(
        request,
        "monitoring/indicator_confirm_delete.html",
        {
            "active": "sources",
            "indicator": indicator,
            "observations_count": indicator.observations.count(),
        },
    )
