"""Mutations for one observation. Each change includes the dependent calculations."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from .forms import CorrectionForm, ResolutionForm
from .models import Observation
from .services.calculations import recompute_formulas
from .services.observations import apply_correction, resolve_correction, review_observation


@transaction.atomic
def correct(obs, form, user):
    data = form.cleaned_data
    apply_correction(obs, data["value"], data["data_state"], data["reason"], user)
    recompute_formulas({obs.indicator.code})


@transaction.atomic
def resolve(obs, form, user, active_correction):
    data = form.cleaned_data
    resolve_correction(
        active_correction,
        data["choice"],
        data["reason"],
        user,
        expected_version=obs.current_version_id,
    )
    recompute_formulas({obs.indicator.code})


@transaction.atomic
def review(obs, reason, user):
    review_observation(obs, reason, user)
    recompute_formulas({obs.indicator.code})


@transaction.atomic
def process_action(request, obs, active_correction):
    action = request.POST.get("action") if request.method == "POST" else None
    correcting = action == "correct"
    resolving = action == "resolve" and active_correction is not None
    correction_form = CorrectionForm(request.POST if correcting else None, auto_id="correction_%s")
    resolution_form = ResolutionForm(request.POST if resolving else None, auto_id="resolution_%s")
    form = correction_form if correcting else resolution_form if resolving else None
    success = None
    try:
        version = request.POST.get("source_version")
        if action in ("correct", "resolve", "review"):
            # Use the same lock order as imports. A source may be unchanged while
            # another editor has already replaced or withdrawn the correction.
            locked = Observation.objects.select_for_update().get(pk=obs.pk)
            if locked.current_version_id != obs.current_version_id or (
                (version is not None or action == "review")
                and version != str(obs.current_version_id)
            ):
                raise ValidationError("Источник обновился. Сверьте значение и единицу измерения.")
            if "correction_id" in request.POST or action == "review":
                current = locked.corrections.filter(active=True).first()
                if request.POST.get("correction_id", "") != (str(current.pk) if current else ""):
                    raise ValidationError(
                        "Поправка уже изменена. Обновите страницу и сверьте данные."
                    )
                active_correction = current
        if correcting:
            if form.is_valid():
                correct(obs, form, request.user)
                success = "Ручная поправка сохранена отдельно от исходного значения."
        elif resolving:
            if form.is_valid():
                resolve(obs, form, request.user, active_correction)
                success = "Выбор применяемого значения зафиксирован в истории."
        elif action == "review":
            if not obs.current_version or obs.current_version.status == "verified":
                raise ValidationError("Нет новой версии для проверки.")
            if active_correction and active_correction.conflict:
                raise ValidationError("Сначала разрешите расхождение с ручной поправкой.")
            review(obs, request.POST.get("reason", "").strip(), request.user)
            success = "Проверка сохранена новой версией наблюдения."
        elif request.method == "POST":
            messages.error(request, "Неизвестное действие с наблюдением.")
    except ValidationError as exc:
        if form is not None:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.error(request, "; ".join(exc.messages))
    if success:
        messages.success(request, success)
    if active_correction and active_correction.unit_conflict(obs.current_version):
        resolution_form.fields["choice"].choices = [("source", "Новое значение источника")]
    return success, correction_form, resolution_form
