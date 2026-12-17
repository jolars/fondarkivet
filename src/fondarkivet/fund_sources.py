"""Collect dated metadata from issuer pages and reviewed source records."""

import json
import logging
import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from functools import partial
from http.client import HTTPException
from pathlib import Path

from bs4 import BeautifulSoup

from . import ppm
from .collector import PROVIDERS, REGISTRY, SOURCE_ERRORS, fetch_with_retry
from .fund_data import event_record, observation
from .funds import Fund, load_funds
from .providers import (
    amf,
    dnb,
    handelsbanken,
    lansforsakringar,
    nordnet,
    plus,
    seb,
    spiltan,
    storebrand,
    swedbank_robur,
)
from .providers.fondlista import fetch_details, fetch_sections
from .providers.http import open_url
from .quotes import ISIN, SWEDISH_PRICE, swedish_decimal

CURATED = Path(__file__).with_name("fund_data_sources.json")
LOG = logging.getLogger(__name__)

type Values = Iterable[tuple[str, object, str]]


def _day(timestamp: str | None) -> str | None:
    return timestamp.split("T", 1)[0] if timestamp else None


def _percent(text: str) -> Decimal | None:
    if match := re.fullmatch(rf"({SWEDISH_PRICE})\s*%", text):
        return swedish_decimal(match[1])
    return None


def _primary_benchmark(details: dict) -> str | None:
    names = [
        entry["Name"]
        for entry in (details.get("Benchmark") or [])
        if entry.get("Type") == "PrimaryBenchmark" and entry.get("Name")
    ]
    return names[0] if len(names) == 1 else None


def _amf_values(details: dict) -> Values:
    kid = details.get("KID") or {}
    yield "management_fee", details.get("ActualManagementFee"), "share_class"
    yield "ongoing_charges", kid.get("OngoingCostsOtherCosts"), "share_class"
    yield "transaction_costs", kid.get("OngoingCostsTransactionCost"), "share_class"
    yield "risk_indicator", kid.get("SRI"), "share_class"
    yield "category", details.get("GlobalCategoryName"), "share_class"
    yield "inception_date", _day(details.get("InceptionDate")), "share_class"
    yield "benchmark", _primary_benchmark(details), "share_class"


def _amf_fetch(fund: Fund) -> tuple[str, Values]:
    url = amf.source_url(fund)
    return url, _amf_values(fetch_details(fund, url))


def _dnb_fetch(share_classes: dict[str, dict], fund: Fund) -> tuple[str, Values]:
    details = share_classes[fund.isin]
    if details["currency"] != fund.currency:
        raise ValueError(f"Unexpected DNB currency for {fund.isin}")
    management_fee = details.get("managementFee")
    distribution = {
        "Ackumulativ": "accumulating",
        "Accumulating": "accumulating",
        "Distributing": "distributing",
    }.get(details.get("income"))
    return dnb.LIST_URL, (
        (
            "management_fee",
            management_fee * 100 if management_fee is not None else None,
            "share_class",
        ),
        ("risk_indicator", details.get("sri"), "share_class"),
        ("distribution_policy", distribution, "share_class"),
        ("category", details.get("category"), "fund"),
    )


def _handelsbanken_fetch(fund: Fund) -> tuple[str, Values]:
    url = f"{handelsbanken.UNIVERSE_API}/details?webId=2&isin={fund.isin}"
    sections = fetch_sections(url, handelsbanken.SOURCE)
    facts = sections.get("fund_facts", {})
    if (
        facts.get("isin") != fund.isin
        or facts.get("shareClass") != fund.share_class
        or facts.get("fundCompany") != "Handelsbanken Fonder AB"
        or facts.get("universeCurrency") != fund.currency
    ):
        raise ValueError(f"Unexpected Handelsbanken fund facts for {fund.isin}")
    fees = sections.get("fees", {})
    management = fees.get("managementFee")
    other = fees.get("otherCosts")
    ongoing = (
        management + other if management is not None and other is not None else None
    )

    raw_benchmark = facts.get("benchmarkIndex")
    benchmarks = (
        json.loads(raw_benchmark)
        if raw_benchmark and raw_benchmark != "Not Benchmarked"
        else []
    )
    if len(benchmarks) == 1 and benchmarks[0].get("Value") == "100%":
        benchmark = benchmarks[0].get("Name")
    else:
        benchmark = ", ".join(
            f"{entry['Value']} {entry['Name']}" for entry in benchmarks
        )
    return url, (
        ("management_fee", management, "share_class"),
        ("ongoing_charges", ongoing, "share_class"),
        ("transaction_costs", fees.get("transactionCosts"), "share_class"),
        ("performance_fee", fees.get("otherFees"), "share_class"),
        ("risk_indicator", sections.get("risk", {}).get("riskSRI"), "share_class"),
        ("category", facts.get("fundType"), "fund"),
        ("inception_date", _day(facts.get("perfStartDateOfFund")), "share_class"),
        ("benchmark", benchmark or None, "share_class"),
    )


