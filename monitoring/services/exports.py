"""Reproducible Word/Excel exports from the same filtered rows as the dashboard.

No queries are performed by the renderers: a published report is a materialized
snapshot, never a live query whose content changes after publication.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections import OrderedDict
from datetime import date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from typing import Any

from .registry_parser import TOPICS
from .presentation import format_source_location

SECTION_NAMES = {
    "sociology": "Социология",
    "statistics": "Социально-экономические показатели",
    "fintest": "Финтест",
    "irfk": "ИРФК",
    "quiz": "Онлайн-зачёт по финансовой грамотности",
}
MAX_CHARTS_PER_TOPIC_SECTION = 2
STATE_NAMES = {"missing": "Нет данных", "na": "Неприменимо"}
PERIOD_NAMES = {
    "stock": "На дату",
    "flow": "За период",
    "cumulative": "Накопительный итог",
    "unknown": "Не уточнён",
}


def _json_value(value: Any):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, set):
        return sorted(value)
    return str(value)


def serializable(value):
    return json.loads(json.dumps(value, default=_json_value, ensure_ascii=False))


def _get(row, *keys, default=""):
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return default


def normalize_row(row):
    """Accept selectors' stable schema and useful aliases for import snapshots."""
    row = dict(row)
    source = row.get("source") if isinstance(row.get("source"), dict) else {}
    provenance = row.get("provenance") or {}
    if not isinstance(provenance, dict):
        provenance = {"detail": str(provenance)}
    topics = row.get("topics") or row.get("topic_names") or []
    if isinstance(topics, str):
        topics = [topics]
    names = [
        str(t.get("name") or t.get("title") or t.get("slug") or "")
        if isinstance(t, dict)
        else str(t)
        for t in topics
    ]
    value = row.get("value")
    state = row.get("data_state") or ("missing" if value is None else "value")
    return {
        **row,
        "indicator_code": _get(row, "indicator_code", "code"),
        "indicator_name": _get(
            row, "indicator_name", "indicator", "name", "title", default="Показатель"
        ),
        "section": _get(row, "section", "category"),
        "topics": names,
        "value": value,
        "data_state": state,
        "unit": _get(row, "unit"),
        "territory": _get(row, "territory"),
        "period_label": _get(row, "period_label", "period"),
        "period_start": row.get("period_start"),
        "period_end": row.get("period_end"),
        "period_kind": _get(row, "period_kind", "metric_kind", default="unknown"),
        "group": _get(row, "group", "respondent_group"),
        "answer": _get(row, "answer", "answer_label"),
        "source_name": _get(row, "source_name", default=source.get("name", "")),
        "source_url": _get(row, "source_url", "url", default=source.get("url", "")),
        "publication_date": _get(row, "publication_date", "published_at"),
        "loaded_at": _get(row, "loaded_at", "created_at"),
        "observation_version_id": _get(row, "observation_version_id", "version_id"),
        "method_version_id": _get(row, "method_version_id", "formula_version_id"),
        "provenance": provenance,
    }


def display_value(row):
    if row.get("unit_conflict"):
        return "Сверьте единицы"
    if row.get("data_state") != "value":
        return STATE_NAMES.get(row.get("data_state"), "Нет данных")
    value = row.get("value")
    if value is None:
        return "Нет данных"
    try:
        number = Decimal(str(value))
        rendered = (
            format(number, "f").rstrip("0").rstrip(".")
            if "." in format(number, "f")
            else format(number, "f")
        )
        return rendered.replace(".", ",")
    except (InvalidOperation, ValueError):
        return str(value)


def _native_number(value):
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value))
        if not d.is_finite():
            return None
        return int(d) if d == d.to_integral_value() else float(d)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _native_date(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _safe_url(value):
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(value))
        return (
            str(value)
            if parts.scheme in {"https", "http"} and parts.netloc and not parts.username
            else ""
        )
    except ValueError:
        return ""


def source_location(row):
    return format_source_location(row.get("provenance") or {})


