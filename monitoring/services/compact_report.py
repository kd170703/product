"""Short editable Word layout. Each observation retains a source and its own period."""

from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from .exports import (
    SECTION_NAMES,
    _add_hyperlink,
    _filters_description,
    _indicator_groups,
    _period_key,
    _value_with_unit,
    report_period_label,
)
from .presentation import grouped_number
from .reporting_series import CARDS

INK = "172F47"
BLUE = "155F86"


def _format_document(doc):
    for name, size, color in (
        ("Normal", 11.5, INK),
        ("Heading 1", 19, INK),
        ("Heading 2", 14, BLUE),
        ("Heading 3", 12, INK),
    ):
        style = doc.styles[name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        style.paragraph_format.line_spacing = 1.05
        style.paragraph_format.space_before = Pt(8 if name.startswith("Heading") else 2)
        style.paragraph_format.space_after = Pt(4)
    for section in doc.sections:
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        footer.add_run(
            "Мониторинг финансовой культуры     /     "
        ).font.color.rgb = RGBColor.from_string(BLUE)
        page = OxmlElement("w:fldSimple")
        page.set(qn("w:instr"), "PAGE")
        footer._p.append(page)
        section.footer_distance = Pt(16)


def _new_table(doc):
    table = doc.add_table(rows=1, cols=4)
    table.autofit = False
    section = doc.sections[0]
    width = section.page_width - section.left_margin - section.right_margin
    for column, ratio in zip(table.columns, (0.39, 0.20, 0.22, 0.19)):
        column.width = int(width * ratio)
    borders = OxmlElement("w:tblBorders")
    for edge in ("insideH", "bottom"):
        rule = OxmlElement("w:" + edge)
        for key, value in (("val", "single"), ("sz", "5"), ("color", "B7D0DF")):
            rule.set(qn("w:" + key), value)
        borders.append(rule)
    table._tbl.tblPr.append(borders)
    header = table.rows[0]
    header._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for index, (cell, text) in enumerate(
        zip(header.cells, ("Показатель и группа", "Период", "Значение", "Источник"))
    ):
        cell.width = table.columns[index].width
        fill = OxmlElement("w:shd")
        fill.set(qn("w:fill"), "E4F0F6")
        cell._tc.get_or_add_tcPr().append(fill)
        line = cell.paragraphs[0]
        line.paragraph_format.keep_with_next = True
        if index == 2:
            line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        line.add_run(text).bold = True
    return table


def _reference(row):
    return (
        row["source_name"],
        row["source_url"],
        row["provenance"].get("file") or "",
        str(row.get("publication_date") or ""),
        row["provenance"].get("detail") or "",
    )


def add_tables(doc, rows, topics, filters, metadata):
    _format_document(doc)
    period = metadata.get("period_label") or report_period_label(filters)
    doc.add_heading("Мониторинг финансовой культуры", 1)
    territories = list(dict.fromkeys(r["territory"] for r in rows if r["territory"]))
    caption = [period]
    if len(territories) == 1:
        caption.append(territories[0])
    caption.append(f"Наблюдений в выборке — {len(rows)}")
    doc.add_paragraph("    ·    ".join(caption)).runs[0].bold = True
    scope = {
        k: v
        for k, v in filters.items()
        if not k.startswith("period") and k not in {"start", "end", "territory"} and v
    }
    if scope:
        doc.add_paragraph(_filters_description(scope))
    if any(r["indicator_code"] == CARDS["total"][0] for r in rows):
        doc.add_paragraph(
            "Общее число карт уже включает расчётные и кредитные карты. У одного клиента может быть несколько карт."
        )
    if any(row.get("period_kind") == "stock" for row in rows):
        doc.add_paragraph(
            "Данные на первое число квартала отражают остаток на конец предыдущего квартала. Значения на разные даты не складываются."
        )
    refs = {}
    for topic, topic_rows in topics.items():
        if not topic_rows:
            continue
        doc.add_heading(topic, 2)
        table = _new_table(doc)
        for group in _indicator_groups(topic_rows):
            for row in sorted(group, key=_period_key):
                line = table.add_row()
                line._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
                cells = line.cells
                for cell in cells:
                    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
                desc = cells[0].paragraphs[0]
                desc.add_run(row["indicator_name"]).bold = True
                detail = [
                    row["answer"],
                    row["group"],
                    row["territory"] if len(territories) > 1 else "",
                    SECTION_NAMES.get(row["section"], "") if row["section"] != "statistics" else "",
                ]
                if row["section"] == "fintest":
                    count = row.get("denominator")
                    if count in (None, ""):
                        count = row["provenance"].get("answer_count", row.get("answer_count"))
                    detail.append(
                        "Прохождений — " + grouped_number(str(count))
                        if count not in (None, "")
                        else "Число прохождений не указано"
                    )
                if any(detail):
                    desc.add_run("\n" + " · ".join(filter(None, detail))).font.size = Pt(10.5)
                cells[1].text = row["period_label"] or str(row.get("period_end") or "")
                number = cells[2].paragraphs[0]
                number.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                number.add_run(_value_with_unit(row)).bold = True
                key = _reference(row)
                index = refs.setdefault(key, len(refs) + 1)
                source = cells[3].paragraphs[0]
                location = " · ".join(
                    str(row["provenance"][k]) for k in ("sheet", "cell") if row["provenance"].get(k)
                )
                _add_hyperlink(source, f"№ {index}", row["source_url"])
                if location:
                    source.add_run(" · " + location).font.size = Pt(10)
    return refs


def add_sources(doc, refs):
    from datetime import date

    for (name, url, filename, published, detail), index in refs.items():
        paragraph = doc.add_paragraph()
        paragraph.add_run(f"{index}. ").bold = True
        _add_hyperlink(paragraph, name or url or "Исходный файл", url)
        if published:
            try:
                published = date.fromisoformat(published).strftime("%d.%m.%Y")
            except ValueError:
                pass
        for item in (published, filename, detail):
            if item:
                paragraph.add_run(" · " + item)
