"""Measure ISIN coverage against public broker lists and FI fund filings."""

import argparse
import csv
import json
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urljoin
from urllib.request import Request
from xml.etree import ElementTree
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from fondarkivet.collector import fetch_with_retry
from fondarkivet.providers.http import open_url

ROOT = Path(__file__).resolve().parents[1]
AVANZA = "https://www.avanza.se/_api/fund-guide/list"
NORDNET = "https://www.nordnet.se/fonder/lista"
FI = "https://www.fi.se/sv/vara-register/fondinnehav/fondinnehav-per-kvartal/"
CATALOG = "https://fondarkivet.se/v1/funds.json"
PAGE_SIZE = 100
ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")


@dataclass(frozen=True)
class BrokerFund:
    isin: str
    name: str
    provider: str
    buyable: bool


def fetch(url, payload=None):
    headers = {"User-Agent": "Fondarkivet coverage audit"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    request = Request(url, body, headers)

    def read():
        with open_url(request, timeout=60) as response:
            return response.read()

    return fetch_with_retry(read)


def avanza_page(page):
    data = json.loads(
        fetch(
            AVANZA + "?shouldCheckFundExcludedFromPromotion=false",
            {
                "sortField": "name",
                "sortDirection": "ASCENDING",
                "startIndex": (page - 1) * PAGE_SIZE,
                "maxNoResults": PAGE_SIZE,
                "rootCategoryIds": ["FUND"],
            },
        )
    )
    if data["filteredFundsMetaData"]["numberOfEtfs"]:
        raise ValueError("Avanza's mutual fund list includes ETFs")
    rows = [
        BrokerFund(
            row["isin"], row["name"], row.get("companyName") or "", row["buyable"]
        )
        for row in data["fundListViews"]
    ]
    return data["totalNoFunds"], rows


def nordnet_page(page):
    html = fetch(NORDNET + (f"?page={page}" if page > 1 else "")).decode()
    state = html.split("window.__initialState__=", 1)[1]
    encoded, _ = json.JSONDecoder().raw_decode(state)
    queries = json.loads(encoded)["Api"]["/api/2/instrument_search/query/{type}"][
        "data"
    ]
    (result,) = (value for key, value in queries.items() if key.startswith("fundlist?"))
    rows = []
    for row in result["results"]:
        instrument = row["instrument_info"]
        if instrument["instrument_group_type"] != "FND":
            raise ValueError(f"Unexpected Nordnet instrument type: {instrument}")
        rows.append(
            BrokerFund(
                instrument["isin"],
                instrument["name"],
                row["fund_info"].get("fund_branding_company") or "",
                instrument["is_tradable"],
            )
        )
    return result["total_hits"], rows


def broker_catalog(read_page):
    total, rows = read_page(1)
    last_page = (total + PAGE_SIZE - 1) // PAGE_SIZE
    for page in range(2, last_page + 1):
        page_total, page_rows = read_page(page)
        if page_total != total:
            raise ValueError(f"Catalog changed while fetching {read_page.__name__}")
        rows.extend(page_rows)
    if not total or len(rows) != total or len({row.isin for row in rows}) != total:
        raise ValueError(f"Missing or duplicate ISINs in {read_page.__name__}")
    if any(
        not isinstance(row.isin, str) or not ISIN.fullmatch(row.isin) for row in rows
    ):
        raise ValueError(f"Invalid ISIN in {read_page.__name__}")
    return {row.isin: row for row in rows if row.buyable}


def fi_funds():
    html = fetch(FI).decode()
    downloads = re.findall(
        r'href="([^"]*filnamn=Fondinnehav_(\d{4}Q[1-4])[^"]+\.zip)"', html
    )
    path, quarter = max(downloads, key=lambda download: download[1])
    funds = {}
    url = urljoin(FI, quote(unescape(path), safe="/?=%"))
    download = subprocess.run(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--max-time",
            "60",
            url,
        ],
        check=True,
        capture_output=True,
    )
    with ZipFile(BytesIO(download.stdout)) as archive:
        for file in archive.namelist():
            if not file.endswith(".xml"):
                continue
            fund = ElementTree.fromstring(archive.read(file)).find("{*}Fondinformation")
            if fund.find("{*}Fondförmögenhet") is None:
                continue
            isin = fund.findtext("{*}Fond_ISIN-kod")
            if not ISIN.fullmatch(isin) or isin in funds:
                raise ValueError(f"Invalid or duplicate FI reporting ISIN: {isin}")
            funds[isin] = fund.findtext("{*}Fond_namn")
    if not funds:
        raise ValueError("No active FI reports found")
    return quarter, funds