def _topic_rows(rows):
    groups = OrderedDict((name, []) for _, name in TOPICS)
    remaining = []
    aliases = {slug: name for slug, name in TOPICS}
    # Values are stored once; a thematic report may show one observation under
    # several topics. Its stable row/version IDs remain visible in the export.
    for row in rows:
        assigned = False
        for topic in row["topics"]:
            name = aliases.get(topic, topic)
            for actual in groups:
                if actual.casefold() == name.casefold():
                    groups[actual].append(row)
                    assigned = True
                    break
        if not assigned:
            remaining.append(row)
    if remaining:
        groups["Без тематической рубрики"] = remaining
    return groups


def _filters_description(filters):
    labels = {
        "start": "Начало периода",
        "end": "Конец периода",
        "indicator": "Код показателя",
        "period_start": "Начало периода",
        "period_end": "Конец периода",
        "territory": "Территория",
        "group": "Группа респондентов",
        "topic": "Тема",
        "quality": "Статус",
        "section": "Раздел",
        "q": "Поиск",
        "period": "Период",
        "period_mode": "Тип периода",
        "period_year": "Год",
        "period_quarter": "Квартал",
        "year": "Год",
        "quarter": "Квартал",
        "chart_type": "Вид диаграммы",
    }
    topic_names = dict(TOPICS)

    def label_value(key, value):
        if key == "section":
            return SECTION_NAMES.get(value, value)
        if key == "topic":
            return topic_names.get(value, value)
        if key == "quality":
            from .selectors import QUALITY

            return QUALITY.get(value, value)
        if key == "period_mode":
            return {
                "all": "Все периоды",
                "quarter": "Квартал",
                "year": "Год",
                "date": "Диапазон дат",
            }.get(value, value)
        if key == "chart_type":
            return {"auto": "Автоматически", "line": "Линейная", "bar": "Столбчатая"}.get(
                value, value
            )
        return value

    return (
        "; ".join(
            f"{labels.get(k, k)}: {label_value(k, v)}"
            for k, v in filters.items()
            if v not in (None, "", []) and not k.startswith("_")
        )
        or "Все доступные периоды и территории"
    )


def _chart_groups(rows):
    from .charts import build_chart_specs

    return [spec["rows"] for spec in build_chart_specs(rows)]


def _word_chart_rows(rows, *, compact):
    """Compare card components as two lines. Keep their published total independent."""
    from .reporting_series import CARDS

    labels = {CARDS["debit"][0]: "Расчётные", CARDS["credit"][0]: "Кредитные"}
    subsets = [r for r in rows if r["indicator_code"] in labels]
    if len({r["indicator_code"] for r in subsets}) < 2:
        return rows
    if compact and len({r["period_start"] for r in subsets}) == 1:
        return rows
    return [
        {
            **r,
            "indicator_code": "chart:cards-composition",
            "indicator_name": "Выпущенные карты по видам",
            "answer": labels[r["indicator_code"]],
        }
        if r["indicator_code"] in labels
        else r
        for r in rows
    ]


def _chart_png(rows, chart_type="auto"):
    """Build the same comparable series as the dashboard, then render locally."""
    from .charts import build_chart_specs
    from .report_charts import render_png

    records = [normalize_row(row) for row in rows]
    specs = build_chart_specs(records, chart_type=chart_type)
    if not specs:
        raise ValueError("Для диаграммы нет числовых значений.")
    return render_png(specs[0], display_value(records[0]))


def _add_hyperlink(paragraph, label, url):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    url = _safe_url(url)
    if not url:
        paragraph.add_run(label)
        return
    rel_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rel_id)
    run = OxmlElement("w:r")
    properties = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "12608A")
    properties.append(color)
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    properties.append(underline)
    run.append(properties)
    text = OxmlElement("w:t")
    text.text = label
    run.append(text)
    link.append(run)
    paragraph._p.append(link)


def _period_key(row):
    """Use the shared quarter parser; retain a deterministic legacy fallback."""
    try:
        from .periods import period_sort_key

        return period_sort_key(row)
    except ImportError:
        return (
            str(row.get("period_end") or row.get("period_start") or row.get("period_label") or ""),
        )


def _indicator_groups(rows):
    groups = OrderedDict()
    for row in rows:
        key = (
            row["indicator_code"] or row["indicator_name"],
            row["unit"],
            row["territory"],
            row["group"],
            row.get("question_version_id"),
            # Manual entries share a generic label, even for unrelated documents.
            (row["source_name"], row["source_url"], source_location(row))
            if row["provenance"].get("detail")
            else None,
        )
        groups.setdefault(key, []).append(row)
    return list(groups.values())


