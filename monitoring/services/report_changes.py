"""Compare one immutable issue with today's selection only on explicit request."""

from django.core.paginator import Paginator
from django.db.models import F, Case, When

from .exports import display_value
from .selectors import with_unit_conflict


def changes_since(report, selection, page_number):
    previous = report.snapshot.get("rows")
    if not isinstance(previous, list) or any(
        not isinstance(row, dict) or not row.get("id") or not row.get("observation_version_id")
        for row in previous
    ):
        return None
    old = {str(row["id"]): row for row in previous}
    if len(old) != len(previous):
        return None
    changes = []
    current = (
        with_unit_conflict(selection)
        .annotate(
            effective_value=Case(
                When(applied__pk__isnull=False, then=F("applied__value")),
                default=F("current_version__value"),
            )
        )
        .values(
            "id",
            "indicator__name",
            "period_label",
            "territory",
            "group",
            "answer",
            "current_version_id",
            "current_version__methodology_id",
            "applied__pk",
            "unit_conflict",
            "effective_value",
            "effective_state",
            "current_version__unit",
        )
    )
    for row in current.iterator(chunk_size=500):
        before = old.pop(str(row["id"]), None)
        reasons = []
        if before is None:
            reasons.append("Добавлено в выборку")
        else:
            if before["observation_version_id"] != row["current_version_id"]:
                reasons.append("Новая версия данных")
            if (before.get("method_version_id") or None) != row["current_version__methodology_id"]:
                reasons.append("Изменилась методика")
            if before.get("correction_id") != row["applied__pk"]:
                reasons.append("Ручная правка" if row["applied__pk"] else "Правка отменена")
        if reasons:
            changes.append(
                {
                    "pk": row["id"],
                    "name": row["indicator__name"],
                    "period": row["period_label"],
                    "detail": " · ".join(
                        filter(None, [row["territory"], row["group"], row["answer"]])
                    ),
                    "reason": ", ".join(reasons),
                    "before": _label(before) if before else "—",
                    "after": _label(
                        {
                            "unit_conflict": row["unit_conflict"],
                            "value": row["effective_value"],
                            "data_state": row["effective_state"],
                            "unit": row["current_version__unit"],
                        }
                    ),
                }
            )
    for row in old.values():
        changes.append(
            {
                "name": row.get("indicator_name"),
                "period": row.get("period_label"),
                "detail": " · ".join(
                    filter(None, [row.get("territory"), row.get("group"), row.get("answer")])
                ),
                "reason": "Выбыло из выборки",
                "before": _label(row),
                "after": "—",
            }
        )
    return Paginator(changes, 50).get_page(page_number)


def _label(row):
    unit = row.get("unit") if row.get("data_state") == "value" else ""
    return f"{display_value(row)} {unit or ''}".strip()
