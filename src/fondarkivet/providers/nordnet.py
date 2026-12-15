"""Read NAVs from Nordnet's fund detail pages."""

import json
from datetime import date
from decimal import Decimal

from bs4 import BeautifulSoup

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

FUND_PATHS = {
    "se": "fonder/lista",
    "fi": "rahastot/lista",
    "no": "fond/liste",
    "dk": "fonde/liste",
}


def source_url(fund: Fund) -> str:
    return f"https://www.nordnet.{fund.market}/{FUND_PATHS[fund.market]}/{fund.slug}"


def fetch_details(fund: Fund, url: str) -> dict:
    isin = fund.isin
    with open_url(url, timeout=30) as response:
        soup = BeautifulSoup(response.read(), "html.parser")
    for script in soup.select("script:not([src])"):
        _, marker, payload = (script.string or "").partition("window.__initialProps__=")
        if marker:
            break
    else:
        raise ValueError(f"Missing Nordnet fund details for {isin}")
    # The page assigns the fund details as a JSON-encoded string.
    encoded, _ = json.JSONDecoder().raw_decode(payload.lstrip())
    details = json.loads(encoded, parse_float=Decimal)["initialProps"][
        "orderBookBffData"
    ]
    instrument = details["instrument"]
    if instrument["isin"] != isin:
        raise ValueError(f"Unexpected Nordnet share class for {isin}")
    if instrument["orderBook"]["currency"] != fund.currency:
        raise ValueError(f"Unexpected Nordnet currency for {isin}")
    return details


def _fetch_quote(fund: Fund) -> Quote:
    url = source_url(fund)
    details = fetch_details(fund, url)
    nav = details["navInfo"]["latestNav"]
    return make_quote(
        fund.isin,
        fund.name,
        date.fromisoformat(nav["date"]),
        Decimal(nav["value"]),
        details["instrument"]["orderBook"]["currency"],
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