def _plain_note(value):
    """Remove the former workflow badge from generated notes, not source values."""
    import re

    return re.sub(r"\bтребу(?:ет|ют)\s+проверки\b[.:;]?", "", str(value), flags=re.I).strip(" ·;,.")


def _value_with_unit(row):
    from .presentation import grouped_number

    value = grouped_number(display_value(row))
    if row["data_state"] != "value" or not row["unit"]:
        return value
    return value + ("" if row["unit"] == "%" else " ") + row["unit"]


def _fintest_count(row):
    """Keep an exact zero while stripping database-scale trailing zeros for Word."""
    from .presentation import grouped_number

    count = row.get("denominator")
    if count in (None, ""):
        count = (row.get("provenance") or {}).get("answer_count", row.get("answer_count"))
    if count in (None, ""):
        return ""
    return grouped_number(display_value({"data_state": "value", "value": count}))


def _source_reference(paragraph, row):
    _add_hyperlink(
        paragraph, row["source_name"] or row["source_url"] or "Исходный файл", row["source_url"]
    )
    location = source_location(row)
    if location:
        paragraph.add_run(" · " + location)


def _grouped_sources(rows):
    """Combine coordinates from one sheet without merging distinct source details."""
    sources = {}
    for row in rows:
        provenance = dict(row["provenance"])
        cell = provenance.pop("cell", "")
        key = (
            row["source_name"],
            row["source_url"],
            format_source_location(provenance),
            bool(cell),
        )
        entry, cells = sources.setdefault(key, ({**row, "provenance": provenance}, {}))
        if cell:
            cells[str(cell)] = None
    for entry, cells in sources.values():
        if cells:
            entry["provenance"]["cell"] = ", ".join(cells)
        yield entry


def _cell_sources(cell, rows):
    for row in _grouped_sources(rows):
        _source_reference(cell.add_paragraph("Источник: "), row)


def _fill_content_cell(cell, rows, section_code):
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    cell.text = ""
    if not rows:
        cell.paragraphs[0].add_run("Данные отсутствуют")
        return
    rows = sorted(rows, key=_period_key)
    first = rows[0]
    from collections import Counter

    repeated = Counter((row["period_label"], row["answer"]) for row in rows)
    title = cell.paragraphs[0]
    title.alignment = WD_ALIGN_PARAGRAPH.LEFT
    title.add_run(first["indicator_name"]).bold = True
    context = [first["territory"]]
    if first["group"] and first["group"].casefold() not in {
        "все",
        "все респонденты",
        "все участники",
    }:
        context.append(first["group"])
    cell.add_paragraph(" · ".join(context))
    if section_code == "sociology":
        periods = OrderedDict()
        for row in rows:
            period_key = (row["period_label"], row.get("period_start"), row.get("period_end"))
            periods.setdefault(period_key, []).append(row)
        for (label, _, _), period_rows in periods.items():
            if label:
                cell.add_paragraph(label)
            for row in period_rows:
                answer = row["answer"] or "Опубликованное значение"
                if repeated[(row["period_label"], row["answer"])] > 1:
                    answer += " · " + (row["source_name"] or "Источник")
                cell.add_paragraph(answer + " — " + _value_with_unit(row))
    elif section_code == "fintest":
        for row in rows:
            count = _fintest_count(row) or "количество не указано"
            label = row["period_label"]
            if repeated[(label, row["answer"])] > 1:
                label += " · " + (row["source_name"] or "Источник")
            cell.add_paragraph(f"{label} — {count} / {_value_with_unit(row)}")
    else:
        for row in rows:
            label = row["period_label"] or str(row.get("period_end") or "")
            if repeated[(row["period_label"], row["answer"])] > 1:
                label += " · " + (row["source_name"] or "Источник")
            if row.get("answer"):
                label = row["answer"] + (" · " + label if label else "")
            cell.add_paragraph(label + " — " + _value_with_unit(row))
    _cell_sources(cell, rows)


