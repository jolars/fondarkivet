"""Archive quarterly fund assets and largest holdings reported to Finansinspektionen."""

import json
import logging
import re
import subprocess
from argparse import ArgumentParser
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from hashlib import sha256
from html import unescape
from io import BytesIO
from pathlib import Path
from unicodedata import normalize
from urllib.parse import quote, urljoin
from urllib.request import Request
from xml.etree import ElementTree
from zipfile import ZipFile

from .collector import fetch_with_retry, registry
from .fund_data_cli import _write_json
from .providers.http import open_url
from .quotes import ISIN

FI_QUARTERS = "https://www.fi.se/sv/vara-register/fondinnehav/fondinnehav-per-kvartal/"
LOG = logging.getLogger(__name__)


def quarter_sources() -> dict[str, str]:
    def fetch():
        request = Request(FI_QUARTERS, headers={"User-Agent": "Fondarkivet"})
        with open_url(request, timeout=60) as response:
            return response.read().decode()

    links = re.findall(
        r'href="(/FondInnehavLista/download\?filnamn=Fondinnehav_(\d{4}Q[1-4])[^"]+\.zip)"',
        fetch_with_retry(fetch),
    )
    if not links:
        raise ValueError("No quarterly fund holdings files found at FI")
    sources = {}
    for link, quarter in sorted(links):
        sources[quarter] = urljoin(FI_QUARTERS, quote(unescape(link), safe="/?=%"))
    return dict(sorted(sources.items()))


def download_quarter(url: str) -> bytes:
    # FI's download endpoint needs curl's HTTP transport on some machines.
    return subprocess.run(
        [
            "curl",
            "-fsSL",
            "--retry",
            "2",
            "--retry-all-errors",
            "--max-time",
            "90",
            url,
        ],
        stdout=subprocess.PIPE,
        check=True,
    ).stdout


def largest_holdings(fund: ElementTree.Element) -> list[dict]:
    positions = {}
    for instrument in fund.findall("{*}FinansiellaInstrument/{*}FinansielltInstrument"):
        name = instrument.findtext("{*}Instrumentnamn", "").strip()
        isin = instrument.findtext("{*}ISIN-kod_instrument", "").strip()
        weight = instrument.findtext(
            "{*}Andel_av_fondförmögenhet_instrument", ""
        ).strip()
        if not name or not weight:
            continue
        position = positions.setdefault(
            isin if ISIN.fullmatch(isin) else name,
            {
                "name": name,
                "isin": isin if ISIN.fullmatch(isin) else None,
                "weight_pct": Decimal(0),
            },
        )
        position["weight_pct"] += Decimal(weight)
    rows = sorted(
        (row for row in positions.values() if row["weight_pct"] > 0),
        key=lambda row: (-row["weight_pct"], row["name"], row["isin"] or ""),
    )
    return [row | {"weight_pct": float(row["weight_pct"])} for row in rows[:10]]


def parse_quarter(content: bytes, quarter: str, url: str) -> dict:
    funds = {}
    with ZipFile(BytesIO(content)) as archive:
        files = sorted(
            (path for path in archive.namelist() if path.endswith(".xml")),
            key=lambda path: path.rsplit("_", 1)[-1],
        )
        for path in files:
            root = ElementTree.fromstring(archive.read(path))
            fund = root.find("{*}Fondinformation")
            fund_id = fund.findtext("{*}Fond_institutnummer", "").strip()
            assets = fund.findtext("{*}Fondförmögenhet", "").strip()
            if not assets:
                funds.pop(fund_id, None)
                continue
            day = date.fromisoformat(
                root.findtext("{*}Rapportinformation/{*}Kvartalsslut")
            )
            if (
                not re.fullmatch(r"[0-9]+", fund_id)
                or f"{day.year}Q{(day.month - 1) // 3 + 1}" != quarter
            ):
                raise ValueError(f"Unexpected FI portfolio report in {quarter}: {path}")
            funds[fund_id] = {
                "date": day.isoformat(),
                "name": fund.findtext("{*}Fond_namn", "").strip(),
                "reporting_isin": fund.findtext("{*}Fond_ISIN-kod", "").strip(),
                "class_names": sorted(
                    {
                        node.text.strip()
                        for node in fund.findall(".//{*}Andelsklass_namn")
                        if node.text
                    }
                ),
                "assets_sek": float(Decimal(assets)),
                "holdings": largest_holdings(fund),
                "source_url": url,
            }
    if not funds:
        raise ValueError(f"No portfolios found in {quarter}")
    LOG.info("Read %s FI portfolio reports for %s", len(funds), quarter)
    return funds


