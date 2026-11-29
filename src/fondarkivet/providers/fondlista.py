"""Read NAVs from Fondlista pages with Next.js fund details."""

import json
from datetime import datetime
from decimal import Decimal

from bs4 import BeautifulSoup

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url


def fetch_details(fund: Fund, url: str) -> dict:
    isin = fund.isin
    with open_url(url, timeout=30) as response:
        data = BeautifulSoup(response.read(), "html.parser").select_one(
            "#__NEXT_DATA__"
        )
    if data is None or not data.string:
        raise ValueError(f"Missing Fondlista fund details for {isin}")
    details = json.loads(data.string, parse_float=Decimal)["props"]["pageProps"][
        "details"
    ]
    matches = [entry for entry in details["morningstar"] if entry.get("Isin") == isin]
    if len(matches) != 1:
        raise ValueError(
            f"Expected one Fondlista fund for {isin}, found {len(matches)}"
        )
    return matches[0]


def fetch_quote(fund: Fund, url: str) -> Quote:
    price = fetch_details(fund, url)["LastPrice"]
    return make_quote(
        fund.isin,
        fund.name,
        datetime.fromisoformat(price["Date"]).date(),
        Decimal(price["Value"]),
        price["Currency"]["Id"],
        url,
    )