def _set_document_font(doc):
    from docx.shared import Pt
    from docx.oxml.ns import qn

    for style in doc.styles:
        if style.type == 1:
            style.font.name = "Times New Roman"
            style.font.size = Pt(14)
            style.paragraph_format.space_after = Pt(3)
            style.paragraph_format.line_spacing = 1
            style._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "Times New Roman")
    for p in doc.element.xpath(".//w:p"):
        for run in p.xpath("./w:r"):
            rpr = run.find(qn("w:rPr"))
            if rpr is None:
                from docx.oxml import OxmlElement

                rpr = OxmlElement("w:rPr")
                run.insert(0, rpr)
            from docx.oxml import OxmlElement

            fonts = rpr.find(qn("w:rFonts"))
            if fonts is None:
                fonts = OxmlElement("w:rFonts")
                rpr.append(fonts)
            for attr in ["ascii", "hAnsi", "cs", "eastAsia"]:
                fonts.set(qn("w:" + attr), "Times New Roman")
            size = rpr.find(qn("w:sz"))
            if size is None:
                size = OxmlElement("w:sz")
                rpr.append(size)
            size.set(qn("w:val"), "28")


def _table_header(row, titles):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement

    for cell, title in zip(row.cells, titles):
        cell.text = title
        for p in cell.paragraphs:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.keep_with_next = True
            for run in p.runs:
                run.bold = True
    # Repeated column headings remain visible after a page break.
    repeated = OxmlElement("w:tblHeader")
    row._tr.get_or_add_trPr().append(repeated)


def _word_versions(doc, rows, metadata):
    versions = [str(v) for v in metadata.get("data_version_ids", []) if v not in (None, "")]
    if len(versions) > 24:
        doc.add_paragraph(
            f"Всего версий наблюдений — {len(versions)}. "
            "Их номера приведены в Excel на листе «Наблюдения» в столбце «Версия данных»."
        )
    elif versions:
        if all(v.isdecimal() for v in versions):
            versions.sort(key=int)
        doc.add_paragraph("Версии наблюдений № " + ", ".join(versions))
    methods = {
        str(item["id"]): item
        for item in metadata.get("method_versions", [])
        if isinstance(item, dict) and "id" in item
    }
    used = dict.fromkeys(
        str(row["method_version_id"])
        for row in rows
        if row.get("method_version_id") not in (None, "")
    )
    for pk in used:
        method = methods.get(pk)
        if not method:
            doc.add_paragraph(f"Идентификатор версии методики № {pk}")
            continue
        name = method.get("name") or method.get("code") or f"Методика № {pk}"
        status = "утверждена" if method.get("approved") else "не утверждена"
        doc.add_paragraph(f"Методика «{name}», версия {method['version']} ({status}).")


