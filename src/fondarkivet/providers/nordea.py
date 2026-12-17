"""Read Nordea NAVs from the data embedded in its Swedish fund pages."""

import json
from datetime import datetime
from decimal import Decimal
from urllib.request import Request

from bs4 import BeautifulSoup

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

SOURCE = "https://www.nordeafunds.com/sv/fonder"


def _fetch_quote(fund: Fund) -> Quote:
    url = f"{SOURCE}/{fund.slug}"
    request = Request(
        url, headers={"User-Agent": "Fondarkivet (+https://fondarkivet.se/)"}
    )
    with open_url(request, timeout=30) as response:
        page = BeautifulSoup(response.read(), "html.parser")

    chart = page.find("vue-chart-line", attrs={":chart-data": True})
    if chart is None:
        raise ValueError(f"Missing Nordea fund data for {fund.isin}")
    details = json.loads(chart[":chart-data"], parse_float=Decimal)["Fund"]
    if details["ISIN"] != fund.isin:
        raise ValueError(f"Unexpected Nordea ISIN for {fund.isin}: {details['ISIN']}")

    currency = details["BasisValuta"]
    if currency != "SEK":
        # Some pages report the subfund's base currency in the chart data.
        # The full share-class name identifies its currency on those pages.
        label = page.select_one(".fund-info-list dt")
        if label is not None and label.get_text(strip=True) == "Namn":
            name = label.find_next_sibling("dd")
            if name is not None and name.get_text(" ", strip=True).endswith(" SEK"):
                currency = "SEK"

    price = details["LatestNAV"]
    return make_quote(
        fund.isin,
        fund.name,
        datetime.fromisoformat(price["@Date"]).date(),
        Decimal(price["#"]),
        currency,
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
