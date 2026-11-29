"""Fill missing NAV dates from corroborated premium pension price series."""

import csv
import logging
from argparse import ArgumentParser
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path

from . import ppm
from .collector import PROVIDERS, REGISTRY
from .funds import load_funds
from .output import build
from .quotes import make_quote

LOG = logging.getLogger(__name__)


def collect(archive: Path, years: set[int]) -> dict[str, dict[str, dict[str, str]]]:
    funds = {
        fund.isin: fund
        for group in load_funds(
            REGISTRY, {name: fields for name, (_, fields) in PROVIDERS.items()}
        ).values()
        for fund in group
    }
    list_url, urls = ppm.files()
    if missing := years - urls.keys():
        raise ValueError(
            f"No supported PPM workbook for {', '.join(map(str, sorted(missing)))}"
        )
    mapping = ppm.native_sek_mapping(ppm.fund_list(list_url), set(funds))
    issuer = {}
    for isin in sorted(set(mapping.values())):
        path = archive / f"{isin}.csv"
        if path.is_file():
            with path.open(encoding="utf-8", newline="") as handle:
                issuer[isin] = {
                    row["date"]: Decimal(row["nav"])
                    for row in csv.DictReader(handle)
                    if row["currency"] == "SEK"
                    and not row["source_url"].startswith(f"{ppm.ORIGIN}/")
                }
    mapping = {number: isin for number, isin in mapping.items() if issuer.get(isin)}
    if not mapping:
        return {}

    prices = {}
    excluded = set()
    for year in sorted(years):
        url = urls[year]
        for key, price in ppm.historical_prices(url, set(mapping)).items():
            if key in prices and prices[key][0] != price:
                excluded.add(key)
            prices[key] = price, url

    matched = set()
    conflicted = set()
    evidence = [
        (key, price) for key, (price, _) in prices.items() if key not in excluded
    ]
    try:
        evidence.extend(ppm.daily_prices().items())
    except (OSError, HTTPException) as error:
        LOG.warning(
            "Could not check quotes against the daily PPM price list: %s", error
        )
    for (number, day), price in evidence:
        isin = mapping.get(number)
        if isin is not None and day in issuer[isin]:
            (matched if issuer[isin][day] == price else conflicted).add(number)

    latest = {isin: max(days) for isin, days in issuer.items() if days}
    result = defaultdict(dict)
    ambiguous = set()
    for key, (price, source) in prices.items():
        number, day = key
        isin = mapping[number]
        if (
            key in excluded
            or number not in matched
            or number in conflicted
            or day in issuer[isin]
            or day >= latest[isin]
        ):
            continue
        _, row = make_quote(
            isin, funds[isin].name, date.fromisoformat(day), price, "SEK", source
        )
        if day in result[isin] and result[isin][day]["nav"] != row["nav"]:
            ambiguous.add((isin, day))
        result[isin][day] = row
    for isin, day in ambiguous:
        del result[isin][day]
    return {isin: rows for isin, rows in result.items() if rows}


def main(argv: Sequence[str] | None = None) -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "archive", type=Path, help="local archive containing issuer NAVs"
    )
    parser.add_argument("site", type=Path)
    parser.add_argument("years", type=int, nargs="+")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    backfill = collect(args.archive, set(args.years))
    if not backfill:
        parser.exit(
            1,
            "No PPM prices corroborated by the issuer archive for the requested years\n",
        )
    build({}, args.archive, args.site, backfill=backfill)
    LOG.info(
        "Processed %d historical PPM NAVs for %d share classes",
        sum(map(len, backfill.values())),
        len(backfill),
    )