def _full_word_body(doc, rows, by_topic, filters, metadata):
    from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from itertools import zip_longest

    section = doc.sections[0]
    title = doc.add_paragraph(
        "Синхронизация блока социологических исследований, блока статистических данных и вопросов Финансового теста в рамках мониторинга финансовой культуры"
    )
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.runs[0].bold = True
    doc.add_paragraph(
        "Мониторинг финансовой культуры · "
        + str(metadata.get("period_label") or report_period_label(filters))
    )
    doc.add_paragraph(
        "В рамках мониторинга финансового поведения и культуры используются показатели трёх блоков:"
    )
    for text in [
        "Результаты социологических исследований: волны, вопросы и распределения ответов.",
        "Социально-экономические показатели выбранных территорий и периодов.",
        "Результаты Финансового теста: количество прохождений и опубликованная доля верных ответов.",
    ]:
        doc.add_paragraph(text, style="List Number")
    doc.add_paragraph(_filters_description(filters))

    table = doc.add_table(rows=0, cols=3)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    # Keep the submitted layout's 3.285 / 4.260 / 3.378 proportions while
    # fitting exactly within printable A4 landscape width.
    ratios = [3.2854167, 4.2604167, 3.3777778]
    available = section.page_width - section.left_margin - section.right_margin
    widths = [int(available * ratio / sum(ratios)) for ratio in ratios]
    for column, width in zip(table.columns, widths):
        column.width = width
    headers = [
        "Блок социологических исследований (вопросы)",
        "Блок статистических данных (показатели)",
        "Финансовый тест (вопросы)\n(количество прохождений / % верных ответов)",
    ]
    for topic_name, topic_rows in by_topic.items():
        topic_row = table.add_row()
        merged = topic_row.cells[0].merge(topic_row.cells[2])
        merged.text = topic_name.upper()
        merged.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for p in merged.paragraphs:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.keep_with_next = True
            for run in p.runs:
                run.bold = True
        _table_header(table.add_row(), headers)
        columns = [
            _indicator_groups([r for r in topic_rows if r["section"] == code])
            for code in ["sociology", "statistics", "fintest"]
        ]
        entries = list(zip_longest(*columns, fillvalue=None)) or [(None, None, None)]
        for groups in entries:
            content_row = table.add_row()
            for index, (cell, group, code) in enumerate(
                zip(content_row.cells, groups, ["sociology", "statistics", "fintest"])
            ):
                cell.width = widths[index]
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
                _fill_content_cell(cell, group or [], code)
            # Keep short records with their source. Long series may span several pages.
            if all(len(c.paragraphs) <= 8 and len(c.text) <= 450 for c in content_row.cells):
                content_row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
    # The reporting form remains a single editable 3-column table. Sections not
    # present in the supplied form are appended without changing those columns.
    extra = [r for r in rows if r["section"] in {"irfk", "quiz"}]
    if extra:
        doc.add_heading("Дополнительные разделы", 1)
        for code in ["irfk", "quiz"]:
            section_rows = [r for r in extra if r["section"] == code]
            if not section_rows:
                continue
            doc.add_heading(SECTION_NAMES[code], 2)
            for group in _indicator_groups(section_rows):
                first = group[0]
                doc.add_paragraph(first["indicator_name"], style="Heading 3")
                if first["group"]:
                    doc.add_paragraph(f"Группа: {first['group']}")
                for row in sorted(group, key=_period_key):
                    doc.add_paragraph(
                        f"{row['period_label']} · {row['territory']} — {_value_with_unit(row)}"
                    )
                    if not row["provenance"].get("detail"):
                        _source_reference(doc.add_paragraph(), row)
                if first["provenance"].get("detail"):
                    _source_reference(doc.add_paragraph(), first)


