"""Read Pensionsmyndigheten's premium pension fund list and price files."""

import csv
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from urllib.parse import quote, unquote, urljoin
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import xlrd
from bs4 import BeautifulSoup
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .fund_data import decimal_string
from .providers.http import open_url
from .quotes import ISIN

ORIGIN = "https://www.pensionsmyndigheten.se"
STATISTICS = f"{ORIGIN}/statistik-och-rapporter/statistik/statistik-for-premiepension"
DAILY_PRICES = "https://static.pensionsmyndigheten.se/fond/kurser.csv"
WORKBOOK_ERRORS = (BadZipFile, InvalidFileException, ParseError, xlrd.XLRDError)


def download(url: str) -> bytes:
    with open_url(url, timeout=60) as response:
        return response.read()


def files() -> tuple[str, dict[int, str]]:
    page = BeautifulSoup(download(STATISTICS), "html.parser")
    fund_lists = {}
    prices = {}
    for link in page.select("a[href]"):
        href = unquote(link["href"])
        if match := re.search(
            r"/lista-alla-fonder/[^/]*?(\d{4})\.xls$", href, re.IGNORECASE
        ):
            fund_lists[int(match[1])] = urljoin(STATISTICS, quote(href, safe=":/"))
        if match := re.search(
            r"/historiska-fondkurser/[^/]*?(\d{4})\s*\.(?:xlsx?|txt)$",
            href,
            re.IGNORECASE,
        ):
            prices[int(match[1])] = urljoin(STATISTICS, quote(href, safe=":/"))
    if not fund_lists:
        raise ValueError("Pensionsmyndigheten's fund list is missing")
    return fund_lists[max(fund_lists)], prices


def fund_list(url: str) -> list[dict]:
    try:
        workbook = xlrd.open_workbook(file_contents=download(url))
    except xlrd.XLRDError as error:
        raise ValueError("Could not read Pensionsmyndigheten's fund list") from error
    sheet = workbook.sheet_by_index(0)
    published_on = date.fromisoformat(sheet.name.rsplit(maxsplit=1)[-1]).isoformat()
    columns = {" ".join(name.split()): i for i, name in enumerate(sheet.row_values(0))}
    fields = {
        "fund_number": "FONDNUMMER",
        "isin": "ISIN/EXTERNT ID",
        "currency": "NOTERINGS VALUTA",
        "before_rebate": "AVGIFT FÖRE RABATT",
        "after_rebate": "FONDAVGIFT",
        "started_on": "STARTDATUM",
        "ended_on": "AVSLUTSDATUM",
        "source_status": "FONDSTATUS",
    }
    indexes = {field: columns[label] for field, label in fields.items()}
    records = []
    for index in range(1, sheet.nrows):
        row = sheet.row_values(index)
        record = {field: row[i] for field, i in indexes.items()}
        isin = str(record["isin"]).strip()
        number = record["fund_number"]
        if not ISIN.fullmatch(isin) or not isinstance(number, (int, float)):
            continue
        records.append(
            record
            | {
                "isin": isin,
                "fund_number": f"{int(number):06d}",
                "currency": record["currency"].strip(),
                "observed_on": published_on,
                "source_url": url,
            }
        )
    return records


def collect(tracked: set[str]) -> dict[str, dict]:
    url, _ = files()
    result = {}
    for record in fund_list(url):
        isin = record["isin"]
        if isin not in tracked or record["currency"] != "SEK":
            continue
        ppm = result.setdefault(isin, {"listings": [], "fees": []})
        provenance = {
            field: record[field]
            for field in ("fund_number", "observed_on", "source_url")
        }
        dates = {
            field: date.fromisoformat(record[field]).isoformat()
            for field in ("started_on", "ended_on")
            if record[field]
        }
        status = {1: "active", 5: "ended"}.get(record["source_status"], "unknown")
        ppm["listings"].append(provenance | dates | {"status": status})
        fees = {
            field: decimal_string(record[field])
            for field in ("before_rebate", "after_rebate")
            if isinstance(record[field], (int, float))
        }
        if fees:
            ppm["fees"].append(provenance | fees)
    return result


def daily_prices() -> dict[tuple[str, str], Decimal]:
    result = {}
    for row in csv.reader(
        StringIO(download(DAILY_PRICES).decode("latin-1")), delimiter=";"
    ):
        try:
            number, _, buy, sell, day = row
            buy, sell = (
                Decimal(value.strip().replace(",", ".")) for value in (buy, sell)
            )
            day = date.fromisoformat(day.strip()).isoformat()
        except (InvalidOperation, ValueError):
            continue
        if buy == sell and buy > 0:
            result[number, day] = buy
    return result


