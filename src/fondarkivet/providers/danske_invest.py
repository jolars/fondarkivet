"""Read NAVs from Danske Invest's Swedish fund lists."""

import re
from datetime import datetime

from bs4 import BeautifulSoup

from ..funds import Fund
from ..quotes import ISIN, Quote, make_quote, swedish_decimal
from .http import open_url

LIST_URL = (
    "https://www.danskeinvest.se/w/show_list.return_short?p_nFundgroup={}&p_nId=74"
)
FUND_GROUPS = (74, 33, 77, 116)
NAV_PATTERN = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+)(?:,[0-9]+)?")

type ListedNAV = tuple[str, str, str, str]


def _parse_list(html: bytes, url: str) -> dict[str, ListedNAV]:
    soup = BeautifulSoup(html, "html.parser")
    headers = [
        cell.get_text(strip=True) for cell in soup.select("#contentTable thead th")
    ]
    currency_column = headers.index("Valuta")
    date_column = headers.index("NAV-kursdatum")
    nav_column = headers.index("NAV-kurs")

    navs = {}
    for row in soup.select("#contentTable tr.product-element"):
        cells = row.find_all("td", recursive=False)
        isin_cell = row.select_one("[data-searchfilter-text] .hide")
        if len(cells) != len(headers) or isin_cell is None:
            continue
        isin = isin_cell.get_text(strip=True)
        if not ISIN.fullmatch(isin):
            continue

        currency = cells[currency_column].get_text(strip=True)
        date_cell = cells[date_column]
        nav_cell = cells[nav_column]
        # The date and NAV cells include hidden numeric sort keys.
        for cell in (date_cell, nav_cell):
            for hidden in cell.select(".hide"):
                hidden.decompose()
        navs[isin] = (
            currency,
            date_cell.get_text(strip=True),
            nav_cell.get_text(strip=True),
            url,
        )
    return navs


def fetch_share_classes() -> dict[str, ListedNAV]:
    navs = {}
    for group in FUND_GROUPS:
        url = LIST_URL.format(group)
        with open_url(url, timeout=30) as response:
            navs.update(_parse_list(response.read(), url))
    return navs


def parse_quote(share_classes: dict[str, ListedNAV], fund: Fund) -> Quote:
    currency, day, nav, url = share_classes[fund.isin]
    if not NAV_PATTERN.fullmatch(nav):
        raise ValueError(f"Missing or invalid Danske Invest NAV for {fund.isin}")
    return make_quote(
        fund.isin,
        fund.name,
        datetime.strptime(day, "%d.%m.%Y").date(),
        swedish_decimal(nav.replace(".", "")),
        currency,
        url,
        expected_currency=fund.currency,
    )


def fetch_quotes(funds: list[Fund]) -> dict[str, Quote]:
    share_classes = fetch_share_classes()
    return {fund.isin: parse_quote(share_classes, fund) for fund in funds}