def render_docx(rows, filters=None, metadata=None):
    """Render the selected Word layout from the same unmodified observations."""
    from docx import Document
    from docx.shared import Inches
    from docx.enum.section import WD_ORIENT
    from .presentation import friendly_period

    rows = [normalize_row(row) for row in rows]
    for row in rows:
        row["period_label"] = friendly_period(row["period_label"])
    filters, metadata = filters or {}, metadata or {}
    doc = Document()
    section = doc.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    # Page geometry and column proportions follow the supplied Word form.
    section.page_width, section.page_height = Inches(11.6930556), Inches(8.2680556)
    section.left_margin, section.right_margin = Inches(0.4333333), Inches(0.39375)
    section.top_margin, section.bottom_margin = Inches(0.3944444), Inches(0.39375)
    by_topic = _topic_rows(rows)
    compact = metadata.get("word_layout") == "compact"
    if compact:
        from .compact_report import add_sources, add_tables

        refs = add_tables(doc, rows, by_topic, filters, metadata)
    else:
        _full_word_body(doc, rows, by_topic, filters, metadata)

    chart_specs = []
    from .charts import build_chart_specs
    from .report_charts import fits_on_page

    for topic_name, topic_rows in by_topic.items():
        per_section = {}
        plot_rows = _word_chart_rows(topic_rows, compact=compact)
        for spec in build_chart_specs(plot_rows, chart_type=filters.get("chart_type", "auto")):
            spec_rows = spec.get("rows") or []
            if compact and len(spec_rows) < 2:
                continue
            code = spec_rows[0]["section"] if spec_rows else ""
            if per_section.get(code, 0) >= MAX_CHARTS_PER_TOPIC_SECTION or not fits_on_page(spec):
                continue
            per_section[code] = per_section.get(code, 0) + 1
            chart_specs.append((topic_name, spec_rows))
    if chart_specs:
        doc.add_heading(
            "Диаграммы" if compact else "Приложение. Диаграммы", 1
        ).paragraph_format.page_break_before = True
        doc.add_paragraph(
            "Для каждой темы показано до двух диаграмм на раздел. Все значения приведены в таблицах."
            if compact
            else "В каждом блоке темы показано до двух диаграмм. Если значение одно, приведено само число. "
            "Все записи доступны в таблице и в Excel."
        )
        previous_single_topic = None
        for topic_name, chart_rows in chart_specs:
            single = len(chart_rows) == 1
            if not single or topic_name != previous_single_topic:
                doc.add_heading(topic_name, 2)
            previous_single_topic = topic_name if single else None
            png = _chart_png(chart_rows, chart_type=filters.get("chart_type", "auto"))
            from docx.image.image import Image

            dimensions = Image.from_blob(png)
            fit_width = min(9.8, 5.9 * dimensions.px_width / dimensions.px_height)
            picture = doc.add_picture(io.BytesIO(png), width=Inches(fit_width))
            first = chart_rows[0]
            alt = [first["indicator_name"], first["territory"], first["group"]]
            if single:
                alt.extend(
                    [
                        first["answer"],
                        first["period_label"],
                        _value_with_unit(first),
                        first["source_name"],
                    ]
                )
            else:
                alt.append("Значения приведены в таблице отчёта")
            picture._inline.docPr.set("descr", " · ".join(filter(None, alt)))

    doc.add_heading("Источники и версии", 1)
    if compact:
        add_sources(doc, refs)
    else:
        for row in _grouped_sources(rows):
            _source_reference(doc.add_paragraph(), row)
    # Source conflicts remain inspectable without workflow-status badges in the
    # reporting table. No competing value is selected or recalculated here.
    conflict_notes = OrderedDict()
    for row in rows:
        if row.get("status") == "conflict" or row.get("correction_conflict"):
            for note in row.get("issues", []):
                clean = _plain_note(note)
                if clean:
                    conflict_notes.setdefault((row["indicator_name"], clean), None)
    if conflict_notes:
        doc.add_heading("Примечания к источникам", 2)
        for name, note in conflict_notes:
            doc.add_paragraph(name + ": " + note)
    _word_versions(doc, rows, metadata)
    if not compact:
        _set_document_font(doc)
        # Preserve the unshaded three-block form.
        for shade in doc.element.xpath(".//w:shd"):
            shade.getparent().remove(shade)
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


