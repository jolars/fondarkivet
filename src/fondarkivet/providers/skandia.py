"""Read Skandia NAVs from Financial Times fund summaries."""

import re
from datetime import datetime
from decimal import Decimal
from urllib.request import Request

from bs4 import BeautifulSoup

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

SOURCE = "https://markets.ft.com/data/funds/tearsheet/summary"


def _fetch_quote(fund: Fund) -> Quote:
    symbol = f"{fund.isin}:{fund.currency}"
    url = f"{SOURCE}?s={symbol}"
    request = Request(
        url, headers={"User-Agent": "Fondarkivet (+https://fondarkivet.se/)"}
    )
    with open_url(request, timeout=30) as response:
        page = BeautifulSoup(response.read(), "html.parser")

    header = page.select_one(".mod-tearsheet-overview__header__symbol")
    if header is None or header.get_text(strip=True) != symbol:
        raise ValueError(f"Unexpected FT fund symbol for {fund.isin}")

    quote = page.select_one(".mod-tearsheet-overview__quote")
    if quote is None:
        raise ValueError(f"Missing FT quote for {fund.isin}")
    label = quote.find(
        "span", class_="mod-ui-data-list__label", string=f"Price ({fund.currency})"
    )
    value = (
        label.find_next_sibling("span", class_="mod-ui-data-list__value")
        if label is not None
        else None
    )
    price = value.get_text(strip=True) if value is not None else ""
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", price):
        raise ValueError(f"Invalid FT NAV for {fund.isin}: {price!r}")

    disclaimer = quote.select_one(":scope > .mod-disclaimer")
    valuation = re.search(
        r"\bas of ([A-Z][a-z]{2} [0-9]{1,2} [0-9]{4})\b",
        disclaimer.get_text(" ", strip=True) if disclaimer is not None else "",
    )
    if valuation is None:
        raise ValueError(f"Missing FT NAV date for {fund.isin}")
    return make_quote(
        fund.isin,
        fund.name,
        datetime.strptime(valuation[1], "%b %d %Y").date(),
        Decimal(price.replace(",", "")),
        fund.currency,
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
