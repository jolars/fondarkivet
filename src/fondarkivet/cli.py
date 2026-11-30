"""Command-line interface for collecting and archiving fund NAVs."""

import logging
from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path

from .collector import fetch_quotes
from .output import build


def main(argv: Sequence[str] | None = None) -> None:
    parser = ArgumentParser(description="Collect fund NAVs and build the static API.")
    parser.add_argument("archive", type=Path, help="directory for historical NAV CSVs")
    parser.add_argument("site", type=Path, help="directory for the static API files")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    collection = fetch_quotes()
    build(collection.quotes, args.archive, args.site)
    if collection.failures:
        parser.exit(
            1, f"NAV collection failed for {len(collection.failures)} share classes\n"
        )
