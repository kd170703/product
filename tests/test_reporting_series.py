"""Synthetic fixtures for the reporting series. Never call a public site in CI."""

import hashlib
import io
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from openpyxl import Workbook

from monitoring.models import Indicator, Observation, ObservationVersion, Source
from monitoring.services.adapters import (
    AdapterError,
    Download,
    PILOT_SOURCES,
    _fns_releases,
    parse_file,
)
from monitoring.services.reporting_series import FNS, CARDS
from monitoring.services.selectors import latest_overview
from monitoring.services.workers import claim_run, enqueue_source, execute_run


def fns_book(year, value, changes=None):
    book = Workbook()
    cover = book.active
    cover.title = "Титульный лист"
    cover["B5"] = f"О декларировании доходов физическими лицами за {year} год"
    cover["F8"] = "Форма № 5-ДДК"
    cover["C13"] = "77"
    cover["D13"] = "г. Москва"
    other = book.create_sheet("Раздел 1")
    other["B10"], other["C10"], other["I10"] = 1050, "X", 999999
    old = year == 2024
    sheet = book.create_sheet("Раздел 3" if old else "Раздел 2")
    sheet["A1"] = "Сведения о представлении налоговых вычетов в упрощенном порядке"
    label = (
        "Социальные налоговые вычеты по пп. 2, 3 (за исключением стоимости лекарственных "
        "препаратов), 4 и 7 п. 1 ст. 219 НК РФ"
    )
    if old:
        sheet["D3"], sheet["E3"] = "Код строки", f"По доходам {year} года"
        sheet["A9"] = (
            "Количество налогоплательщиков, которым по статье 221.1 предоставлены "
            + label
            + " в упрощенном порядке (чел.)"
        )
        sheet["D9"], sheet["E9"] = 3050, value
    else:
        sheet["A1"] = sheet["A1"].value + f" по доходам {year} года"
        sheet["B3"] = "Код строки"
        sheet["C3"] = "Количество налогоплательщиков, которым предоставлены налоговые вычеты (чел.)"
        sheet["A7"] = label + ", предоставленные по статье 221.1 в упрощенном порядке"
        sheet["B7"], sheet["C7"], sheet["D7"] = 3050, value, 999999
    for cell, new_value in (changes or {}).items():
        if cell.startswith("cover."):
            cover[cell.split(".")[1]] = new_value
        else:
            sheet[cell] = new_value
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def candidate(year, revision=1):
    return {
        "title": f"Отчёт по форме № 5-ДДК за {year} год",
        "url": f"https://example.org/{year}_{revision}/77_5DDK_{year + 1}0101.xlsx",
        "published_at": f"{year + 1}-{revision:02}-10",
    }


