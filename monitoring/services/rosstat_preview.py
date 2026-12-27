"""Conservative manual preview for the Moscow row of a saved Rosstat workbook.

No network or scheduler entry point. Unsupported periods are never guessed
from neighbouring values, dates of download or the current quarter.
"""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from .adapters import AdapterError, MAX_BYTES, _norm, _record, _validate_records, _workbook
from .periods import QUARTER_NAMES, quarter_bounds

YEAR = r"((?:19|20)\d{2})(?:\s*(?:года?|г\.?))?"
QUARTER = r"(i{1,3}|iv|[1-4])\s*(?:квартал|кв\.?)"
MOSCOW = {"москва", "г. москва", "г.москва", "город москва", "город федерального значения москва"}


def _period(text):
    text = _norm(text)
    if match := re.fullmatch(YEAR, text):
        year = int(match[1])
        return date(year, 1, 1), date(year, 12, 31), f"{year} год"
    if match := re.fullmatch(QUARTER + r"\s+" + YEAR, text):
        q, y = match.groups()
    elif match := re.fullmatch(YEAR + r"\s+" + QUARTER, text):
        y, q = match.groups()
    else:
        return None
    quarter = int(q) if q.isdecimal() else QUARTER_NAMES.index(q.upper()) + 1
    return *quarter_bounds(int(y), quarter), f"{QUARTER_NAMES[quarter - 1]} квартал {y}"


def _header(sheet, col, start, end):
    """Expand merged year headings only over the columns they actually span."""
    labels = []
    for row in range(start, end):
        cell = sheet.cell(row, col)
        if cell.value is None:
            continue
        labels.append((_norm(cell.value), cell.coordinate))
    return labels


def _periods(sheet, first, last, data_start):
    years = {}
    for area in sheet.merged_cells.ranges:
        if area.max_row >= data_start or area.max_col <= area.min_col:
            continue
        top = sheet.cell(area.min_row, area.min_col)
        if re.fullmatch(YEAR, _norm(top.value)):
            for col in range(area.min_col, area.max_col + 1):
                if col in years:
                    raise AdapterError("Пересекаются заголовки лет в файле Росстата.")
                years[col] = (area.max_row, _norm(top.value), top.coordinate)
    for col in range(first, last + 1):
        if col in years:
            end, year, coord = years[col]
            sub = _header(sheet, col, end + 1, data_start)
            if len(sub) != 1:
                continue
            part, subcoord = sub[0]
            text = year if part in {"год", "за год", "в среднем за год"} else f"{year} {part}"
            header = f"{coord}, {subcoord}"
        else:
            labels = _header(sheet, col, 1, data_start)
            if not labels:
                continue
            text, header = labels[-1]
            if len(labels) > 1 and re.fullmatch(QUARTER, text):
                text = f"{labels[-2][0]} {text}"
                header = f"{labels[-2][1]}, {header}"
        if result := _period(text):
            yield col, (*result, header)


def _sheet_records(sheet, config):
    if sheet.max_column > 400 or sheet.max_row > 5000:
        raise AdapterError("Для сверки Росстата выберите отдельный лист со значениями по регионам.")
    top = " ".join(
        _norm(cell.value)
        for row in sheet.iter_rows(
            max_row=min(10, sheet.max_row), max_col=min(20, sheet.max_column)
        )
        for cell in row
        if isinstance(cell.value, str)
    )
    if "среднедушевые денежные доходы населения" not in top:
        return []
    if (
        not re.search(r"\bруб(?:\.|лях|лей|ли|ль)?\b", top)
        or not re.search(r"\b(?:в|в среднем за) месяц\b|руб\.?\s*/\s*мес", top)
        or re.search(r"\b(?:тыс|млн|процент|темп роста)|%", top)
    ):
        raise AdapterError("Нужны среднедушевые денежные доходы в рублях в месяц.")
    matches = []
    start = None
    for row in sheet.iter_rows(max_col=min(sheet.max_column, 3)):
        for cell in row:
            name = _norm(cell.value)
            if name in MOSCOW:
                matches.append(cell)
            if start is None and (
                name in MOSCOW
                or name
                in {"российская федерация", "центральный федеральный округ", "московская область"}
            ):
                start = cell.row
    if len(matches) != 1 or start is None or start > 30:
        raise AdapterError(
            "Проверьте заголовки и отдельную строку города Москвы в таблице регионов."
        )
    region = matches[0]
    periods = dict(_periods(sheet, region.column + 1, sheet.max_column, start))
    records = []
    for col in range(region.column + 1, sheet.max_column + 1):
        cell = sheet.cell(region.row, col)
        if not _norm(cell.value):
            continue
        if col not in periods:
            raise AdapterError(
                f"Неоднозначный период в столбце {cell.column_letter} листа «{sheet.title}». "
                "Оставьте явно подписанные годы и кварталы в отдельной копии."
            )
        begin, end, label, header = periods[col]
        row = _record(
            config,
            cell.value,
            begin,
            end,
            label=label,
            provenance={
                "sheet": sheet.title,
                "cell": cell.coordinate,
                "territory_cell": region.coordinate,
                "header_cell": header,
                "manual_review": True,
            },
            status="pending",
        )
        if row["value"] is not None and Decimal(row["value"]) < 0:
            raise AdapterError(
                f"Проверьте отрицательный денежный доход в ячейке {cell.coordinate}."
            )
        records.append(row)
    return records


def review_saved_income(path, config):
    path = Path(path)
    if path.suffix.lower() != ".xlsx" or path.stat().st_size > MAX_BYTES:
        raise AdapterError("Для Росстата нужен сохранённый XLSX не больше 25 МБ.")
    if _norm(config.get("territory")) not in MOSCOW or config.get("unit") != "руб./мес.":
        raise AdapterError("Этот предпросмотр рассчитан на город Москву и единицу «руб./мес.».")
    workbook = _workbook(path)
    try:
        records = [item for sheet in workbook.worksheets for item in _sheet_records(sheet, config)]
        if not records:
            raise AdapterError(
                "Не найдена таблица «Среднедушевые денежные доходы населения» с годами или кварталами."
            )
        return _validate_records(records, config)
    finally:
        workbook.close()
