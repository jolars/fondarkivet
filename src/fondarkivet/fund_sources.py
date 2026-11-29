"""Collect dated metadata from issuer pages and reviewed source records."""

import json
import logging
import re
from collections.abc import Iterable
from decimal import InvalidOperation
from http.client import HTTPException
from pathlib import Path

from bs4 import BeautifulSoup

from .collector import PROVIDERS, REGISTRY
from .fund_data import event_record, observation
from .funds import Fund, load_funds
from .providers import amf, spiltan
from .providers.fondlista import fetch_details
from .providers.http import open_url
from .quotes import ISIN, SWEDISH_PRICE, swedish_decimal

CURATED = Path(__file__).with_name("fund_data_sources.json")
LOG = logging.getLogger(__name__)


def _amf_values(details: dict) -> Iterable[tuple[str, object, str]]:
    kid = details.get("KID") or {}
    yield "management_fee", details.get("ActualManagementFee"), "share_class"
    yield "ongoing_charges", kid.get("OngoingCostsOtherCosts"), "share_class"
    yield "transaction_costs", kid.get("OngoingCostsTransactionCost"), "share_class"
    yield "risk_indicator", kid.get("SRI"), "share_class"
    yield "category", details.get("GlobalCategoryName"), "share_class"
    inception = details.get("InceptionDate")
    if inception:
        yield "inception_date", inception.split("T", 1)[0], "share_class"
    benchmarks = [
        entry["Name"]
        for entry in (details.get("Benchmark") or [])
        if entry.get("Type") == "PrimaryBenchmark" and entry.get("Name")
    ]
    if len(benchmarks) == 1:
        yield "benchmark", benchmarks[0], "share_class"


def _spiltan_values(html: bytes, fund: Fund) -> Iterable[tuple[str, object, str]]:
    soup = BeautifulSoup(html, "html.parser")
    facts = {}
    for heading in soup.find_all(
        "h2", string=lambda text: text and text.strip() == "Fondfakta"
    ):
        for row in heading.parent.select("div.row"):
            cells = row.find_all("p", recursive=False)
            if len(cells) == 2:
                label, value = (cell.get_text(" ", strip=True) for cell in cells)
                facts[label] = value
    if facts.get("ISIN") != fund.isin:
        raise ValueError(f"Unexpected Spiltan fund facts for {fund.isin}")

    for label, field in (
        ("Förvaltningsavgift", "management_fee"),
        ("Teckningsavgift", "entry_fee"),
        ("Inlösenavgift", "exit_fee"),
    ):
        if match := re.fullmatch(rf"({SWEDISH_PRICE})\s*%", facts.get(label, "")):
            yield field, swedish_decimal(match[1]), "share_class"
    if re.fullmatch(r"0(?:,0+)?\s*%", facts.get("In-/utträdesavgift", "")):
        if "Teckningsavgift" not in facts:
            yield "entry_fee", 0, "share_class"
        if "Inlösenavgift" not in facts:
            yield "exit_fee", 0, "share_class"
    if start := facts.get("Startdatum"):
        yield "inception_date", start, "fund"
    if match := re.fullmatch(
        rf"(?:Minst\s+)?({SWEDISH_PRICE})\s+år",
        facts.get("Rekommenderad sparhorisont", ""),
        re.IGNORECASE,
    ):
        yield "recommended_holding_years", swedish_decimal(match[1]), "share_class"
    # Use the fund's separate risk scale and ignore the Morningstar rating.
    risk = soup.select_one(".fund-card-risk-indicator[title]")
    if risk is not None and (match := re.fullmatch(r"([1-7]) av 7", risk["title"])):
        yield "risk_indicator", int(match[1]), "share_class"


def _spiltan_fetch(fund: Fund, url: str) -> list[tuple[str, object, str]]:
    with open_url(url, timeout=30) as response:
        return list(_spiltan_values(response.read(), fund))


def _load_curated() -> dict[str, dict]:
    curated = json.loads(CURATED.read_text(encoding="utf-8"))
    for isin, history in curated.items():
        if not ISIN.fullmatch(isin):
            raise ValueError(f"Invalid curated ISIN: {isin}")
        history["fields"] = {
            field: [observation(field, **record) for record in records]
            for field, records in history.get("fields", {}).items()
        }
        history["events"] = [
            event_record(record) for record in history.get("events", [])
        ]
        if len({event["id"] for event in history["events"]}) != len(history["events"]):
            raise ValueError(f"Duplicate curated event ID for {isin}")
    return curated


def collect(observed_on: str) -> dict[str, dict]:
    funds = load_funds(
        REGISTRY, {name: fields for name, (_, fields) in PROVIDERS.items()}
    )
    curated = _load_curated()
    tracked = {fund.isin for share_classes in funds.values() for fund in share_classes}
    failed = 0
    for provider in ("amf", "spiltan"):
        for fund in funds.get(provider, []):
            try:
                if provider == "amf":
                    url = amf.source_url(fund)
                    values = list(_amf_values(fetch_details(fund, url)))
                else:
                    url = f"{spiltan.LIST_URL}/{fund.slug}"
                    values = _spiltan_fetch(fund, url)
                if not any(value is not None for _, value, _ in values):
                    raise ValueError("No mapped fund data")
            except (
                OSError,
                HTTPException,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ) as error:
                failed += 1
                LOG.warning(
                    "Could not collect %s fund data for %s: %s",
                    provider,
                    fund.isin,
                    error,
                )
                continue

            history = curated.setdefault(fund.isin, {"fields": {}, "events": []})
            fields = history["fields"]
            for field, value, scope in values:
                if value is None:
                    continue
                try:
                    record = observation(field, value, url, observed_on, scope=scope)
                    fields.setdefault(field, []).append(record)
                except (InvalidOperation, ValueError, TypeError) as error:
                    LOG.warning("Skipping %s for %s: %s", field, fund.isin, error)
    curated = {
        isin: history
        for isin, history in curated.items()
        if history["fields"] or history["events"]
    }
    LOG.info(
        "Fund data collected for %d of %d tracked share classes (%d additional historical classes, %d source failures)",
        len(curated.keys() & tracked),
        len(tracked),
        len(curated.keys() - tracked),
        failed,
    )
    return curated
