"""Readable, filterable workbooks. Preserve numeric values, dates and source URLs."""

from decimal import Decimal
from math import ceil

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .reporting_series import CARDS, FNS

HEADER = PatternFill("solid", fgColor="204B76")
HEADER_FONT = Font(name="Calibri", color="FFFFFF", size=11, bold=True)
TITLE_FONT = Font(name="Calibri", color="FFFFFF", size=17, bold=True)
HEAD_ALIGN = Alignment(vertical="center", wrap_text=True, indent=1)
TEXT = Alignment(vertical="top", wrap_text=True)
CENTER = Alignment(vertical="center", wrap_text=True, indent=1)
NUMBER = Alignment(horizontal="right", vertical="center", indent=1)
LIGHT = PatternFill("solid", fgColor="F0F6FB")
LABEL = Font(name="Calibri", size=11, bold=True, color="183F64")
VALUE = Font(name="Calibri", size=14, bold=True, color="2058B6")
ATTENTION = PatternFill("solid", fgColor="FFF1D8")


def _numeric_format(value):
    """Match the value's actual scale. Units (including %) are in a separate column."""
    if isinstance(value, int):
        return "#,##0"
    places = max(0, -Decimal(str(value)).as_tuple().exponent)
    return "#,##0" + ("." + "0" * places if places else "")


def _summary(sheet, rows):
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = 1
    for i, width in enumerate((33, 17, 15, 17, 18, 19), start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    sheet.merge_cells("A1:F1")
    sheet["A1"].font = TITLE_FONT
    sheet["A1"].fill = HEADER
    sheet["A1"].alignment = HEAD_ALIGN
    sheet.row_dimensions[1].height = 40
    codes = {row["indicator_code"] for row in rows}
    notes = []
    if CARDS["total"][0] in codes:
        notes.append(
            (
                "Карты",
                "Общее число уже включает расчётные и кредитные карты. У клиента может быть несколько карт.",
            )
        )
    if any(row["period_kind"] == "stock" for row in rows):
        notes.append(
            (
                "Остатки на дату",
                "Срез на первое число квартала закрывает предыдущий квартал. Остатки на разные даты не складываются.",
            )
        )
    if FNS[0] in codes:
        notes.append(
            (
                "Вычеты",
                "ФНС учитывает здесь получателей социальных вычетов только в упрощённом порядке за налоговый год.",
            )
        )
    for label, message in notes:
        sheet.append([label, message])
    for n in (2, 3, 4, *range(13, 14 + len(notes))):
        sheet.merge_cells(start_row=n, start_column=2, end_row=n, end_column=6)
        left, right = sheet.cell(n, 1), sheet.cell(n, 2)
        left.font, left.fill = LABEL, LIGHT
        left.alignment = right.alignment = CENTER
        if n == 3:
            right.font = VALUE
            right.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        elif n == 4:
            right.font = Font(name="Consolas", size=10, color="405F7D")
        text = str(right.value or "")
        lines = sum(max(1, ceil(len(line) / 72)) for line in text.splitlines())
        sheet.row_dimensions[n].height = min(405, max(30, 16 * lines + 10))
    for n in range(6, 12):
        sheet.row_dimensions[n].height = 36 if n in (6, 8, 11) else 27
        for cell in sheet[n]:
            if n == 6:
                cell.fill, cell.font, cell.alignment = HEADER, HEADER_FONT, HEAD_ALIGN
            else:
                cell.alignment = CENTER if cell.column == 1 else NUMBER
                if n % 2:
                    cell.fill = LIGHT
                if cell.column == 2:
                    cell.font = LABEL
                if cell.column in (4, 6) and cell.value:
                    cell.fill = ATTENTION
    sheet.print_area = f"A1:F{sheet.max_row}"


def format_workbook(book, rows):
    for sheet in book:
        is_summary = sheet.title == "Сводка"
        if is_summary:
            _summary(sheet, rows)
        else:
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            sheet.row_dimensions[1].height = 36
            sheet.print_title_rows = "1:1"
        observations = sheet.title == "Наблюдения"
        widths = [16] * sheet.max_column
        for record in sheet.iter_rows():
            for index, cell in enumerate(record):
                # Labels from files that start with "=" must stay text.
                if cell.data_type == "f":
                    cell.data_type = "s"
                if is_summary:
                    continue
                if cell.row == 1:
                    cell.font, cell.fill, cell.alignment = HEADER_FONT, HEADER, HEAD_ALIGN
                elif (
                    observations
                    and cell.column in (6, 16, 17, 18)
                    and isinstance(cell.value, (int, float))
                ):
                    cell.number_format = _numeric_format(cell.value)
                    cell.alignment = NUMBER
                    widths[index] = max(widths[index], len(str(cell.value)) + 7, 18)
                else:
                    cell.alignment = TEXT
                    if (
                        observations
                        and cell.column == 7
                        and cell.value in ("Сверьте единицы", "Нет данных")
                    ):
                        cell.fill = ATTENTION
                if widths[index] < 55 and cell.value is not None:
                    widths[index] = max(widths[index], min(55, len(str(cell.value)) + 3))
        if not is_summary:
            for col, width in enumerate(widths, start=1):
                sheet.column_dimensions[get_column_letter(col)].width = width
