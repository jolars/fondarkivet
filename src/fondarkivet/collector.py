"""Collect the latest NAVs from all configured providers."""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import InvalidOperation
from functools import partial
from http.client import HTTPException
from pathlib import Path
from time import sleep
from urllib.error import HTTPError

from .funds import Fund, LookupFields, load_funds
from .providers import (
    amf,
    avanza,
    bnp_paribas,
    carnegie,
    danske_invest,
    dnb,
    financial_times,
    handelsbanken,
    lansforsakringar,
    nordea,
    nordnet,
    plus,
    seb,
    spiltan,
    storebrand,
    swedbank_robur,
)
from .quotes import Quote

REGISTRY = Path(__file__).with_name("fund_registry.json")
LOG = logging.getLogger(__name__)
MAX_PROVIDER_WORKERS = 4
MISSED_NAV_RETRY_DELAY = 60
SOURCE_ERRORS = (
    OSError,
    HTTPException,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    InvalidOperation,
)
PROVIDERS: dict[str, tuple[Callable[[list[Fund]], dict[str, Quote]], LookupFields]] = {
    "amf": (amf.fetch_quotes, {}),
    "avanza": (avanza.fetch_quotes, {"page_id": int}),
    "bnp_paribas": (bnp_paribas.fetch_quotes, {}),
    "carnegie": (carnegie.fetch_quotes, {}),
    "danske_invest": (danske_invest.fetch_quotes, {}),
    "dnb": (dnb.fetch_quotes, {}),
    "financial_times": (financial_times.fetch_quotes, {}),
    "handelsbanken": (
        handelsbanken.fetch_quotes,
        {"security_id": str, "share_class": str},
    ),
    "lansforsakringar": (lansforsakringar.fetch_quotes, {}),
    "nordea": (nordea.fetch_quotes, {"slug": str}),
    "nordnet": (nordnet.fetch_quotes, {"slug": str}),
    "plus": (plus.fetch_quotes, {"slug": str, "page_id": int}),
    "seb": (seb.fetch_quotes, {}),
    "spiltan": (spiltan.fetch_quotes, {"slug": str}),
    "storebrand": (storebrand.fetch_quotes, {}),
    "swedbank_robur": (swedbank_robur.fetch_quotes, {}),
}


@dataclass
class Collection:
    attempted_at: datetime
    funds: dict[str, Fund]
    quotes: dict[str, Quote]
    failures: dict[str, str]
    failed_providers: set[str] = field(default_factory=set)


def fetch_with_retry[T](
    fetch: Callable[[], T], *, retry_missing_fields: bool = False
) -> T:
    for attempt in range(1, 4):
        try:
            return fetch()
        except (OSError, HTTPException, KeyError) as error:
            if isinstance(error, KeyError) and not retry_missing_fields:
                raise
            if (
                isinstance(error, HTTPError)
                and error.code not in (408, 429)
                and not (500 <= error.code < 600)
            ):
                raise
            if attempt == 3:
                raise
            sleep(2**attempt)
    raise AssertionError("Unreachable retry attempt")


def registry() -> dict[str, list[Fund]]:
    return load_funds(
        REGISTRY, {name: fields for name, (_, fields) in PROVIDERS.items()}
    )


def _fetch_provider(
    provider: str, share_classes: list[Fund]
) -> tuple[dict[str, Quote], dict[str, str]]:
    quotes = {}
    failures = {}
    shared_sources = {
        "carnegie": (carnegie.fetch_share_classes, carnegie.parse_quote),
        "danske_invest": (danske_invest.fetch_share_classes, danske_invest.parse_quote),
        "dnb": (dnb.fetch_share_classes, dnb.parse_quote),
        "spiltan": (spiltan.fetch_page, spiltan.parse_quote),
    }
    fetch_provider_quotes, _ = PROVIDERS[provider]
    shared = shared_sources.get(provider)
    if shared is not None:
        fetch_shared, parse_quote = shared
        try:
            data = fetch_with_retry(fetch_shared)
        except SOURCE_ERRORS as error:
            LOG.warning("%s shared NAV page: %s", provider, error)
            return quotes, dict.fromkeys(
                (fund.isin for fund in share_classes), provider
            )
    for fund in share_classes:
        try:
            if shared is not None:
                quote = parse_quote(data, fund)
            else:
                quote = fetch_with_retry(
                    partial(fetch_provider_quotes, [fund]),
                    retry_missing_fields=provider == "seb",
                )[fund.isin]
            if quote[1]["currency"] != fund.currency:
                raise ValueError(f"Expected {fund.currency} NAV for {fund.isin}")
        except SOURCE_ERRORS as error:
            LOG.warning("%s NAV for %s: %s", provider, fund.isin, error)
            failures[fund.isin] = provider
        else:
            quotes[fund.isin] = quote
    return quotes, failures


def fetch_quotes(*, retry_misses: bool = False) -> Collection:
    attempted_at = datetime.now(UTC)
    funds = registry()
    quotes = {}
    failures = {}
    failed_providers = set()
    with ThreadPoolExecutor(max_workers=MAX_PROVIDER_WORKERS) as executor:
        results = dict(
            zip(
                funds, executor.map(_fetch_provider, funds, funds.values()), strict=True
            )
        )
        misses = {
            provider: [fund for fund in funds[provider] if fund.isin in failed]
            for provider, (_, failed) in results.items()
            if failed
        }
        if retry_misses and misses:
            LOG.info("Retrying %d missed NAVs", sum(map(len, misses.values())))
            sleep(MISSED_NAV_RETRY_DELAY)
            retried = executor.map(_fetch_provider, misses, misses.values())
            for provider, (recovered, still_failed) in zip(
                misses, retried, strict=True
            ):
                initial_quotes, _ = results[provider]
                results[provider] = (initial_quotes | recovered, still_failed)
        for provider, (provider_quotes, provider_failures) in results.items():
            quotes.update(provider_quotes)
            failures.update(provider_failures)
            if provider_failures and not provider_quotes:
                failed_providers.add(provider)
    return Collection(
        attempted_at,
        {fund.isin: fund for group in funds.values() for fund in group},
        quotes,
        failures,
        failed_providers,
    )
