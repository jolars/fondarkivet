"""Merge fund facts and events and build the public snapshot."""

import re
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .quotes import ISIN

FEES = (
    "management_fee",
    "ongoing_charges",
    "transaction_costs",
    "performance_fee",
    "entry_fee",
    "exit_fee",
)
PROFILES = (
    "category",
    "strategy",
    "benchmark",
    "risk_indicator",
    "recommended_holding_years",
    "inception_date",
    "distribution_policy",
    "currency_hedged",
)
FIELDS = FEES + ("performance_fee_rule",) + PROFILES


def today() -> str:
    return datetime.now(ZoneInfo("Europe/Stockholm")).date().isoformat()


def decimal_string(value: object) -> str:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Expected a finite decimal")
    if not number:
        return "0"
    result = format(number, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def check_date(value: str) -> None:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"Expected ISO date, got {value!r}")


def observation(
    field: str,
    value: object,
    source_url: str,
    observed_on: str,
    *,
    scope: str = "share_class",
    effective_on: str | None = None,
    period_start: str | None = None,
    period_end: str | None = None,
) -> dict:
    if field not in FIELDS or scope not in {"share_class", "fund"}:
        raise ValueError(f"Unexpected field or scope: {field}, {scope}")
    if not source_url.startswith("https://"):
        raise ValueError("Expected an HTTPS source URL")
    check_date(observed_on)
    if field in FEES:
        value = decimal_string(value)
    elif field == "risk_indicator":
        if type(value) is not int or not 1 <= value <= 7:
            raise ValueError("Risk indicator must be an integer from 1 to 7")
    elif field == "currency_hedged":
        if type(value) is not bool:
            raise ValueError("Expected a boolean hedging policy")
    elif field == "recommended_holding_years":
        value = decimal_string(value)
        if Decimal(value) <= 0:
            raise ValueError("Expected a positive holding period")
    elif field == "inception_date":
        check_date(value)
    elif not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected nonempty text for {field}")

    record = {
        "value": value,
        "scope": scope,
        "source_url": source_url,
        "observed_on": observed_on,
    }
    if period_start is not None and (period_end is None or period_start > period_end):
        raise ValueError("Invalid reporting period")
    for key, day in (
        ("effective_on", effective_on),
        ("period_start", period_start),
        ("period_end", period_end),
    ):
        if day is not None:
            check_date(day)
            record[key] = day
    return record


def event_record(record: dict) -> dict:
    result = record.copy()
    event_type = result["type"]
    if event_type not in {"distribution", "merger", "closure"}:
        raise ValueError(f"Unexpected event type: {event_type}")
    if not result["id"].strip() or not result["source_url"].startswith("https://"):
        raise ValueError("Expected an event ID and HTTPS source URL")
    if event_type == "distribution":
        if not re.fullmatch(r"[A-Z]{3}", result["currency"]):
            raise ValueError("Expected a three-letter currency code")
        result["amount_per_unit"] = decimal_string(result["amount_per_unit"])
        if Decimal(result["amount_per_unit"]) <= 0:
            raise ValueError("Expected a positive distribution")
        if not any(result.get(key) for key in ("ex_on", "record_on", "paid_on")):
            raise ValueError("Expected at least one distribution date")
    else:
        check_date(result["effective_on"])
    for key in ("ex_on", "record_on", "paid_on", "effective_on"):
        if result.get(key) is not None:
            check_date(result[key])
    if result.get("successor_isin") and not ISIN.fullmatch(result["successor_isin"]):
        raise ValueError("Invalid successor ISIN")
    if result.get("conversion_ratio") is not None:
        result["conversion_ratio"] = decimal_string(result["conversion_ratio"])
        if Decimal(result["conversion_ratio"]) <= 0:
            raise ValueError("Expected a positive conversion ratio")
    return result


def _date(record: dict) -> str:
    return (
        record.get("effective_on") or record.get("period_end") or record["observed_on"]
    )


