"""Read NAVs from BNP Paribas Asset Management's public fund sheets."""

import json
from datetime import date
from decimal import Decimal

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

FUNDSHEET_URL = "https://api.bnpparibas-am.com/push/fundsheet/AM_SE-PRO/ENG/SWE"


def _fetch_quote(fund: Fund) -> Quote:
    url = f"{FUNDSHEET_URL}/{fund.isin}"
    with open_url(url, timeout=30) as response:
        details = json.load(response, parse_float=Decimal)
    share_class = details["fundshare_selection"]
    if share_class["isin"] != fund.isin or share_class["currency"] != fund.currency:
        raise ValueError(
            f"Unexpected BNP Paribas share class or currency for {fund.isin}"
        )

    # The fund sheet also includes valuations converted to other currencies.
    currency = share_class["currency"]
    latest = max(
        details["nav"]["two_latest_nav"][currency], key=lambda row: row["date"]
    )
    return make_quote(
        fund.isin,
        fund.name,
        date.fromisoformat(latest["date"]),
        Decimal(str(latest["nav"])),
        currency,
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
