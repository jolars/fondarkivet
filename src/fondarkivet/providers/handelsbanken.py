"""Read Handelsbanken NAVs from fund quick views."""

import re
from datetime import date

from ..funds import Fund
from ..quotes import CURRENCY, SWEDISH_PRICE, Quote, make_quote, swedish_decimal
from .fondlista import fetch_sections

SOURCE = "https://handelsbanken.fondlista.se"
UNIVERSE_API = "https://shb-be.fondlista.se/api/universe"


def _fetch_quote(fund: Fund) -> Quote:
    isin = fund.isin
    # The issuer's quick view uses a security ID. Its response confirms the ISIN.
    url = f"{UNIVERSE_API}/quick-view-details?secId={fund.security_id}&webId=2"
    fields = fetch_sections(url, SOURCE).get("fund_information", {})
    if (
        fields.get("isin") != isin
        or fields.get("fundCompany") != "Handelsbanken Fonder AB"
        or fields.get("shareClass") != fund.share_class
    ):
        raise ValueError(f"Unexpected Handelsbanken fund details for {isin}")
    match = re.fullmatch(
        rf"({SWEDISH_PRICE})\s+({CURRENCY.pattern})\s+\((\d{{4}}-\d{{2}}-\d{{2}})\)",
        fields["navKurs"],
    )
    if not match:
        raise ValueError(f"Invalid Handelsbanken NAV for {isin}: {fields['navKurs']!r}")
    return make_quote(
        isin,
        fund.name,
        date.fromisoformat(match[3]),
        swedish_decimal(match[1]),
        match[2],
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    return {fund.isin: _fetch_quote(fund) for fund in funds}