def _annual_sheets(url: str) -> Iterator[tuple[Iterable[Sequence], int | None]]:
    content = download(url)
    if url.endswith(".txt"):
        yield csv.reader(StringIO(content.decode("latin-1")), delimiter="\t"), None
    elif url.endswith(".xls"):
        workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        try:
            for index in range(workbook.nsheets):
                sheet = workbook.sheet_by_index(index)
                yield (
                    (sheet.row_values(i) for i in range(sheet.nrows)),
                    workbook.datemode,
                )
                workbook.unload_sheet(index)
        finally:
            workbook.release_resources()
    else:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
        try:
            for sheet in workbook.worksheets:
                yield sheet.values, None
        finally:
            workbook.close()


def _column_name(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore")
    name = " ".join(text.decode("ascii").lower().replace("_", " ").split())
    return "fondnummer" if name == "fond-nr" else name


def historical_prices(url: str, numbers: set[str]) -> dict[tuple[str, str], Decimal]:
    prices, _ = historical_series(url, numbers)
    return prices


def historical_series(
    url: str, numbers: set[str]
) -> tuple[dict[tuple[str, str], Decimal], set[tuple[str, str]]]:
    prices = {}
    ambiguous = set()
    found_header = False
    for sheet, datemode in _annual_sheets(url):
        rows = iter(sheet)
        header = next((row for row in rows if any(row)), ())
        columns = {_column_name(name): i for i, name in enumerate(header)}
        if "fondnummer" not in columns:
            continue
        found_header = True
        number, buy, sell, buy_fx, sell_fx = (
            columns[key]
            for key in (
                "fondnummer",
                "fondkurs kop",
                "fondkurs salj",
                "valutakurs kop",
                "valutakurs salj",
            )
        )
        day = columns["datum"] if "datum" in columns else columns["fondkurs datum"]
        last_column = max(number, day, buy, sell, buy_fx, sell_fx)
        for row in rows:
            if len(row) <= last_column:
                continue
            raw_number = row[number]
            number_text = str(raw_number).strip().removesuffix(".0")
            if not number_text.isdigit():
                continue
            fund_number = number_text.zfill(6)
            if fund_number not in numbers:
                continue
            raw_day = row[day]
            try:
                if isinstance(raw_day, datetime):
                    valuation = raw_day.date()
                elif datemode is not None and isinstance(raw_day, (int, float)):
                    valuation = xlrd.xldate_as_datetime(raw_day, datemode).date()
                else:
                    valuation = date.fromisoformat(str(raw_day).strip())
            except (InvalidOperation, ValueError):
                continue
            key = fund_number, valuation.isoformat()
            try:
                buy_price, sell_price, buy_rate, sell_rate = (
                    Decimal(str(row[i]).strip().replace(",", "."))
                    for i in (buy, sell, buy_fx, sell_fx)
                )
            except (InvalidOperation, ValueError):
                ambiguous.add(key)
                continue
            if (
                not buy_price.is_finite()
                or not sell_price.is_finite()
                or not buy_rate.is_finite()
                or not sell_rate.is_finite()
                or buy_price <= 0
                or buy_rate != 1
                or sell_rate != 1
                or buy_price != sell_price
                or (key in prices and prices[key] != buy_price)
            ):
                ambiguous.add(key)
            else:
                prices[key] = buy_price
    if not found_header:
        raise ValueError(f"No fund price table found in {url}")
    return {
        key: value for key, value in prices.items() if key not in ambiguous
    }, ambiguous


def is_price_source(url: str) -> bool:
    return url == DAILY_PRICES or url.startswith(f"{ORIGIN}/")


def native_sek_mapping(records: list[dict], tracked: set[str]) -> dict[str, str]:
    by_number = defaultdict(set)
    for record in records:
        by_number[record["fund_number"]].add((record["isin"], record["currency"]))
    return {
        number: isin
        for number, matches in by_number.items()
        if len(matches) == 1
        for isin, currency in matches
        if isin in tracked and currency == "SEK"
    }


def corroborated_numbers(
    mapping: dict[str, str],
    prices: Iterable[tuple[tuple[str, str], Decimal]],
    issuer: dict[str, dict[str, Decimal]],
) -> set[str]:
    matched = set()
    conflicted = set()
    for (number, day), price in prices:
        isin = mapping.get(number)
        if isin is not None and day in issuer.get(isin, {}):
            (matched if issuer[isin][day] == price else conflicted).add(number)
    return matched - conflicted