def render_xlsx(rows, filters=None, metadata=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment
    from openpyxl.utils import get_column_letter

    rows = [normalize_row(row) for row in rows]
    filters, metadata = filters or {}, metadata or {}
    wb = Workbook()
    summary = wb.active
    summary.title = "Сводка"
    summary.append(["Мониторинг финансовой культуры"])
    summary.append(["Фильтры", _filters_description(filters)])
    summary.append(["Наблюдений", len(rows)])
    summary.append(["Снимок", metadata.get("checksum", "")])
    summary.append([])
    summary.append(
        ["Раздел", "Наблюдений", "Значений", "Нет данных", "Неприменимо", "Сверьте единицы"]
    )
    for code, name in SECTION_NAMES.items():
        subset = [row for row in rows if row["section"] == code]
        summary.append(
            [
                name,
                len(subset),
                sum(row["data_state"] == "value" for row in subset),
                sum(
                    row["data_state"] == "missing" and not row.get("unit_conflict")
                    for row in subset
                ),
                sum(row["data_state"] == "na" for row in subset),
                sum(bool(row.get("unit_conflict")) for row in subset),
            ]
        )
    summary.append([])
    summary.append(
        [
            "Примечание",
            "Разные единицы не суммируются. Одна запись может относиться к нескольким темам.",
        ]
    )
    ws = wb.create_sheet("Наблюдения")
    headers = [
        "ID",
        "Код",
        "Показатель",
        "Раздел",
        "Темы",
        "Значение",
        "Состояние",
        "Единица",
        "Территория",
        "Начало периода",
        "Конец периода",
        "Период",
        "Тип периода",
        "Группа",
        "Вариант ответа",
        "Числитель",
        "Знаменатель",
        "База расчёта",
        "Источник",
        "Ссылка",
        "Файл / лист / ячейка",
        "Дата публикации",
        "Дата загрузки",
        "Версия данных",
        "Версия методики",
        "Сведения о значении",
        "Примечания",
        "Ручная поправка",
    ]
    ws.append(headers)
    # Worksheet.max_row scans the entire cell map. Keep the row number while appending.
    for row_number, row in enumerate(rows, start=2):
        ws.append(
            [
                row.get("id"),
                row["indicator_code"],
                row["indicator_name"],
                SECTION_NAMES.get(row["section"], row["section"]),
                "; ".join(row["topics"]),
                _native_number(row["value"]) if row["data_state"] == "value" else None,
                "Сверьте единицы"
                if row.get("unit_conflict")
                else "Значение"
                if row["data_state"] == "value"
                else STATE_NAMES.get(row["data_state"], row["data_state"]),
                row["unit"],
                row["territory"],
                _native_date(row["period_start"]),
                _native_date(row["period_end"]),
                row["period_label"],
                PERIOD_NAMES.get(row["period_kind"], row["period_kind"]),
                row["group"],
                row["answer"],
                _native_number(row.get("numerator")),
                _native_number(row.get("denominator")),
                _native_number(row.get("base"))
                if _native_number(row.get("base")) is not None
                else str(row.get("base") or ""),
                row["source_name"],
                _safe_url(row["source_url"]),
                source_location(row),
                _native_date(row["publication_date"]),
                _native_date(row["loaded_at"]),
                row["observation_version_id"],
                row["method_version_id"],
                "Расхождение источников"
                if row.get("status") == "conflict" or row.get("correction_conflict")
                else "",
                "; ".join(
                    _plain_note(issue) for issue in row.get("issues", []) if _plain_note(issue)
                ),
                str(row.get("correction_id") or row.get("manual_correction") or ""),
            ]
        )
        for idx in (10, 11, 22, 23):
            ws.cell(row_number, idx).number_format = (
                "DD.MM.YYYY" if idx != 23 else "DD.MM.YYYY HH:MM"
            )
        if _safe_url(row["source_url"]):
            link = ws.cell(row_number, 20)
            link.hyperlink = row["source_url"]
            link.style = "Hyperlink"
    sources = wb.create_sheet("Источники")
    sources.append(["Источник", "Ссылка", "Место в исходном файле", "Дата публикации"])
    seen = set()
    for row in rows:
        key = (
            row["source_name"],
            row["source_url"],
            source_location(row),
            str(row["publication_date"]),
        )
        if key in seen:
            continue
        seen.add(key)
        sources.append(
            [
                row["source_name"],
                _safe_url(row["source_url"]),
                source_location(row),
                _native_date(row["publication_date"]),
            ]
        )
        row_number = len(seen) + 1
        sources.cell(row_number, 4).number_format = "DD.MM.YYYY"
        if _safe_url(row["source_url"]):
            link = sources.cell(row_number, 2)
            link.hyperlink = row["source_url"]
            link.style = "Hyperlink"
    meta = wb.create_sheet("Метаданные")
    meta.append(["Параметр", "Значение"])
    for key, value in {"filters": filters, **metadata}.items():
        text = (
            json.dumps(value, ensure_ascii=False, default=_json_value)
            if isinstance(value, (dict, list))
            else str(value)
        )
        if len(text.encode("utf-16-le")) <= 2 * 32767:
            meta.append([str(key), text])
        else:
            # Leave room for non-BMP characters, and never let the writer truncate JSON.
            parts = [text[i : i + 16000] for i in range(0, len(text), 16000)]
            for number, part in enumerate(parts, 1):
                meta.append([f"{key} [{number}/{len(parts)}]", part])
    header_font = Font(name="Calibri", bold=True)
    wrapped = Alignment(wrap_text=True, vertical="top")
    for sheet in wb:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        widths = [13] * sheet.max_column
        for record in sheet.iter_rows():
            for index, cell in enumerate(record):
                if cell.row == 1:
                    cell.font = header_font
                cell.alignment = wrapped
                if widths[index] < 55 and cell.value is not None:
                    widths[index] = max(widths[index], min(55, len(str(cell.value)) + 2))
                # Avoid workbook formula injection from labels/documents.
                if cell.data_type == "f":
                    cell.data_type = "s"
        for col, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(col)].width = width
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def report_period_label(filters):
    explicit = filters.get("period") or filters.get("period_label")
    if explicit:
        return str(explicit)
    if (
        filters.get("period_mode") in {"quarter", "year"}
        or filters.get("period_year")
        or filters.get("year")
    ):
        from .periods import period_label_for_filters

        return period_label_for_filters(filters)
    start, end = filters.get("start"), filters.get("end")
    try:
        a = date.fromisoformat(str(start))
        b = date.fromisoformat(str(end))
        if a.year == b.year:
            import calendar

            if a.month == 1 and a.day == 1 and b.month == 12 and b.day == 31:
                return f"{a.year} год"
            if (
                a.month in [1, 4, 7, 10]
                and a.day == 1
                and b.month == a.month + 2
                and b.day == calendar.monthrange(b.year, b.month)[1]
            ):
                return ["I", "II", "III", "IV"][(a.month - 1) // 3] + f" квартал {a.year}"
        return a.strftime("%d.%m.%Y") + " — " + b.strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return (
            "Все доступные периоды"
            if not start and not end
            else f"{start or 'Начало не задано'} — {end or 'Конец не задан'}"
        )


def build_snapshot(rows, filters=None, author=None, method_versions=None, *, word_layout="full"):
    normalized = serializable([normalize_row(row) for row in rows])
    filters = serializable(dict(filters or {}))
    versions = sorted(
        {
            str(row["observation_version_id"])
            for row in normalized
            if row["observation_version_id"] not in (None, "")
        }
    )
    methods = serializable(
        method_versions
        or sorted(
            {
                str(row["method_version_id"])
                for row in normalized
                if row["method_version_id"] not in (None, "")
            }
        )
    )
    payload = {
        "schema_version": 1,
        "filters": filters,
        "rows": normalized,
        "data_version_ids": versions,
        "method_versions": methods,
        "period_label": report_period_label(filters),
    }
    if word_layout not in {"full", "compact"}:
        raise ValueError("Выберите полную или компактную форму Word.")
    if word_layout == "compact":
        payload["word_layout"] = word_layout
    payload["checksum"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    payload["generated_at"] = datetime.now(ZoneInfo("Europe/Moscow")).isoformat()
    payload["author"] = str(author) if author is not None else ""
    return payload


def generate_report(rows, filters, author=None, *, word_layout="full"):
    """Persist an immutable snapshot and both downloadable, materialized files."""
    from django.core.files.base import ContentFile
    from django.db import transaction
    from monitoring.models import ReportSnapshot, Methodology, Formula

    rows = list(rows)
    # Persist full formula definitions, approval flags and methodology versions.
    # Future edits of a methodology cannot rewrite the released report.
    methods = []
    formulas = {}
    for item in Formula.objects.order_by("pk").values(
        "methodology_id", "indicator__code", "expression"
    ):
        formulas.setdefault(item.pop("methodology_id"), []).append(item)
    for method in Methodology.objects.order_by("code", "version"):
        methods.append(
            {
                "id": method.pk,
                "code": method.code,
                "version": method.version,
                "name": method.name,
                "description": method.description,
                "approved": method.approved,
                "source_publication_id": method.source_id,
                "formulas": formulas.get(method.pk, []),
            }
        )
    snapshot = build_snapshot(
        rows, filters, author, method_versions=methods, word_layout=word_layout
    )
    metadata = {k: v for k, v in snapshot.items() if k != "rows"}
    docx_bytes = render_docx(snapshot["rows"], snapshot["filters"], metadata)
    xlsx_bytes = render_xlsx(snapshot["rows"], snapshot["filters"], metadata)
    # Model field names are deliberately explicit; content is written once.
    with transaction.atomic():
        report = ReportSnapshot.objects.create(
            title=("Краткий отчёт · " if word_layout == "compact" else "Квартальный отчёт · ")
            + report_period_label(filters),
            filters=snapshot["filters"],
            snapshot=snapshot,
            created_by=author,
            period_label=report_period_label(filters),
            territory=str(filters.get("territory") or "Все территории"),
        )
        stem = f"monitoring-{report.pk}-{snapshot['checksum'][:12]}"
        report.docx_file.save(stem + ".docx", ContentFile(docx_bytes), save=False)
        report.xlsx_file.save(stem + ".xlsx", ContentFile(xlsx_bytes), save=False)
        report.save(update_fields=["docx_file", "xlsx_file"])
    return report
