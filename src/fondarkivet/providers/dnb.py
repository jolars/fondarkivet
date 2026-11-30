"""Read SEK NAVs from DNB Asset Management's Swedish fund list."""

import json
from datetime import datetime
from decimal import Decimal
from urllib.parse import quote
from urllib.request import Request
from zoneinfo import ZoneInfo

from ..funds import Fund
from ..quotes import Quote, make_quote
from .http import open_url

LIST_URL = "https://dnbam.com/se/vara-fonder/fonder"
# The professional view includes the retail classes plus institutional classes.
MARKET_COOKIE = "marketselector=" + quote(
    '{"country":"SE","language":"sv","professionalPrivate":"professional"}'
)


def _fund_list(data: str) -> dict:
    # The fund list is passed as props in a React Server Component record.
    for line in data.split("\n"):
        _, _, payload = line.partition(":")
        if payload.startswith('["$","$L') and '"funds":[' in payload:
            _, _, _, props = json.loads(payload, parse_float=Decimal)
            if "funds" in props and "types" in props:
                return props
    raise ValueError("Missing DNB fund list")


def fetch_share_classes() -> dict[str, dict]:
    request = Request(LIST_URL, headers={"RSC": "1", "Cookie": MARKET_COOKIE})
    with open_url(request, timeout=30) as response:
        listing = _fund_list(response.read().decode("utf-8"))

    categories = {item["id"]: item["title"] for item in listing["types"]}
    classes = {}
    for fund in listing["funds"]:
        if fund["market"] != "SE":
            raise ValueError("Unexpected market in DNB's Swedish fund list")
        if fund.get("fundUmbrella") not in {"DNB UCITS", "DNB Fund"}:
            continue
        for share_class in fund["classes"]:
            if share_class["currency"] != "SEK" or "SE" not in share_class["markets"]:
                continue
            isin = share_class["isin"]
            if isin in classes:
                raise ValueError(f"Duplicate DNB share class for {isin}")
            classes[isin] = share_class | {"category": categories.get(fund["type"])}
    if not classes:
        raise ValueError("Missing SEK share classes in DNB's Swedish fund list")
    return classes


def parse_quote(share_classes: dict[str, dict], fund: Fund) -> Quote:
    share_class = share_classes[fund.isin]
    timestamp = datetime.fromisoformat(share_class["date"])
    if timestamp.tzinfo is None:
        raise ValueError(f"Missing DNB NAV time zone for {fund.isin}")
    return make_quote(
        fund.isin,
        fund.name,
        timestamp.astimezone(ZoneInfo("Europe/Stockholm")).date(),
        Decimal(str(share_class["fundNav"])),
        share_class["currency"],
        LIST_URL,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    share_classes = fetch_share_classes()
    return {fund.isin: parse_quote(share_classes, fund) for fund in funds}
