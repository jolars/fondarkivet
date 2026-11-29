"""Collect fund data and build the local JSON API."""

import json
import logging
from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

from .fund_data import merge_history, snapshot, today
from .fund_sources import collect
from .quotes import ISIN


def _write_json(path: Path, value: object) -> None:
    content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False
    ) as file:
        file.write(content)
        file.close()
        Path(file.name).replace(path)


def build(archive: Path, site: Path, incoming: dict[str, dict], as_of: str) -> None:
    archive = archive / "fund-data"
    site = site / "v1" / "fund-data"
    archive.mkdir(parents=True, exist_ok=True)
    site.mkdir(parents=True, exist_ok=True)

    histories = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(archive.glob("*.json"))
        if ISIN.fullmatch(path.stem)
    }
    for isin, data in incoming.items():
        histories[isin] = merge_history(isin, histories.get(isin), data)
        _write_json(archive / f"{isin}.json", histories[isin])
    for isin, history in histories.items():
        _write_json(site / f"{isin}.json", history)
    _write_json(site / "latest.json", snapshot(histories, as_of))


def main(argv: Sequence[str] | None = None) -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("site", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    day = today()
    build(args.archive, args.site, collect(day), day)
