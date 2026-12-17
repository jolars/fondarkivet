"""Read NAVs from Avanza's public fund guide."""

import json
from datetime import datetime
from decimal import Decimal

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

GUIDE_URL = "https://www.avanza.se/_api/fund-guide/guide"


def _fetch_quote(fund: Fund) -> Quote:
    url = f"{GUIDE_URL}/{fund.page_id}"
    with open_url(url, timeout=30) as response:
        details = json.load(response, parse_float=Decimal)
    if details["isin"] != fund.isin:
        raise ValueError(f"Unexpected Avanza share class for {fund.isin}")
    return make_quote(
        fund.isin,
        fund.name,
        datetime.fromisoformat(details["navDate"]).date(),
        Decimal(str(details["nav"])),
        details["currency"],
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