def _lansforsakringar_fetch(fund: Fund) -> tuple[str, Values]:
    url = f"https://lf-be.fondlista.se/api/universe/details?webId=1&isin={fund.isin}"
    sections = fetch_sections(url, lansforsakringar.SOURCE)
    facts = sections.get("fund_facts", {})
    if facts.get("isin") != fund.isin or facts.get("baseCurrency") != fund.currency:
        raise ValueError(f"Unexpected Länsförsäkringar fund facts for {fund.isin}")
    fees = sections.get("fees", {})
    return url, (
        ("management_fee", fees.get("managementFee"), "share_class"),
        ("ongoing_charges", fees.get("managementFeeAndOthers"), "share_class"),
        ("transaction_costs", fees.get("transactionCosts"), "share_class"),
        ("entry_fee", facts.get("purchaseFee"), "share_class"),
        ("exit_fee", facts.get("salesTax"), "share_class"),
        ("risk_indicator", sections.get("risk", {}).get("riskSRI"), "share_class"),
        ("category", facts.get("fundType"), "fund"),
        ("inception_date", _day(facts.get("fundStartDate")), "share_class"),
        ("benchmark", facts.get("benchmarkIndex"), "share_class"),
    )


def _nordnet_fetch(fund: Fund) -> tuple[str, Values]:
    url = nordnet.source_url(fund)
    payload = nordnet.fetch_details(fund, url)
    fees = payload.get("fees") or {}
    details = payload.get("details") or {}
    morningstar = details.get("morningstarValues") or {}
    risk = morningstar.get("risk") or {}
    benchmark = morningstar.get("benchmark") or {}
    distribution = (payload.get("dividend") or {}).get("distributionType")
    return url, (
        ("management_fee", fees.get("managementFee"), "share_class"),
        ("ongoing_charges", fees.get("ongoingCost"), "share_class"),
        ("category", morningstar.get("globalCategoryName"), "share_class"),
        (
            "benchmark",
            benchmark.get("name")
            if benchmark.get("type") == "PrimaryBenchmark"
            else None,
            "share_class",
        ),
        (
            "risk_indicator",
            risk.get("value") if risk.get("maxValue") == 7 else None,
            "share_class",
        ),
        ("inception_date", details.get("inceptionDate"), "share_class"),
        (
            "distribution_policy",
            {"ACCUMULATED": "accumulating", "DISTRIBUTED": "distributing"}.get(
                distribution
            ),
            "share_class",
        ),
    )


def _plus_fetch(fund: Fund) -> tuple[str, Values]:
    url = plus.source_url(fund)
    with open_url(url, timeout=30) as response:
        soup = BeautifulSoup(response.read(), "html.parser")
    page_id = soup.select_one(".js-pageid")
    if page_id is None or page_id.get_text(strip=True) != str(fund.page_id):
        raise ValueError(f"Unexpected PLUSfonder page for {fund.isin}")
    annual_fee = None
    for paragraph in soup.select(".bottom-right p"):
        label, separator, amount = paragraph.get_text(" ", strip=True).partition(" om ")
        if separator and label == "Årlig avgift":
            annual_fee = _percent(amount)
            break
    strategy = benchmark = None
    if intro := page_id.parent.select_one(".ingress"):
        text = intro.get_text(" ", strip=True)
        if match := re.match(
            r"(?:Denna indexfond följer ett index som heter (.+?)\."
            r"|Fonden är en indexfond vars placeringar syftar till att efterbilda sammansättningen av (.+?) och därigenom\b)",
            text,
        ):
            strategy = "index"
            benchmark = match[1] or match[2]
    return url, (
        ("ongoing_charges", annual_fee, "share_class"),
        ("strategy", strategy, "fund"),
        ("benchmark", benchmark, "fund"),
    )


def _seb_fetch(fund: Fund) -> tuple[str, Values]:
    url = seb.source_url(fund)
    details = seb.fetch_details(fund, url)["details"]
    categories = [
        entry["sv"] for entry in details.get("types") or [] if entry.get("sv")
    ]
    benchmark = details.get("benchmark")
    return url, (
        ("category", ", ".join(categories) or None, "fund"),
        (
            "benchmark",
            benchmark if benchmark != "Not Benchmarked" else None,
            "share_class",
        ),
        ("inception_date", _day(details.get("inceptionDate")), "share_class"),
        (
            "distribution_policy",
            {True: "distributing", False: "accumulating"}.get(details.get("dividend")),
            "share_class",
        ),
    )


def _spiltan_values(html: bytes, fund: Fund) -> Values:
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
        if (value := _percent(facts.get(label, ""))) is not None:
            yield field, value, "share_class"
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


def _spiltan_fetch(fund: Fund) -> tuple[str, Values]:
    url = f"{spiltan.LIST_URL}/{fund.slug}"
    with open_url(url, timeout=30) as response:
        return url, _spiltan_values(response.read(), fund)


