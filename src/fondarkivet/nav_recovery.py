"""Track missed NAV collection windows and find verified PPM observations."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import ppm
from .collector import Collection
from .quotes import make_quote

STOCKHOLM = ZoneInfo("Europe/Stockholm")


def track_misses(
    pending: list[dict], previous: dict, status: dict, collection: Collection
) -> list[dict]:
    attempted_at = collection.attempted_at.isoformat()
    day = collection.attempted_at.astimezone(STOCKHOLM).date()
    skipped_refresh = (
        previous
        and (
            day
            - datetime.fromisoformat(previous["attempted_at"])
            .astimezone(STOCKHOLM)
            .date()
        ).days
        > 1
    )
    previous_dates = {
        row["isin"]: row["latest_date"]
        for row in previous.get("share_classes", [])
        if row["tracking_status"] == "tracked" and row["latest_date"] is not None
    }
    open_windows = {item["isin"]: item for item in pending if item["before"] is None}
    updated = [item for item in pending if item["before"] is not None]
    for row in status["share_classes"]:
        isin = row["isin"]
        if (
            row["tracking_status"] != "tracked"
            or collection.funds[isin].currency != "SEK"
        ):
            continue
        window = open_windows.pop(isin, None)
        quote = collection.quotes.get(isin)
        valuation = quote[1]["date"] if quote else None
        missed = (
            valuation is None
            or (day - date.fromisoformat(valuation)).days > row["stale_after_days"]
        )
        skipped_since = previous_dates.get(isin) if skipped_refresh else None
        if window is None and (missed or (skipped_since and valuation)):
            # Bound the search for a share class awaiting its first NAV.
            after = skipped_since or valuation or row["latest_date"]
            window = {
                "isin": isin,
                "after": after
                or (day - timedelta(days=row["stale_after_days"] + 1)).isoformat(),
                "synthetic_after": after is None,
                "before": None,
                "first_missed_at": attempted_at,
                "last_checked_at": None,
            }
        if window is None:
            continue
        if missed or valuation is None or valuation <= window["after"]:
            updated.append(window)
        elif (
            date.fromisoformat(valuation) - date.fromisoformat(window["after"])
        ).days > 1:
            updated.append(window | {"before": valuation})
    updated.extend(
        window | {"before": day.isoformat(), "synthetic_before": True}
        for window in open_windows.values()
        if (day - date.fromisoformat(window["after"])).days > 1
    )
    return sorted(updated, key=lambda item: (item["isin"], item["after"]))


def remember_daily_prices(
    pending: list[dict],
    mapping: dict[str, str],
    prices: dict[tuple[str, str], tuple[Decimal, str]],
) -> list[dict]:
    updated = []
    for window in pending:
        cache = window.get("daily_prices", {}).copy()
        for (number, day), (price, _) in prices.items():
            if (
                mapping[number] == window["isin"]
                and day >= window["after"]
                and (window["before"] is None or day <= window["before"])
            ):
                cache[number] = cache.get(number, {}) | {day: str(price)}
        updated.append(window | {"daily_prices": cache} if cache else window)
    return updated


def cached_daily_prices(
    pending: list[dict], mapping: dict[str, str]
) -> dict[tuple[str, str], tuple[Decimal, str]]:
    return {
        (number, day): (Decimal(price), ppm.DAILY_PRICES)
        for window in pending
        for number, dates in window.get("daily_prices", {}).items()
        if mapping.get(number) == window["isin"]
        for day, price in dates.items()
    }


def observations(
    pending: list[dict],
    names: dict[str, str],
    mapping: dict[str, str],
    issuer: dict[str, dict[str, Decimal]],
    daily: dict[tuple[str, str], tuple[Decimal, str]],
    historical: dict[tuple[str, str], tuple[Decimal, str]],
    checked_at: datetime,
    *,
    rejected: set[tuple[str, str]],
    completed_years: set[int],
    archived_dates: dict[str, set[str]],
) -> tuple[dict[str, dict[str, dict[str, str]]], list[dict]]:
    by_isin: dict[str, dict[str, tuple[Decimal, str]]] = defaultdict(dict)
    conflicts = set()
    historical_days: dict[str, set[str]] = defaultdict(set)
    latest_day = checked_at.astimezone(STOCKHOLM).date().isoformat()
    for prices in (daily, historical):
        evidence = ((key, price) for key, (price, _) in prices.items())
        corroborated = ppm.corroborated_numbers(mapping, evidence, issuer)
        for (number, day), (price, url) in prices.items():
            if (
                number not in corroborated
                or (number, day) in rejected
                or day > latest_day
            ):
                continue
            isin = mapping[number]
            previous = by_isin[isin].get(day)
            if previous is not None and previous[0] != price:
                conflicts.add((isin, day))
            by_isin[isin][day] = price, url
            if prices is historical:
                historical_days[number].add(day)

    batches: dict[str, dict[str, dict[str, str]]] = {}
    remaining = []
    eligible = set(mapping.values())
    rejected_by_isin: dict[str, set[str]] = defaultdict(set)
    for number, day in rejected:
        rejected_by_isin[mapping[number]].add(day)
    for window in pending:
        isin = window["isin"]
        after, before = window["after"], window["before"]
        if isin not in eligible:
            remaining.append(window)
            continue
        unresolved = rejected_by_isin[isin] - archived_dates.get(isin, set())
        for day, (price, url) in by_isin.get(isin, {}).items():
            if day <= after or (before is not None and day >= before):
                continue
            if (isin, day) in conflicts:
                if day not in archived_dates.get(isin, set()):
                    unresolved.add(day)
                continue
            _, row = make_quote(
                isin, names[isin], date.fromisoformat(day), price, "SEK", url
            )
            batches.setdefault(isin, {})[day] = row
        covered = (
            before is not None
            and not any(after < day < before for day in unresolved)
            and completed_years.issuperset(range(int(after[:4]), int(before[:4]) + 1))
            and any(
                mapping[number] == isin
                and (after in days or window.get("synthetic_after", False))
                and (
                    before in days
                    or (window.get("synthetic_before", False) and max(days) >= before)
                )
                for number, days in historical_days.items()
            )
        )
        if not covered:
            remaining.append(window | {"last_checked_at": checked_at.isoformat()})
    return batches, remaining