class ReportingSeriesTests(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.media = override_settings(MEDIA_ROOT=self.root)
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.mappings = {s["adapter"]: s["mapping"] for s in PILOT_SOURCES}

    def parse(self, content, **kwargs):
        path = self.root / "example.xlsx"
        path.write_bytes(content)
        return parse_file(path, "fns_social", {**self.mappings["fns_social"], **kwargs})

    def test_simplified_recipients_are_annual_and_do_not_use_the_declaration_column(self):
        for year, cell in [(2024, "E9"), (2025, "C7"), (2026, "C7")]:
            with self.subTest(year=year):
                (row,) = self.parse(fns_book(year, 0), report_year=year)
                self.assertEqual(row["indicator_code"], FNS[0])
                self.assertEqual(row["value"], "0")
                self.assertEqual(row["period_start"], f"{year}-01-01")
                self.assertEqual(row["period_end"], f"{year}-12-31")
                self.assertEqual(row["provenance"]["cell"], cell)

    def test_unverified_fns_columns_rows_and_regions_fail_closed(self):
        changes = [
            {"cover.C13": 50},
            {"cover.D13": "Московская область"},
            {"cover.F8": "5-НДФЛ"},
            {"A7": "Заявившие вычеты"},
            {
                "A7": "Социальные налоговые вычеты по пп. 2, 3, 4 и 7 п. 1 ст. 219 НК РФ, предоставленные по статье 221.1 в упрощенном порядке"
            },
            {
                "A7": "Социальные налоговые вычеты по пп. 2, 3 (за исключением стоимости лекарственных препаратов), 4, 5 и 7 п. 1 ст. 219, предоставленные по статье 221.1 в упрощенном порядке"
            },
            {"B7": 1050},
            {"C3": "Сумма в тыс. руб."},
            {"B8": 3050},
            {"C7": "X"},
            {"C7": -2},
            {"C7": 2.5},
            {"C7": None},
            {"A1": "По доходам 2023 года"},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(AdapterError):
                self.parse(fns_book(2025, 1, change))
        with self.assertRaisesRegex(AdapterError, "Налоговый год"):
            self.parse(fns_book(2024, 1), report_year=2025)
        for setting in (
            {"indicator_code": "legacy"},
            {"unit": "руб."},
            {"territory": "Россия"},
            {"structure_confirmed": False},
        ):
            with self.subTest(setting=setting), self.assertRaises(AdapterError):
                self.parse(fns_book(2024, 7), **setting)

    def test_cards_reconcile_total_and_separate_subsets_on_one_stock_date(self):
        path = self.root / "cards.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "на 01.04.2026"
        base = {
            "A1": "Количество расчетных и кредитных карт, эмитированных в территориальном разрезе",
            "A2": sheet.title,
            "G3": "тыс. ед.",
            "C4": "Количество платежных карт",
            "C5": "всего",
            "D6": "расчетные",
            "E6": "кредитные",
            "B15": "г. Москва",
            "C15": "15.001000000001",
            "D15": 12,
            "E15": 3.001,
            "F15": 800,
            "G15": 999,
        }

        def parse(change):
            for key, value in {**base, **change}.items():
                sheet[key] = value
            book.save(path)
            return parse_file(path, "cbr_cards", self.mappings["cbr_cards"])

        rows = parse({})
        self.assertEqual([r["value"] for r in rows], ["15.001", "12.000", "3.001"])
        self.assertEqual([r["indicator_code"] for r in rows], [s[0] for s in CARDS.values()])
        self.assertTrue(
            all(r["period_kind"] == "stock" and r["period_start"] == "2026-04-01" for r in rows)
        )
        for change in [
            {"C15": 13},
            {"E15": -1},
            {"A2": "на 01.07.2026"},
            {"C4": "Активные карты"},
            {"B15": "Московская область"},
            {"D15": None},
            {"C15": "15.00162"},
            {"E6": "расчетные"},
        ]:
            with self.subTest(change=change), self.assertRaises(AdapterError):
                parse(change)

    def test_release_selection_uses_publication_date_not_sort_order_or_file_year(self):
        selected = _fns_releases([candidate(2025), candidate(2024), candidate(2025, 2)])
        self.assertEqual([x["report_year"] for x in selected], [2024, 2025])
        self.assertEqual(selected[-1]["url"], candidate(2025, 2)["url"])
        for invalid in [
            {"title": "За 2023 год"},
            {"published_at": None},
            {"url": "https://example.org/file.xlsx"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(AdapterError):
                _fns_releases([{**candidate(2025), **invalid}])
        with self.assertRaisesRegex(AdapterError, "несколько редакций"):
            _fns_releases([candidate(2025), {**candidate(2025, 2), "published_at": "2026-01-10"}])

    def test_scheduler_uses_one_observation_per_year_and_preserves_a_revision(self):
        call_command("bootstrap", stdout=io.StringIO())
        source = Source.objects.get(bootstrap_key="fns_social")
        files = {
            candidate(2024)["url"]: fns_book(2024, 7),
            candidate(2025)["url"]: fns_book(2025, 8),
            candidate(2025, 2)["url"]: fns_book(2025, 9),
        }

        def download(url):
            return Download(
                files[url], url, "application/octet-stream", hashlib.sha256(files[url]).hexdigest()
            )

        def run(revision):
            enqueue_source(source)
            job = claim_run()
            with (
                patch(
                    "monitoring.services.workers.discover",
                    return_value=_fns_releases([candidate(2024), candidate(2025, revision)]),
                ),
                patch("monitoring.services.workers.fetch_url", side_effect=download),
            ):
                execute_run(job)
            job.refresh_from_db()
            return job

        self.assertEqual(run(1).result["versions_created"], 2)
        self.assertEqual(run(2).result["versions_created"], 1)
        self.assertEqual(run(2).result["versions_created"], 0)
        with self.assertLogs("monitoring.services.workers", level="ERROR"):
            rejected = run(1)
        self.assertIn("более новая редакция", rejected.log)
        self.assertEqual(Observation.objects.count(), 2)
        self.assertEqual(ObservationVersion.objects.count(), 3)
        current = Observation.objects.get(period_start=date(2025, 1, 1)).current_version
        self.assertEqual((current.value, current.publication_date), (9, date(2026, 2, 10)))

        self.assertEqual([x["value_display"] for x in latest_overview()], ["9"])
        current.status = "pending"
        current.save(update_fields=["status"])
        self.assertEqual([x["value_display"] for x in latest_overview()], ["7"])
        Indicator.objects.filter(source=source).update(is_active=False)
        self.assertEqual(latest_overview(), [])

    def test_explicit_upgrade_only_changes_original_unused_templates(self):
        from monitoring.management.commands.bootstrap import LEGACY_MAPPINGS

        for spec in PILOT_SOURCES:
            key = spec["adapter"]
            if key not in LEGACY_MAPPINGS:
                continue
            mapping = {**LEGACY_MAPPINGS[key], "unit": spec["unit"], "territory": "Москва"}
            if key == "fns_social":
                mapping["sheet"] = "Моя версия"
            source = Source.objects.create(**{**spec, "bootstrap_key": key, "mapping": mapping})
            Indicator.objects.create(
                source=source,
                code=mapping["indicator_code"],
                name="Старый реестр",
                section="statistics",
            )
        call_command("bootstrap", stdout=io.StringIO())
        cards = Source.objects.get(bootstrap_key="cbr_cards")
        self.assertTrue(cards.import_block_reason)
        call_command("bootstrap", "--update-sources", stdout=io.StringIO())
        cards.refresh_from_db()
        self.assertFalse(cards.import_block_reason)
        self.assertEqual(Indicator.objects.filter(source=cards).count(), 4)
        self.assertEqual(Indicator.objects.filter(name="Старый реестр").count(), 2)
        self.assertEqual(
            Source.objects.get(bootstrap_key="fns_social").mapping["sheet"], "Моя версия"
        )
        self.assertFalse(Indicator.objects.filter(code=FNS[0]).exists())