def _storebrand_fetch(fund: Fund) -> tuple[str, Values]:
    url = storebrand.source_url(fund)
    details = fetch_details(fund, url)
    if details["LastPrice"]["Currency"]["Id"] != fund.currency:
        raise ValueError(f"Unexpected Storebrand currency for {fund.isin}")
    kid = details.get("KID") or {}
    management = details.get("ActualManagementFee")
    return url, (
        (
            "management_fee",
            management if management is not None else details.get("ManagementFee"),
            "share_class",
        ),
        ("ongoing_charges", kid.get("OngoingCostsOtherCosts"), "share_class"),
        ("transaction_costs", kid.get("OngoingCostsTransactionCost"), "share_class"),
        ("performance_fee", kid.get("IncidentalCostsPerformanceFee"), "share_class"),
        ("entry_fee", kid.get("OneOffEntryCost"), "share_class"),
        ("exit_fee", kid.get("OneOffExitCost"), "share_class"),
        ("risk_indicator", kid.get("SRI"), "share_class"),
        (
            "category",
            (details.get("CategoryBroadAssetClass") or {}).get("Name"),
            "share_class",
        ),
        ("inception_date", _day(details.get("InceptionDate")), "share_class"),
        ("benchmark", _primary_benchmark(details), "share_class"),
    )


def _swedbank_robur_fetch(fund: Fund) -> tuple[str, Values]:
    url = swedbank_robur.source_url(fund)
    details, soup = swedbank_robur.fetch_details(fund, url)
    if details.get("priceCurrency") != fund.currency:
        raise ValueError(f"Unexpected Swedbank Robur currency for {fund.isin}")
    facts = {
        label.get_text(" ", strip=True): value.get_text(" ", strip=True)
        for label in soup.select("h3")
        if (value := label.find_next_sibling()) is not None
    }
    # The management fee is a line item within ongoing costs.
    if (label := soup.find("p", string="Förvaltningsavgift")) and (
        value := label.parent.find_next_sibling()
    ):
        facts["Förvaltningsavgift"] = value.get_text(" ", strip=True)
    risk = re.fullmatch(r"([1-7])\s*/\s*7", facts.get("Risk (SRI)", ""))
    benchmark = facts.get("Jämförelseindex", "")
    return url, (
        (
            "management_fee",
            _percent(facts.get("Förvaltningsavgift", "")),
            "share_class",
        ),
        (
            "ongoing_charges",
            _percent(facts.get("Löpande kostnader", "")),
            "share_class",
        ),
        (
            "transaction_costs",
            _percent(facts.get("Transaktionskostnader", "")),
            "share_class",
        ),
        (
            "performance_fee",
            _percent(facts.get("Resultatbaserad avgift", "")),
            "share_class",
        ),
        ("risk_indicator", int(risk[1]) if risk else None, "share_class"),
        ("category", facts.get("Fondtyp"), "fund"),
        ("inception_date", _day(details.get("dateCreated")), "share_class"),
        ("benchmark", benchmark if benchmark not in ("", "-") else None, "share_class"),
        (
            "distribution_policy",
            {"Ja": "distributing", "Nej": "accumulating"}.get(facts.get("Utdelande")),
            "share_class",
        ),
    )


SOURCES = {
    "amf": _amf_fetch,
    "handelsbanken": _handelsbanken_fetch,
    "lansforsakringar": _lansforsakringar_fetch,
    "nordnet": _nordnet_fetch,
    "plus": _plus_fetch,
    "seb": _seb_fetch,
    "spiltan": _spiltan_fetch,
    "storebrand": _storebrand_fetch,
    "swedbank_robur": _swedbank_robur_fetch,
}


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
    for provider, share_classes in funds.items():
        if provider == "dnb":
            try:
                fetch = partial(_dnb_fetch, fetch_with_retry(dnb.fetch_share_classes))
            except SOURCE_ERRORS as error:
                failed += len(share_classes)
                LOG.warning("Could not collect DNB fund data: %s", error)
                continue
        elif (fetch := SOURCES.get(provider)) is None:
            continue
        for fund in share_classes:
            try:
                url, fetched = fetch(fund)
                values = list(fetched)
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
    try:
        pension_data = ppm.collect(tracked)
    except (OSError, HTTPException, ValueError, KeyError) as error:
        LOG.warning("Could not collect PPM fund data: %s", error)
    else:
        for isin, pension in pension_data.items():
            curated.setdefault(isin, {"fields": {}, "events": []})["ppm"] = pension

    curated = {
        isin: history
        for isin, history in curated.items()
        if history["fields"] or history["events"] or history.get("ppm")
    }
    LOG.info(
        "Fund data collected for %d of %d tracked share classes (%d additional historical classes, %d source failures)",
        len(curated.keys() & tracked),
        len(tracked),
        len(curated.keys() - tracked),
        failed,
    )
    return curated