def update_quarters(
    sources: dict[str, str],
    previous: dict,
    write: Callable[[str, dict], str],
) -> dict:
    changed = [
        (quarter, url)
        for quarter, url in sources.items()
        if previous.get(quarter, {}).get("source_url") != url
    ]

    def collect(item):
        quarter, url = item
        return parse_quarter(download_quarter(url), quarter, url)

    with ThreadPoolExecutor(max_workers=4) as executor:
        for (quarter, url), funds in zip(
            changed, executor.map(collect, changed), strict=True
        ):
            previous[quarter] = {"source_url": url, "key": write(quarter, funds)}
    return previous


def class_label(name: str) -> str:
    name = normalize("NFKC", name).casefold().replace("(", " ").replace(")", " ")
    return " ".join(name.split())


def portfolio_histories(
    quarters: dict, read: Callable[[str], dict]
) -> tuple[dict, dict]:
    histories = defaultdict(list)
    for _, entry in sorted(quarters.items()):
        for fund_id, report in read(entry["key"]).items():
            histories[fund_id].append(report)

    fund_names = {
        fund.isin: fund.name for funds in registry().values() for fund in funds
    }
    labels = defaultdict(set)
    for isin, name in fund_names.items():
        labels[class_label(name)].add(isin)

    direct = defaultdict(set)
    aliases = defaultdict(set)
    for fund_id, reports in histories.items():
        for report in reports:
            if report["reporting_isin"] in fund_names:
                direct[report["reporting_isin"]].add(fund_id)
        for name in reports[-1]["class_names"]:
            if not name:
                continue
            candidates = labels[class_label(name)]
            if len(candidates) == 1:
                (isin,) = candidates
                aliases[isin].add(fund_id)

    index = {}
    for isin in sorted(direct.keys() | aliases.keys()):
        matches = direct.get(isin) or aliases[isin]
        if len(matches) == 1:
            (index[isin],) = matches

    return index, {
        fund_id: {
            "fund_id": fund_id,
            "name": histories[fund_id][-1]["name"],
            "observations": [
                {
                    field: report[field]
                    for field in ("date", "assets_sek", "holdings", "source_url")
                }
                for report in histories[fund_id]
            ],
        }
        for fund_id in sorted(set(index.values()))
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("site", type=Path)
    parser.add_argument(
        "--latest-only", action="store_true", help="Fetch only the latest quarter"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    archive = args.archive / "portfolios"
    output = args.site / "v1" / "portfolios"
    archive.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    state = archive / "quarters.json"
    previous = json.loads(state.read_bytes()) if state.exists() else {}
    sources = quarter_sources()
    if args.latest_only:
        quarter = max(sources)
        sources = {quarter: sources[quarter]}

    def write_quarter(quarter, funds):
        revision = sha256(sources[quarter].encode()).hexdigest()[:16]
        key = f"{quarter}-{revision}.json"
        _write_json(archive / key, funds)
        return key

    quarters = update_quarters(sources, previous, write_quarter)
    index, portfolios = portfolio_histories(
        quarters, lambda key: json.loads((archive / key).read_bytes())
    )
    for fund_id, history in portfolios.items():
        _write_json(output / f"{fund_id}.json", history)
    _write_json(output / "index.json", index)
    _write_json(state, quarters)


if __name__ == "__main__":
    main()
