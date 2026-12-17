"""Read dated NAVs from the data behind Carnegie Fonder's charts."""

import json
import re
from datetime import date
from decimal import Decimal

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

SOURCE = "https://www.carnegiefonder.se/fonder/carnegie-strategifond-a/"


def fetch_share_classes() -> dict[str, dict]:
    # The chart on this fund page embeds data for the entire fund range.
    with open_url(SOURCE, timeout=30) as response:
        html = response.read().decode("utf-8")
    match = re.search(r"\bvar\s+carnegiefonderFundData\s*=\s*", html)
    if match is None:
        raise ValueError("Missing Carnegie fund data")
    data, _ = json.JSONDecoder(parse_float=Decimal).raw_decode(html, match.end())
    classes = {}
    for entry in data.values():
        isin = entry["isin"]
        if isin in classes:
            raise ValueError(f"Duplicate Carnegie share class for {isin}")
        classes[isin] = entry
    return classes


def parse_quote(share_classes: dict[str, dict], fund: Fund) -> Quote:
    entry = share_classes[fund.isin]
    return make_quote(
        fund.isin,
        fund.name,
        date.fromisoformat(entry["date"]),
        Decimal(entry["nav"]),
        entry["currency"],
        SOURCE,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    share_classes = fetch_share_classes()
    return {fund.isin: parse_quote(share_classes, fund) for fund in funds}
