"""Read NAVs from SEB's public fund list."""

import json
from datetime import datetime
from decimal import Decimal

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

FUND_INFO = "https://seb.se/ssc/channels/savings-investments/fundlist-bff/api/fundinfo"
# Some fund details still use the issuer's former name.
ISSUERS = {"SEB Funds AB", "SEB Investment Management AB"}


def source_url(fund: Fund) -> str:
    return f"{FUND_INFO}/{fund.isin}"


def fetch_details(fund: Fund, url: str) -> dict:
    with open_url(url, timeout=30) as response:
        details = json.load(response, parse_float=Decimal)
    if (
        details["isin"] != fund.isin
        or details["issuer"]["companyName"] not in ISSUERS
        or details["currency"] != fund.currency
    ):
        raise ValueError(f"Unexpected SEB fund details for {fund.isin}")
    return details


def _fetch_quote(fund: Fund) -> Quote:
    url = source_url(fund)
    price = fetch_details(fund, url)["price"]
    return make_quote(
        fund.isin,
        fund.name,
        datetime.fromisoformat(price["lastUpdated"]).date(),
        Decimal(str(price["nav"])),
        price["currency"],
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