def print_missing_by_provider(registry, avanza, nordnet):
    counts = Counter()
    labels = {}
    missing = (avanza.keys() | nordnet.keys()) - registry.keys()
    for isin in sorted(missing):
        names = [
            catalog[isin].provider.strip()
            for catalog in (avanza, nordnet)
            if isin in catalog
        ]
        provider = next((name for name in names if name), "Unknown fund company")
        key = " ".join(provider.split()).casefold()
        labels.setdefault(key, provider)
        counts[key] += 1

    print(
        f"{len(missing):,} share classes missing from the registry across Avanza and Nordnet."
    )
    if counts:
        print("\nTop fund companies by missing share classes")
        for key in sorted(counts, key=lambda key: (-counts[key], key))[:5]:
            print(f"{counts[key]:>5,}  {labels[key]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "snapshot", type=Path, nargs="?", help="Path for the coverage summary JSON"
    )
    parser.add_argument("--csv", type=Path, help="Path for the per-ISIN comparison")
    parser.add_argument(
        "--missing-by-provider",
        action="store_true",
        help="Print the top five fund companies",
    )
    args = parser.parse_args()
    if args.missing_by_provider:
        if args.snapshot or args.csv:
            parser.error("--missing-by-provider does not take output paths")
    elif not args.snapshot:
        parser.error("provide a snapshot path or use --missing-by-provider")

    registry = json.loads((ROOT / "src/fondarkivet/fund_registry.json").read_text())
    with ThreadPoolExecutor(max_workers=3) as executor:
        avanza_result = executor.submit(broker_catalog, avanza_page)
        nordnet_result = executor.submit(broker_catalog, nordnet_page)
        if args.missing_by_provider:
            print_missing_by_provider(
                registry, avanza_result.result(), nordnet_result.result()
            )
            return

        fi_result = executor.submit(fi_funds)
        published = {
            row["isin"]: row["name"]
            for row in json.loads(fetch(CATALOG))
            if row.get("latest_date")
        }
        avanza = avanza_result.result()
        nordnet = nordnet_result.result()
        quarter, fi = fi_result.result()

    def counts(source):
        isins = set(source)
        return {
            "total": len(isins),
            "registered": len(isins & registry.keys()),
            "published": len(isins & published.keys()),
        }

    snapshot = {
        "date": datetime.now(ZoneInfo("Europe/Stockholm")).date().isoformat(),
        "registry": len(registry),
        "published": len(published),
        "avanza": counts(avanza),
        "nordnet": counts(nordnet),
        "brokerUnion": counts(avanza | nordnet),
        "fi": {"quarter": quarter, **counts(fi)},
    }
    args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n")

    if args.csv:
        names = {isin: fund["name"] for isin, fund in registry.items()}
        broker_names = {isin: fund.name for isin, fund in (nordnet | avanza).items()}
        names = fi | broker_names | published | names
        with args.csv.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(
                [
                    "isin",
                    "name",
                    "avanza",
                    "nordnet",
                    "fi_reporting_isin",
                    "in_registry",
                    "published_nav",
                ]
            )
            for isin, name in sorted(names.items()):
                writer.writerow(
                    [
                        isin,
                        name,
                        isin in avanza,
                        isin in nordnet,
                        isin in fi,
                        isin in registry,
                        isin in published,
                    ]
                )


if __name__ == "__main__":
    main()