def _order(record: dict) -> tuple[str, str]:
    return _date(record), record["observed_on"]


def _same_value(left: dict, right: dict) -> bool:
    return (left["value"], left["scope"]) == (right["value"], right["scope"])


def _merge_observation(timeline: list[dict], incoming: dict) -> None:
    day = _date(incoming)
    date_keys = ("effective_on", "period_start", "period_end")
    dates = tuple(incoming.get(key) for key in date_keys)
    previous = next(
        (entry for entry in reversed(timeline) if _date(entry) <= day), None
    )
    if (
        previous is not None
        and _same_value(previous, incoming)
        and (not any(dates) or tuple(previous.get(key) for key in date_keys) == dates)
    ):
        return
    if any(dates) and any(
        _same_value(entry, incoming)
        and entry["observed_on"] == incoming["observed_on"]
        and tuple(entry.get(key) for key in date_keys) == dates
        for entry in timeline
    ):
        return
    if incoming.get("effective_on"):
        # Add the effective date to the existing observation if the new evidence
        # explains a value we already saw and there has been no intervening change.
        latest = next(
            (
                entry
                for entry in reversed(timeline)
                if _date(entry) <= incoming["observed_on"]
            ),
            None,
        )
        if (
            latest is not None
            and _same_value(latest, incoming)
            and not any(latest.get(key) for key in date_keys)
            and day <= latest["observed_on"]
            and not any(
                day < _date(entry) <= _date(latest) and entry is not latest
                for entry in timeline
            )
        ):
            timeline.remove(latest)
            incoming = incoming | {"observed_on": latest["observed_on"]}
    timeline.append(incoming)
    timeline.sort(key=_order)


def merge_history(isin: str, existing: dict | None, incoming: dict) -> dict:
    history = (
        deepcopy(existing) if existing else {"isin": isin, "fields": {}, "events": []}
    )
    for field, observations in incoming["fields"].items():
        timeline = history["fields"].setdefault(field, [])
        for record in sorted(observations, key=_order):
            _merge_observation(timeline, record)
    events = {event["id"]: event for event in history["events"]}
    for event in incoming["events"]:
        events[event["id"]] = event
    history["events"] = sorted(
        events.values(),
        key=lambda event: (
            event.get("effective_on")
            or event.get("ex_on")
            or event.get("record_on")
            or event["paid_on"],
            event["id"],
        ),
    )
    if pension := incoming.get("ppm"):
        saved = history.setdefault("ppm", {"listings": [], "fees": []})
        listings = {record["fund_number"]: record for record in saved["listings"]}
        for record in pension["listings"]:
            previous = listings.get(record["fund_number"])
            if previous is None or record["observed_on"] >= previous["observed_on"]:
                listings[record["fund_number"]] = record
        saved["listings"] = [listings[number] for number in sorted(listings)]

        fees = {
            (record["fund_number"], record["observed_on"]): record
            for record in saved["fees"] + pension["fees"]
        }
        saved["fees"] = [fees[key] for key in sorted(fees)]
    return history


def _ppm_snapshot(pension: dict, as_of: str) -> dict:
    fees = {}
    for record in pension["fees"]:
        if record["observed_on"] <= as_of:
            fees[record["fund_number"]] = record
    return {
        "listings": [
            record for record in pension["listings"] if record["observed_on"] <= as_of
        ],
        "fees": list(fees.values()),
    }


def snapshot(histories: dict[str, dict], as_of: str) -> list[dict]:
    return [
        {
            "isin": isin,
            "fields": {
                field: next(
                    (
                        record
                        for record in reversed(fields.get(field, []))
                        if _date(record) <= as_of
                    ),
                    None,
                )
                for field in FIELDS
            },
            **(
                {"ppm": _ppm_snapshot(history["ppm"], as_of)}
                if "ppm" in history
                else {}
            ),
        }
        for isin, history in sorted(histories.items())
        if (fields := history["fields"]) or history["events"] or history.get("ppm")
    ]
