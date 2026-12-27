"""Bounded downloads and explicit, reproducible statistical file adapters.

No Django dependency. Parsing a saved file uses exactly the network import parser.
Dates here are observation dates/periods, never the day a job happens to run.
"""

from __future__ import annotations

import csv
import hashlib
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from bs4 import BeautifulSoup
from openpyxl import load_workbook

from .reporting_series import CARDS, CARDS_PROFILE, FNS, FNS_PROFILE

MAX_BYTES = 25 * 1024 * 1024
MAX_ROWS = 50000
MAX_UNCOMPRESSED = 120 * 1024 * 1024


class AdapterError(ValueError):
    """Actionable source/structure error, safe to display in a job log."""


@dataclass(frozen=True)
class Download:
    content: bytes
    url: str
    content_type: str
    checksum: str
    etag: str = ""
    last_modified: str = ""


def validate_url(url):
    """Refuse credentials, non-web schemes, unsafe ports and private addresses."""
    try:
        p = urllib.parse.urlsplit(url)
        host = (p.hostname or "").rstrip(".").lower()
        port = p.port
    except ValueError as exc:
        raise AdapterError("Некорректный адрес источника") from exc
    if p.scheme not in {"http", "https"} or not host or p.username or p.password:
        raise AdapterError("Разрешены только HTTP(S)-адреса без пароля")
    if port and port not in {80, 443}:
        raise AdapterError("Разрешены только порты 80 и 443")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise AdapterError("Адрес внутренней сети запрещён")
    try:
        addresses = {
            a[4][0] for a in socket.getaddrinfo(host, port or (443 if p.scheme == "https" else 80))
        }
    except OSError as exc:
        raise AdapterError(f"Не удалось определить адрес сервера {host}") from exc
    if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
        raise AdapterError("Адрес внутренней, служебной или частной сети запрещён")
    return url


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_url(url, max_bytes=MAX_BYTES, timeout=25):
    """Use inherited proxy/CA configuration; every redirect is validated."""
    validate_url(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": "FinancialCultureMonitor/0.1", "Accept-Encoding": "identity"}
    )
    try:
        with urllib.request.build_opener(_PublicRedirects()).open(req, timeout=timeout) as response:
            validate_url(response.url)
            advertised = response.headers.get("Content-Length")
            if advertised and int(advertised) > max_bytes:
                raise AdapterError(f"Файл превышает допустимый размер {max_bytes} байт")
            chunks, length = [], 0
            while True:
                chunk = response.read(min(65536, max_bytes - length + 1))
                if not chunk:
                    break
                length += len(chunk)
                if length > max_bytes:
                    raise AdapterError(f"Файл превышает допустимый размер {max_bytes} байт")
                chunks.append(chunk)
            content = b"".join(chunks)
            return Download(
                content,
                response.url,
                response.headers.get("Content-Type", ""),
                hashlib.sha256(content).hexdigest(),
                response.headers.get("ETag", ""),
                response.headers.get("Last-Modified", ""),
            )
    except urllib.error.HTTPError as exc:
        raise AdapterError(
            f"HTTP {exc.code} от источника {urllib.parse.urlsplit(url).hostname}: {exc.reason}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AdapterError(f"Ошибка загрузки {urllib.parse.urlsplit(url).hostname}: {exc}") from exc


def _attr(source, name, default=""):
    return source.get(name, default) if isinstance(source, dict) else getattr(source, name, default)


def discover(source):
    """Find registered publication links; FNS index links are followed one level.

    Discovery fails explicitly on unreachable pages; no silent success using a
    previous file. A configured direct URL is checked as well as new page links.
    """
    adapter = _attr(source, "adapter")
    mapping = _attr(source, "mapping", {}) or {}
    page = _attr(source, "publications_url") or _attr(source, "url")
    direct = _attr(source, "url")
    if not page:
        raise AdapterError("Не задан адрес публикаций или файла")
    if mapping.get("direct_only") is True:
        page = direct or page
        if not direct and not re.search(r"\.(xlsx?|csv|json)(?:[?#]|$)", page, re.I):
            raise AdapterError("Для direct_only укажите прямой адрес файла.")
    if mapping.get("direct_only") is True or re.search(r"\.(xlsx?|csv|json)(?:[?#]|$)", page, re.I):
        return [
            {
                "url": page,
                "title": Path(urllib.parse.urlsplit(page).path).name,
                "published_at": mapping.get("published_at"),
            }
        ]
    response = fetch_url(page)
    soup = BeautifulSoup(response.content, "html.parser")
    pattern = mapping.get("link_pattern")
    if not pattern:
        pattern = {
            "cbr_deposits": r"02_27_dep_ind_excluding_escrow\.xlsx",
            "cbr_cards": r"/t6_\d{4}\.xlsx",
            "rosstat_income": r"urov[_-]10subg[_-]nm\.xlsx",
            "fns_social": r"/5ddk/\d+/",
        }.get(adapter, r"\.(xlsx|csv|json)(?:[?#]|$)")
    try:
        rx = re.compile(pattern, re.I)
    except re.error as exc:
        raise AdapterError("Некорректное выражение поиска ссылок") from exc
    candidates = []
    for a in soup.find_all("a", href=True):
        url = urllib.parse.urljoin(response.url, a["href"].replace("\\", "/"))
        title = a.get_text(" ", strip=True)
        if rx.search(urllib.parse.unquote(url)) or (
            adapter == "rosstat_income"
            and re.search(r"Среднедушевые денежные доходы населения по субъектам", title, re.I)
        ):
            if adapter == "cbr_cards":
                section = a.find_parent(class_="document-regular")
                context = _norm(section.get_text(" ", strip=True)) if section else ""
                if not all(
                    word in context
                    for word in ("расчетных", "кредитных", "карт", "территориальном")
                ):
                    continue
            if adapter == "fns_social" and not re.search(r"\.xlsx", url, re.I):
                release = fetch_url(url)
                release_soup = BeautifulSoup(release.content, "html.parser")
                text = release_soup.get_text(" ", strip=True)
                published = _publication_date(text)
                for link in release_soup.find_all("a", href=True):
                    file_url = urllib.parse.urljoin(release.url, link["href"])
                    if re.search(r"/77_5DDK_\d{8}\.xlsx", file_url, re.I):
                        candidates.append(
                            {
                                "url": file_url,
                                "title": title or text[:150],
                                "published_at": published,
                            }
                        )
            else:
                candidates.append({"url": url, "title": title, "published_at": None})
    if (
        direct
        and direct != page
        and not any(c["url"].casefold() == direct.casefold() for c in candidates)
    ):
        candidates.append(
            {
                "url": direct,
                "title": "Зарегистрированный файл",
                "published_at": mapping.get("published_at"),
            }
        )
    unique = {c["url"]: c for c in candidates}
    if not unique:
        raise AdapterError(
            "На зарегистрированной странице не найдены подходящие публикации; проверьте структуру и правило поиска"
        )
    if adapter == "fns_social" and mapping.get("profile") == FNS_PROFILE:
        return _fns_releases(unique.values())
    return sorted(unique.values(), key=lambda c: c["url"])


def _fns_releases(candidates):
    """Keep the most recent dated revision for each income year, never sort by URL."""
    years = {}
    for candidate in candidates:
        match = re.search(r"\bза (20\d{2}) год\b", _norm(candidate["title"]))
        filename = re.search(r"/77_5ddk_(20\d{2})0101\.xlsx(?:$|[?#])", candidate["url"], re.I)
        if not match or not filename or int(filename[1]) != int(match[1]) + 1:
            raise AdapterError("Год в названии выпуска 5-ДДК не согласуется с именем файла.")
        year = int(match[1])
        if year < 2024:
            continue
        if not candidate.get("published_at"):
            raise AdapterError(f"ФНС не указала дату выпуска за {year} год. Проверьте редакцию.")
        years.setdefault(year, []).append(candidate)
    if not years:
        raise AdapterError("Нет проверяемых выпусков 5-ДДК начиная с 2024 года.")
    selected = []
    for year, releases in sorted(years.items()):
        newest = max(c["published_at"] for c in releases)
        latest = [c for c in releases if c["published_at"] == newest]
        if len(latest) != 1:
            raise AdapterError(f"Найдено несколько редакций 5-ДДК за {year} год с одной датой.")
        selected.append({**latest[0], "report_year": year})
    return selected


def _publication_date(text):
    match = re.search(r"Дата публикации[:\s]+(\d{2}\.\d{2}\.\d{4})", text)
    return datetime.strptime(match[1], "%d.%m.%Y").date().isoformat() if match else None


def _norm(value):
    return " ".join(
        str("" if value is None else value).lower().replace("ё", "е").replace("\xa0", " ").split()
    )


def _territory(value):
    text = re.sub(r"^г[.\s]*", "", _norm(value))
    return text


def _decimal(value):
    if value is None or _norm(value) in {
        "",
        "…",
        "...",
        "-",
        "—",
        "нет данных",
        "н/д",
        "данные отсутствуют",
    }:
        return None, "missing"
    if _norm(value) in {"не применимо", "неприменимо", "n/a"}:
        return None, "na"
    try:
        number = Decimal(str(value).replace("\xa0", "").replace(" ", "").replace(",", ".").strip())
    except InvalidOperation as exc:
        raise AdapterError(f"Ожидалось числовое значение, получено: {str(value)[:100]}") from exc
    if not number.is_finite():
        raise AdapterError("Бесконечные и NaN-значения запрещены")
    return format(number, "f"), "value"


def _iso(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    match = re.search(r"\b(\d{2}\.\d{2}\.\d{4})\b", text)
    if match:
        return datetime.strptime(match[1], "%d.%m.%Y").date().isoformat()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise AdapterError(f"Не распознана дата: {text[:80]}") from exc


def _record(config, value, start, end=None, kind="flow", label="", provenance=None, **extra):
    number, state = _decimal(value)
    unit = config.get("unit")
    code = config.get("indicator_code")
    territory = config.get("territory")
    if not code or not unit or not territory:
        raise AdapterError("Задайте indicator_code, unit и territory в параметрах загрузчика")
    start = _iso(start)
    end = _iso(end or start)
    if start > end:
        raise AdapterError("Начало периода позже окончания")
    if kind not in {"stock", "flow", "cumulative"}:
        raise AdapterError("Укажите period_kind: stock, flow или cumulative")
    return {
        "indicator_code": code,
        "value": number,
        "data_state": state,
        "unit": unit,
        "territory": territory,
        "period_start": start,
        "period_end": end,
        "period_kind": kind,
        "period_label": label or (start if start == end else f"{start} — {end}"),
        "group": "",
        "answer": "",
        "numerator": None,
        "denominator": None,
        **{
            key: config[key]
            for key in ("question_version", "question_version_id")
            if config.get(key) is not None
        },
        "provenance": provenance or {},
        **extra,
    }


def _workbook(path):
    try:
        with zipfile.ZipFile(path) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNCOMPRESSED:
                raise AdapterError("Распакованный Excel превышает допустимый размер")
        w = load_workbook(path, read_only=False, data_only=True, keep_links=False)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise AdapterError("Ожидается файл XLSX (старый XLS сохраните как XLSX)") from exc
    if any(s.max_row > MAX_ROWS or s.max_column > 1000 for s in w):
        w.close()
        raise AdapterError("Таблица превышает допустимое число строк или столбцов")
    return w


def _cbr_deposits(path, config):
    w = _workbook(path)
    try:
        sheet_name = config.get("sheet", "итого")
        if sheet_name not in w.sheetnames:
            raise AdapterError("Не найден лист «итого»; структура файла Банка России изменилась")
        s = w[sheet_name]
        if "без учета счетов эскроу" not in _norm(s["A1"].value) or "млн руб" not in _norm(
            s["A1"].value
        ):
            raise AdapterError(
                "Заголовок/единицы файла вкладов не соответствуют определению без эскроу, млн руб."
            )
        if config.get("unit") != "млн руб.":
            raise AdapterError(
                "Единица источника вкладов — млн руб.; автоматическое преобразование не настроено"
            )
        rows = [
            r
            for r in range(3, s.max_row + 1)
            if _territory(s.cell(r, 1).value) == _territory(config.get("territory"))
        ]
        if len(rows) != 1:
            raise AdapterError("Территория вкладов не найдена или неоднозначна")
        result = []
        for col in range(2, s.max_column + 1):
            if not s.cell(2, col).value:
                continue
            at = _iso(s.cell(2, col).value)
            cell = s.cell(rows[0], col)
            result.append(
                _record(
                    config,
                    cell.value,
                    at,
                    kind="stock",
                    label=f"На {at}",
                    provenance={
                        "sheet": s.title,
                        "cell": cell.coordinate,
                        "header_cell": s.cell(2, col).coordinate,
                        "territory_cell": f"A{rows[0]}",
                    },
                )
            )
        return result
    finally:
        w.close()


def configuration_hold(adapter, config):
    """The queue, the UI and offline parsing use the same explicit approvals."""
    profile = config.get("profile")
    if profile in (CARDS_PROFILE, FNS_PROFILE):
        cards = profile == CARDS_PROFILE
        if (
            adapter != ("cbr_cards" if cards else "fns_social")
            or config.get("indicator_code") != (CARDS["total"][0] if cards else FNS[0])
            or _territory(config.get("territory")) != "москва"
            or config.get("unit") != ("тыс. ед." if cards else "чел.")
            or (cards and config.get("metric") != "total")
        ):
            return "Для проверенного ряда Москвы изменены загрузчик, код, территория или единица."
    elif profile and adapter in {"cbr_cards", "fns_social"}:
        return "Неизвестный профиль загрузки. Уточните определение показателя."
    if adapter == "cbr_cards" and (
        config.get("definition_confirmed") is not True
        or config.get("metric") not in ("total", "debit", "credit")
    ):
        return (
            "Определение карт не согласовано. Выберите все, расчётные или кредитные карты "
            "и подтвердите выбор в настройках."
        )
    if adapter in ("rosstat_income", "fns_social"):
        if config.get("structure_confirmed") is not True:
            if adapter == "fns_social":
                return (
                    "Структура формы не проверена. Сверьте год, строку и графу. "
                    "Число заявивших вычеты и число получивших их могут различаться."
                )
            return (
                "Автоматическая загрузка на паузе. Для проверки выберите сохранённый XLSX "
                "и сверьте территорию, единицы и периоды."
            )
        if adapter == "fns_social" and profile == FNS_PROFILE:
            return ""
        cells = config.get("cells")
        if (
            not isinstance(cells, list)
            or not cells
            or not all(
                isinstance(cell, dict) and cell.get("value_cell") and cell.get("period_start")
                for cell in cells
            )
        ):
            return "Задайте список cells с адресами ячеек и периодами наблюдений."
    return ""


def _cbr_cards(path, config):
    if reason := configuration_hold("cbr_cards", config):
        raise AdapterError(reason)
    if config.get("unit") != "тыс. ед.":
        raise AdapterError("Единица территориальной таблицы 6 — тыс. ед.")
    col = {"total": 3, "debit": 4, "credit": 5}[config["metric"]]
    w = _workbook(path)
    try:
        result = []
        for s in w:
            if not re.fullmatch(r"на\s+\d{2}\.\d{2}\.\d{4}", s.title, re.I):
                continue
            if "карт" not in _norm(s["A1"].value) or "территориальн" not in _norm(s["A1"].value):
                raise AdapterError("Заголовок не соответствует территориальной таблице 6")
            if "тыс. ед" not in _norm(s["G3"].value):
                raise AdapterError("Изменились единицы таблицы карт")
            expected = {3: "всего", 4: "расчетные", 5: "кредитные"}[col]
            header = s.cell(5 if col == 3 else 6, col).value
            if expected not in _norm(header):
                raise AdapterError("Изменилась структура столбцов таблицы карт")
            rows = [
                r
                for r in range(8, s.max_row + 1)
                if _territory(s.cell(r, 2).value) == _territory(config.get("territory"))
            ]
            if len(rows) != 1:
                raise AdapterError("Территория не найдена или неоднозначна в таблице карт")
            at = _iso(s["A2"].value)
            if at != _iso(s.title):
                raise AdapterError("Дата в заголовке таблицы карт отличается от даты листа")
            if config.get("profile") == CARDS_PROFILE:
                result.extend(_issued_cards(s, rows[0], at, config))
                continue
            cell = s.cell(rows[0], col)
            result.append(
                _record(
                    config,
                    cell.value,
                    at,
                    kind="stock",
                    label=f"На {at}",
                    provenance={
                        "sheet": s.title,
                        "cell": cell.coordinate,
                        "metric": config["metric"],
                        "definition_confirmed": True,
                    },
                )
            )
        if not result:
            raise AdapterError("Не найдены датированные листы территориальной таблицы 6")
        return result
    finally:
        w.close()


def _issued_cards(sheet, row, at, config):
    headers = {
        "C4": "количество платежных карт",
        "C5": "всего",
        "D6": "расчетные",
        "E6": "кредитные",
    }
    if any(_norm(sheet[cell].value) != value for cell, value in headers.items()):
        raise AdapterError("В таблице 6 изменились заголовки всех карт или их составляющих.")
    if "эмитирован" not in _norm(sheet["A1"].value):
        raise AdapterError("В таблице 6 нет заголовка о выпуске карт.")
    values = {}
    records = []
    for metric, col in (("total", 3), ("debit", 4), ("credit", 5)):
        cell = sheet.cell(row, col)
        raw, state = _decimal(cell.value)
        if state != "value":
            raise AdapterError(f"Не заполнена ячейка {cell.coordinate} таблицы 6.")
        # Thousand cards, so the smallest physical increment is 0.001.
        original = Decimal(raw)
        if not 0 <= original < 10**12:
            raise AdapterError("Недопустимое количество выпущенных карт.")
        amount = original.quantize(Decimal("0.001"))
        if abs(original - amount) > Decimal("0.0000001"):
            raise AdapterError("Значение таблицы 6 не соответствует целому числу карт.")
        values[metric] = amount
        records.append(
            _record(
                {**config, "indicator_code": CARDS[metric][0]},
                amount,
                at,
                kind="stock",
                label=f"На {at}",
                provenance={
                    "sheet": sheet.title,
                    "cell": cell.coordinate,
                    "metric": metric,
                    "definition_confirmed": True,
                    "profile": CARDS_PROFILE,
                },
            )
        )
    if values["total"] != values["debit"] + values["credit"]:
        raise AdapterError(f"На {at} итог таблицы 6 не равен сумме расчётных и кредитных карт.")
    return records


def _fns_simplified(path, config):
    """Read only people granted social deductions under the simplified procedure."""
    workbook = _workbook(path)
    try:
        if "Титульный лист" not in workbook.sheetnames:
            raise AdapterError("В форме 5-ДДК отсутствует титульный лист.")
        cover = workbook["Титульный лист"]
        year_match = re.search(
            r"декларировании доходов физическими лицами за (20\d{2}) год", _norm(cover["B5"].value)
        )
        if not year_match or "5-ддк" not in _norm(cover["F8"].value):
            raise AdapterError("Не удалось подтвердить форму 5-ДДК или налоговый год.")
        year = int(year_match[1])
        if year < 2024 or year != config.get("report_year", year):
            raise AdapterError("Налоговый год 5-ДДК не соответствует выпуску.")
        if _norm(cover["C13"].value) != "77" or _norm(cover["D13"].value) not in {
            "город федерального значения москва",
            "г. москва",
            "москва",
        }:
            raise AdapterError("В форме 5-ДДК не подтверждена территория Москвы с кодом 77.")
        old = year == 2024
        sheet_name, code_col, value_col = ("Раздел 3", "D", "E") if old else ("Раздел 2", "B", "C")
        if sheet_name not in workbook.sheetnames:
            raise AdapterError(f"В форме 5-ДДК за {year} год отсутствует лист «{sheet_name}».")
        sheet = workbook[sheet_name]
        heading = _norm(sheet["A1"].value)
        column = _norm(sheet[value_col + "3"].value)
        year_heading = column if old else heading
        if (
            "налоговых вычетов в упрощенном порядке" not in heading
            or f"по доходам {year} года" not in year_heading
            or _norm(sheet[code_col + "3"].value) != "код строки"
            or (
                not old
                and column
                != "количество налогоплательщиков, которым предоставлены налоговые вычеты (чел.)"
            )
        ):
            raise AdapterError("В 5-ДДК изменились заголовки раздела, год или единица измерения.")
        matches = [c.row for c in sheet[code_col] if _norm(c.value) == "3050"]
        if len(matches) != 1:
            raise AdapterError("В разделе упрощённых вычетов нужна одна строка с кодом 3050.")
        row = matches[0]
        label = _norm(sheet[f"A{row}"].value)
        # Both published formats cover the same subparagraphs of Article 219.
        # A changed list or dropped exclusion would silently change the population.
        references = re.findall(r"\d+(?:\.\d+)?", label)
        scope = ["2", "3", "4", "7", "1", "219"]
        expected = ["221.1", *scope] if old else [*scope, "221.1"]
        if (
            references != expected
            or "за исключением" not in label
            or "стоимости лекарственных препаратов" not in label
        ):
            raise AdapterError("Изменился состав социальных вычетов в строке 3050 формы 5-ДДК.")
        if not all(
            token in label
            for token in (
                "социальные налоговые вычеты",
                "предоставлен",
                "221.1",
                "219",
                "в упрощенном порядке",
            )
        ) or (
            old
            and not (label.startswith("количество налогоплательщиков") and label.endswith("(чел.)"))
        ):
            raise AdapterError("Изменилось определение получателей в строке 3050 формы 5-ДДК.")
        cell = sheet[f"{value_col}{row}"]
        number, state = _decimal(cell.value)
        if state != "value" or not 0 <= Decimal(number) < 10**10 or Decimal(number) % 1:
            raise AdapterError("В строке 3050 требуется целое число получателей вычета.")
        return [
            _record(
                config,
                number,
                f"{year}-01-01",
                f"{year}-12-31",
                label=f"{year} год",
                provenance={
                    "sheet": sheet.title,
                    "cell": cell.coordinate,
                    "row_code": "3050",
                    "profile": FNS_PROFILE,
                    "report_year": year,
                },
            )
        ]
    finally:
        workbook.close()


def _wide_series(path, config, kind):
    """Explicit headers/cells for offline Rosstat/FNS; never infer unit/period."""
    if reason := configuration_hold(kind, config):
        raise AdapterError(reason)
    if kind == "fns_social" and config.get("profile") == FNS_PROFILE:
        return _fns_simplified(path, config)
    return _generic_xlsx(path, config)


def table_rows(records, *, limit, header_row=1, strict_width=False):
    """Map named columns without silently discarding data or overwriting values."""
    header = next(records, ())
    names = [str(x).strip() if x is not None else "" for x in header]
    columns = {name: index for index, name in enumerate(names) if name}
    if not columns:
        raise AdapterError("В таблице нет заголовков столбцов.")
    if len(columns) != sum(bool(name) for name in names):
        raise AdapterError("Повторяющиеся имена столбцов. У каждого столбца должно быть своё имя.")
    last = max(columns.values())
    for number, row in enumerate(records, header_row + 1):
        if number - header_row > limit:
            raise AdapterError(f"В таблице больше {limit} строк. Разделите файл.")
        if not any(value is not None and value != "" for value in row):
            continue
        if strict_width and len(row) <= last:
            raise AdapterError(f"Строка {number} короче заголовка. Проверьте разделители.")
        if any(
            (i >= len(names) or not names[i]) and value is not None and value != ""
            for i, value in enumerate(row)
        ):
            raise AdapterError(f"Строка {number} содержит данные в столбце без заголовка.")
        yield number, {name: row[i] if i < len(row) else None for name, i in columns.items()}


def csv_rows(path, *, limit, encoding="utf-8-sig", delimiter=None):
    try:
        with path.open(encoding=encoding, newline="") as stream:
            if delimiter is None:
                try:
                    delimiter = csv.Sniffer().sniff(stream.readline(), delimiters=",;\t").delimiter
                except csv.Error:
                    delimiter = ","
                stream.seek(0)
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            yield from table_rows(reader, limit=limit, strict_width=True)
    except UnicodeDecodeError as exc:
        raise AdapterError(f"Проверьте кодировку CSV. Ожидается {encoding}.") from exc
    except csv.Error as exc:
        raise AdapterError("Не удалось прочитать CSV. Проверьте кавычки и разделители.") from exc


def read_json(path):
    def unique_fields(pairs):
        data = {}
        for key, value in pairs:
            if key in data:
                raise AdapterError(f"Повторяется поле JSON «{key[:80]}».")
            data[key] = value
        return data

    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    except UnicodeDecodeError as exc:
        raise AdapterError("Сохраните JSON в кодировке UTF-8.") from exc
    except json.JSONDecodeError as exc:
        raise AdapterError(f"Ошибка JSON в строке {exc.lineno}, столбце {exc.colno}.") from exc


def _generic_xlsx(path, config):
    w = _workbook(path)
    try:
        result = []
        for marker in config.get("expected_markers", []):
            marker_sheet = marker.get("sheet", config.get("sheet", w.sheetnames[0]))
            if marker_sheet not in w.sheetnames or _norm(marker["text"]) not in _norm(
                w[marker_sheet][marker["cell"]].value
            ):
                raise AdapterError(
                    f"Изменился контрольный заголовок/территория/единица: {marker_sheet}!{marker['cell']}"
                )
        if config.get("cells"):
            for spec in config["cells"]:
                sheet = spec.get("sheet", config.get("sheet"))
                if sheet not in w.sheetnames:
                    raise AdapterError(f"Не найден лист {sheet}")
                s = w[sheet]
                cell = s[spec["value_cell"]]
                if spec.get("expected_header"):
                    actual = str(s[spec["header_cell"]].value or "")
                    if _norm(spec["expected_header"]) not in _norm(actual):
                        raise AdapterError(f"Изменился заголовок {sheet}!{spec['header_cell']}")
                merged = {**config, **spec}
                result.append(
                    _record(
                        merged,
                        cell.value,
                        spec["period_start"],
                        spec.get("period_end"),
                        spec.get("period_kind", "flow"),
                        spec.get("period_label", ""),
                        {"sheet": sheet, "cell": cell.coordinate, "configured_mapping": True},
                    )
                )
        else:
            sheet = config.get("sheet", w.sheetnames[0])
            if sheet not in w.sheetnames:
                raise AdapterError(f"Не найден лист {sheet}")
            s = w[sheet]
            header_row = int(config.get("header_row", 1))
            records = s.iter_rows(min_row=header_row, values_only=True)
            rows = (
                (row, {"sheet": s.title, "row": number})
                for number, row in table_rows(records, header_row=header_row, limit=MAX_ROWS)
            )
            result = _mapped_rows(rows, config)
        return _validate_records(result, config)
    finally:
        w.close()


def _mapped_rows(rows, config):
    mapping = config.get("fields", {})
    out = []
    for row, provenance in rows:
        if mapping and any(name not in row for name in mapping.values()):
            raise AdapterError("В файле нет столбца из настройки fields. Сверьте заголовки.")
        record = {k: row[v] for k, v in mapping.items()} if mapping else dict(row)
        if config.get("territory_filter"):
            if _territory(record.get("territory")) != _territory(config["territory_filter"]):
                continue
        merged = {**config, **{k: v for k, v in record.items() if v is not None}}
        if not merged.get("period_start"):
            raise AdapterError("Не задан период; дата загрузки не заменяет дату наблюдения")
        if "value" not in record and record.get("data_state") not in ("missing", "na"):
            raise AdapterError("В записи нет поля value. Проверьте соответствие столбцов.")
        value = record.get("value")
        r = _record(
            merged,
            value,
            merged["period_start"],
            merged.get("period_end"),
            merged.get("period_kind", "flow"),
            merged.get("period_label", ""),
            provenance,
        )
        for key in ("group", "answer", "base"):
            if record.get(key) is not None:
                r[key] = str(record[key])
        for key in ("numerator", "denominator"):
            if record.get(key) is not None:
                r[key], state = _decimal(record[key])
                if state != "value":
                    r[key] = None
        if record.get("data_state") not in (None, "", "missing", "na", "value"):
            raise AdapterError("Неизвестный статус значения.")
        if record.get("data_state") == "value" and r["value"] is None:
            raise AdapterError("Для статуса value необходимо число.")
        if record.get("data_state") in {"missing", "na"}:
            if r["value"] is not None:
                raise AdapterError("Статус отсутствующих данных несовместим с числом")
            r["data_state"] = record["data_state"]
        out.append(r)
    return out


def _validate_records(records, config):
    seen = set()
    for r in records:
        if config.get("territory") and _territory(r["territory"]) != _territory(
            config["territory"]
        ):
            raise AdapterError("Территория записи не соответствует настройке источника")
        if config.get("unit") and r["unit"] != config["unit"]:
            raise AdapterError("Единица записи не соответствует настройке источника")
        key = tuple(
            str(r.get(k, ""))
            for k in (
                "indicator_code",
                "territory",
                "period_start",
                "period_end",
                "period_kind",
                "group",
                "answer",
                "question_version",
                "question_version_id",
            )
        )
        if key in seen:
            raise AdapterError("Дубли наблюдений внутри загружаемого файла")
        seen.add(key)
        if r.get("denominator") is not None and Decimal(r["denominator"]) <= 0:
            raise AdapterError("Знаменатель должен быть положительным")
        if r.get("numerator") is not None and r.get("denominator") is not None:
            if not 0 <= Decimal(r["numerator"]) <= Decimal(r["denominator"]):
                raise AdapterError("Числитель вне диапазона 0…знаменатель")
    return records


def parse_file(path, adapter, config):
    config = dict(config or {})
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise AdapterError("Файл превышает 25 МиБ")
    if adapter == "cbr_deposits":
        records = _cbr_deposits(path, config)
    elif adapter == "cbr_cards":
        records = _cbr_cards(path, config)
    elif adapter in {"rosstat_income", "fns_social"}:
        records = _wide_series(path, config, adapter)
    elif adapter == "xlsx":
        records = _generic_xlsx(path, config)
    elif adapter == "json":
        data = read_json(path)
        if isinstance(data, dict):
            data = data.get(config.get("records_key", "records"))
        if (
            not isinstance(data, list)
            or len(data) > MAX_ROWS
            or not all(isinstance(r, dict) for r in data)
        ):
            raise AdapterError("JSON должен содержать массив записей (не более 50000)")
        records = _mapped_rows([(r, {"row": i + 1}) for i, r in enumerate(data)], config)
    elif adapter == "csv":
        rows = (
            (row, {"row": i})
            for i, row in csv_rows(
                path,
                limit=MAX_ROWS,
                encoding=config.get("encoding", "utf-8-sig"),
                delimiter=config.get("delimiter"),
            )
        )
        records = _mapped_rows(rows, config)
    else:
        raise AdapterError(f"Неизвестный адаптер: {adapter}")
    if not records:
        raise AdapterError("Файл не содержит записей по заданным условиям")
    return _validate_records(records, config)


PILOT_SOURCES = [
    {
        "name": "Банк России · вклады без эскроу · Москва",
        "url": "https://www.cbr.ru/vfs/statistics/banksector/borrowings/02_27_dep_ind_excluding_escrow.xlsx",
        "publications_url": "https://www.cbr.ru/statistics/bank_sector/sors/",
        "adapter": "cbr_deposits",
        "territory": "Москва",
        "unit": "млн руб.",
        "mapping": {
            "indicator_code": "cbr_deposits_moscow",
            "territory": "Москва",
            "unit": "млн руб.",
            "sheet": "итого",
        },
    },
    {
        "name": "Банк России · карты, таблица 6 · Москва",
        "url": "",
        "publications_url": "https://www.cbr.ru/statistics/nps/psrf/",
        "adapter": "cbr_cards",
        "territory": "Москва",
        "unit": "тыс. ед.",
        "mapping": {
            "indicator_code": CARDS["total"][0],
            "profile": CARDS_PROFILE,
            "territory": "Москва",
            "unit": "тыс. ед.",
            "definition_confirmed": True,
            "metric": "total",
        },
    },
    {
        "name": "Росстат · среднедушевые денежные доходы · Москва",
        "url": "",
        "publications_url": "https://rosstat.gov.ru/folder/13397",
        "adapter": "rosstat_income",
        "territory": "Москва",
        "unit": "руб./мес.",
        "mapping": {
            "indicator_code": "rosstat_income_moscow",
            "territory": "Москва",
            "unit": "руб./мес.",
            "structure_confirmed": False,
            "cells": [],
        },
    },
    {
        "name": "ФНС · социальные вычеты 5-ДДК · Москва",
        "url": "",
        "publications_url": "https://www.nalog.gov.ru/rn77/related_activities/statistics_and_analytics/forms/5ddk/",
        "adapter": "fns_social",
        "territory": "Москва",
        "unit": "чел.",
        "mapping": {
            "indicator_code": FNS[0],
            "profile": FNS_PROFILE,
            "territory": "Москва",
            "unit": "чел.",
            "structure_confirmed": True,
        },
    },
]
