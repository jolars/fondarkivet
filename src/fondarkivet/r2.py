"""Publish incremental NAV releases to Cloudflare R2."""

import csv
import json
import logging
import os
from argparse import ArgumentParser
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from io import StringIO
from itertools import batched
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from . import nav_recovery, portfolios, ppm
from .collector import REGISTRY, SOURCE_ERRORS, Collection, fetch_quotes
from .fund_data import merge_history, snapshot, today
from .fund_sources import collect as collect_fund_data
from .output import FIELDS
from .quotes import CURRENCY, ISIN

ACTIVE = "active.json"
OBJECTS = "objects/"
PARALLELISM = 16
LOG = logging.getLogger(__name__)
type Rows = dict[str, dict[str, str]]
type Batch = tuple[str, dict[str, str], Rows]


class Conflict(Exception):
    """Another publisher advanced the active release."""


class Store:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    def read(self, key: str) -> tuple[bytes, str] | None:
        try:
            result = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise
        with result["Body"] as body:
            return body.read(), result["ETag"]

    def require(self, key: str) -> bytes:
        item = self.read(key)
        if item is None:
            raise ValueError(f"Archive object is missing: {key}")
        return item[0]

    def put(self, key: str, content: bytes, etag: str | None = None) -> None:
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=content, **condition
            )
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] in (409, 412):
                raise Conflict(key) from error
            raise

    def objects(self):
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=OBJECTS
        )
        for page in pages:
            yield from page.get("Contents", [])

    def delete(self, keys: Sequence[str]) -> None:
        result = self.client.delete_objects(
            Bucket=self.bucket,
            Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
        )
        if result.get("Errors"):
            raise ValueError(f"R2 failed to delete {len(result['Errors'])} objects")


def json_bytes(value) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode()


def csv_bytes(rows: Iterable[dict[str, str]]) -> bytes:
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode()


def read_rows(content: bytes) -> Rows:
    reader = csv.DictReader(StringIO(content.decode(), newline=""))
    if tuple(reader.fieldnames or ()) != FIELDS:
        raise ValueError("Unexpected NAV CSV columns")
    rows = {}
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"Malformed NAV CSV row {reader.line_num}")
        day = row["date"]
        if day in rows:
            raise ValueError(f"Duplicate NAV date: {day}")
        rows[day] = row
    return rows


def validate(isin: str, rows: Rows) -> None:
    if ISIN.fullmatch(isin) is None:
        raise ValueError(f"Invalid share-class ISIN: {isin}")
    for day, row in rows.items():
        nav = Decimal(row["nav"])
        if (
            row["isin"] != isin
            or date.fromisoformat(day).isoformat() != day
            or not nav.is_finite()
            or nav <= 0
            or CURRENCY.fullmatch(row["currency"]) is None
            or not row["source_url"]
        ):
            raise ValueError(f"Invalid observation for {isin} on {day}")


@dataclass
class Release:
    store: Store
    key: str | None
    previous: str | None
    etag: str | None
    shards: dict[str, dict]
    index: dict[str, str]
    manifest: dict

    @classmethod
    def load(cls, store: Store):
        item = store.read(ACTIVE)
        if item is None:
            return cls(store, None, None, None, {}, {}, {})
        body, etag = item
        pointer = json.loads(body)
        key = pointer["current"]
        release = json.loads(store.require(key))
        index = release["shards"]
        shards = {
            suffix: json.loads(store.require(shard)) for suffix, shard in index.items()
        }
        return cls(store, key, pointer.get("previous"), etag, shards, index, release)

    def write(self, suffix: str, content: bytes) -> str:
        key = f"{OBJECTS}{uuid4().hex}/{suffix}"
        self.store.put(key, content)
        return key

    def update(
        self, batch: Batch, *, fill_missing: bool, recorded_at: str
    ) -> tuple[str, dict | None]:
        isin, fund, rows = batch
        validate(isin, rows)
        existing = self.shards.get(isin[-2:], {}).get(isin)
        if existing and fill_missing:
            fund = existing["fund"]
        elif existing and fund["name"] == isin:
            fund = fund | {"name": existing["fund"]["name"]}
        chunks = json.loads(self.store.require(existing["history"])) if existing else {}
        corrections = existing.get("corrections", {}).copy() if existing else {}
        latest = existing["latest"] if existing else rows[min(rows)]
        if any(row["currency"] != latest["currency"] for row in rows.values()):
            raise ValueError(f"Inconsistent NAV currency for {isin}")
        changed = False
        years: dict[str, Rows] = {}
        for day, row in rows.items():
            years.setdefault(day[:4], {})[day] = row

        for year, incoming in years.items():
            archived = (
                read_rows(self.store.require(chunks[year])) if year in chunks else {}
            )
            if fill_missing:
                incoming = {
                    day: row for day, row in incoming.items() if day not in archived
                }
            for day, row in incoming.items():
                if day >= latest["date"]:
                    latest = row
            if any(archived.get(day) != row for day, row in incoming.items()):
                revised = [
                    {
                        "recorded_at": recorded_at,
                        "previous": archived[day],
                        "replacement": row,
                    }
                    for day, row in sorted(incoming.items())
                    if day in archived
                    and Decimal(archived[day]["nav"]) != Decimal(row["nav"])
                ]
                if revised:
                    old = (
                        self.store.require(corrections[year])
                        if year in corrections
                        else b""
                    )
                    content = old + b"".join(map(json_bytes, revised))
                    corrections[year] = self.write(
                        f"corrections/{isin}/{year}.jsonl", content
                    )
                archived.update(incoming)
                content = csv_bytes(archived[day] for day in sorted(archived))
                chunks[year] = self.write(f"{isin}/{year}.csv", content)
                changed = True

        entry = {"fund": fund, "latest": latest, "history": None}
        if corrections:
            entry["corrections"] = corrections
        if changed:
            entry["history"] = self.write(f"{isin}.json", json_bytes(chunks))
        elif existing:
            entry["history"] = existing["history"]
        return isin, entry if entry != existing else None

    def nav_manifest(self, changed_shards: set[str]) -> dict:
        for suffix in sorted(changed_shards):
            self.index[suffix] = self.write(
                f"index/{suffix}.json", json_bytes(self.shards[suffix])
            )

        entries = [
            (isin, entry)
            for shard in self.shards.values()
            for isin, entry in shard.items()
        ]
        entries.sort()
        catalog = []
        latest = []
        for isin, entry in entries:
            row = entry["latest"]
            latest.append(row)
            catalog.append(
                {
                    "isin": isin,
                    "name": entry["fund"]["name"],
                    "currency": row["currency"],
                    "latest_date": row["date"],
                    "source_url": entry["fund"]["source_url"],
                }
            )
        return self.manifest | {
            "shards": self.index,
            "catalog": self.write("funds.json", json_bytes(catalog)),
            "latest": self.write("latest.csv", csv_bytes(latest)),
        }

    def commit_manifest(self, manifest: dict) -> None:
        key = self.write("release.json", json_bytes(manifest))
        self.store.put(
            ACTIVE, json_bytes({"current": key, "previous": self.key}), self.etag
        )


def nav_status(release: Release, previous: dict, collection: Collection | None) -> dict:
    saved = {row["isin"]: row for row in previous.get("share_classes", [])}
    latest = {
        isin: entry["latest"]["date"]
        for shard in release.shards.values()
        for isin, entry in shard.items()
    }
    tracked = (
        {isin: fund.stale_after_days for isin, fund in collection.funds.items()}
        if collection is not None
        else {
            isin: row["stale_after_days"]
            for isin, row in saved.items()
            if row["tracking_status"] == "tracked"
        }
    )
    attempted_at = (
        collection.attempted_at.isoformat() if collection else previous["attempted_at"]
    )
    day = (
        datetime.fromisoformat(attempted_at)
        .astimezone(ZoneInfo("Europe/Stockholm"))
        .date()
    )
    classes = []
    for isin in sorted(latest.keys() | tracked.keys()):
        old = saved.get(isin, {})
        last_collected = old.get("last_collected_at")
        outcome = old.get("last_attempt", "unknown")
        if collection is not None and isin in tracked:
            outcome = "success" if isin in collection.quotes else "failed"
            if outcome == "success":
                last_collected = attempted_at
        valuation = latest.get(isin)
        threshold = tracked.get(isin)
        classes.append(
            {
                "isin": isin,
                "tracking_status": "tracked" if threshold is not None else "archived",
                "latest_date": valuation,
                "last_collected_at": last_collected,
                "last_attempt": outcome,
                "stale_after_days": threshold,
                "stale": (
                    (day - date.fromisoformat(valuation)).days > threshold
                    if valuation is not None and threshold is not None
                    else None
                ),
            }
        )
    return {"attempted_at": attempted_at, "share_classes": classes}


def warn_ppm(error: Exception, source: str) -> None:
    LOG.warning("Could not check Pensionsmyndigheten NAVs from %s: %s", source, error)
    if os.getenv("GITHUB_ACTIONS") == "true":
        print(
            "::warning title=NAV recovery::Could not check a Pensionsmyndigheten price source"
        )


def recover_ppm(
    release: Release, pending: list[dict], *, historical: bool, checked_at: datetime
) -> tuple[list[Batch], list[dict]]:
    entries = {}
    foreign_isins = set()
    for window in pending:
        isin = window["isin"]
        if entry := release.shards.get(isin[-2:], {}).get(isin):
            if entry["latest"]["currency"] == "SEK":
                entries[isin] = entry
            else:
                foreign_isins.add(isin)
    pending = [window for window in pending if window["isin"] not in foreign_isins]
    if not pending:
        return [], pending

    prices = {}
    rejected = set()
    completed_years = set()
    try:
        list_url, workbooks = ppm.files()
        mapping = ppm.native_sek_mapping(
            ppm.fund_list(list_url), {window["isin"] for window in pending}
        )
        if not mapping:
            return [], pending
        if historical:
            eligible = set(mapping.values())
            years = {
                year
                for year in workbooks
                for window in pending
                if window["isin"] in eligible
                and int(window["after"][:4]) <= year
                and (window["before"] is None or year <= int(window["before"][:4]))
            }
            for year in sorted(years):
                url = workbooks[year]
                try:
                    accepted, ambiguous = ppm.historical_series(url, set(mapping))
                except (*SOURCE_ERRORS, *ppm.WORKBOOK_ERRORS) as error:
                    warn_ppm(error, url)
                    continue
                completed_years.add(year)
                prices.update(
                    (key, (price, url))
                    for key, price in accepted.items()
                    if key[1].startswith(str(year))
                )
                rejected.update(
                    key for key in ambiguous if key[1].startswith(str(year))
                )
        else:
            prices = {
                key: (price, ppm.DAILY_PRICES)
                for key, price in ppm.daily_prices().items()
                if key[0] in mapping
            }
    except SOURCE_ERRORS as error:
        warn_ppm(error, "the fund list or daily price feed")
        return [], pending

    if not historical:
        pending = nav_recovery.remember_daily_prices(pending, mapping, prices)
        daily = nav_recovery.cached_daily_prices(pending, mapping) | prices
        prices = {}
    else:
        daily = nav_recovery.cached_daily_prices(pending, mapping)
    if not daily and not prices:
        return [], pending
    years = {day[:4] for _, day in daily.keys() | prices.keys() | rejected}
    issuer = {}
    archived_dates = {}
    for isin in sorted(set(mapping.values()) & entries.keys()):
        chunks = json.loads(release.store.require(entries[isin]["history"]))
        archived = {
            day: row
            for year in years & chunks.keys()
            for day, row in read_rows(release.store.require(chunks[year])).items()
        }
        archived_dates[isin] = set(archived)
        issuer[isin] = {
            day: Decimal(row["nav"])
            for day, row in archived.items()
            if not ppm.is_price_source(row["source_url"])
        }
    rows, remaining = nav_recovery.observations(
        pending,
        {isin: entry["fund"]["name"] for isin, entry in entries.items()},
        mapping,
        issuer,
        daily,
        prices,
        checked_at,
        rejected=rejected,
        completed_years=completed_years,
        archived_dates=archived_dates,
    )
    return [
        (isin, entries[isin]["fund"], values) for isin, values in rows.items()
    ], remaining


def publish(
    store: Store,
    batches: Callable[[], Iterable[Batch]],
    *,
    fill_missing: bool = False,
    collection: Collection | None = None,
    recovery: Literal["daily", "historical"] | None = None,
) -> dict:
    recorded_at = datetime.now(UTC).isoformat()
    for attempt in range(3):
        release = Release.load(store)
        status_key = release.manifest.get("nav_status")
        previous = json.loads(store.require(status_key)) if status_key else {}
        if (
            collection
            and previous
            and collection.attempted_at
            <= datetime.fromisoformat(previous["attempted_at"])
        ):
            LOG.info("A newer NAV collection has already been published")
            return previous
        changed_shards = set()
        changed_funds = 0
        seen = set()
        try:
            recovery_key = release.manifest.get("nav_recovery")
            pending = (
                json.loads(store.require(recovery_key))
                if recovery_key and (collection is not None or recovery is not None)
                else []
            )
            remaining = pending
            incoming = batches()
            if recovery is not None:
                incoming, remaining = recover_ppm(
                    release,
                    pending,
                    historical=recovery == "historical",
                    checked_at=datetime.fromisoformat(recorded_at),
                )
            update = partial(
                release.update, fill_missing=fill_missing, recorded_at=recorded_at
            )
            with ThreadPoolExecutor(max_workers=PARALLELISM) as executor:
                for group in batched(
                    (batch for batch in incoming if batch[2]), PARALLELISM
                ):
                    for isin, entry in executor.map(update, group):
                        if isin in seen:
                            raise ValueError(f"Multiple batches for {isin}")
                        seen.add(isin)
                        if entry is not None:
                            suffix = isin[-2:]
                            release.shards.setdefault(suffix, {})[isin] = entry
                            changed_shards.add(suffix)
                            changed_funds += 1
            if not changed_shards and release.key is None:
                raise ValueError("Cannot initialize an empty NAV archive")
            manifest = (
                release.nav_manifest(changed_shards)
                if changed_shards
                else release.manifest
            )
            current = (
                nav_status(release, previous, collection)
                if collection or previous
                else {}
            )
            if current != previous:
                manifest = manifest | {
                    "nav_status": release.write("nav-status.json", json_bytes(current))
                }
            if collection is not None:
                remaining = nav_recovery.track_misses(
                    pending, previous, current, collection
                )
            if remaining != pending:
                manifest = manifest | {
                    "nav_recovery": release.write(
                        "nav-recovery.json", json_bytes(remaining)
                    )
                }
            if changed_shards or current != previous or remaining != pending:
                release.commit_manifest(manifest)
            LOG.info("Published %d changed share classes", changed_funds)
            if recovery is not None:
                LOG.info("%d unresolved NAV collection windows", len(remaining))
            return current
        except Conflict:
            if attempt == 2:
                raise
            LOG.info("Release changed during publication, retrying")


def publish_fund_data(store: Store, incoming: dict[str, dict], as_of: str) -> None:
    for attempt in range(3):
        release = Release.load(store)
        if release.key is None:
            raise ValueError("Initialize the NAV archive before publishing fund data")

        existing = release.manifest.get("fund_data", {})
        keys = existing.get("histories", {}).copy()
        histories = {}
        for isin in sorted(keys.keys() | incoming.keys()):
            old = json.loads(store.require(keys[isin])) if isin in keys else None
            current = (
                merge_history(isin, old, incoming[isin]) if isin in incoming else old
            )
            histories[isin] = current
            if current != old:
                keys[isin] = release.write(
                    f"fund-data/{isin}.json", json_bytes(current)
                )

        latest_key = existing.get("latest")
        previous = json.loads(store.require(latest_key)) if latest_key else []
        current = snapshot(histories, as_of)
        if current != previous:
            latest_key = release.write("fund-data/latest.json", json_bytes(current))
        if not keys:
            return
        fund_data = {"histories": keys, "latest": latest_key}
        if fund_data == existing:
            LOG.info("Fund data unchanged for %d share classes", len(keys))
            return
        try:
            release.commit_manifest(release.manifest | {"fund_data": fund_data})
            LOG.info("Published fund data for %d share classes", len(keys))
            return
        except Conflict:
            if attempt == 2:
                raise
            LOG.info("Release changed during publication, retrying")


def publish_portfolios(store: Store) -> None:
    registry_revision = sha256(REGISTRY.read_bytes()).hexdigest()
    for attempt in range(3):
        release = Release.load(store)
        if release.key is None:
            raise ValueError("Initialize the NAV archive before publishing portfolios")
        previous = release.manifest.get("portfolios", {})
        archived = previous.get("quarters", {})
        quarters = portfolios.update_quarters(
            portfolios.quarter_sources(),
            archived.copy(),
            lambda quarter, funds, release=release: release.write(
                f"portfolio-reports/{quarter}.json", json_bytes(funds)
            ),
        )
        if (
            quarters == archived
            and previous.get("registry_revision") == registry_revision
        ):
            LOG.info("FI portfolios unchanged")
            return

        index, histories = portfolios.portfolio_histories(
            quarters, lambda key: json.loads(store.require(key))
        )

        def write_history(item, release=release):
            fund_id, history = item
            return fund_id, release.write(
                f"portfolios/{fund_id}.json", json_bytes(history)
            )

        with ThreadPoolExecutor(max_workers=PARALLELISM) as executor:
            keys = dict(executor.map(write_history, histories.items()))
        current = {
            "quarters": quarters,
            "registry_revision": registry_revision,
            "index": release.write("portfolios/index.json", json_bytes(index)),
            "histories": keys,
        }
        try:
            release.commit_manifest(release.manifest | {"portfolios": current})
            LOG.info(
                "Published %d FI portfolios for %d share classes", len(keys), len(index)
            )
            return
        except Conflict:
            if attempt == 2:
                raise
            LOG.info("Release changed during publication, retrying")


def import_batches(archive: Path) -> Iterable[Batch]:
    metadata = archive / "funds.json"
    funds = json.loads(metadata.read_bytes()) if metadata.exists() else {}
    histories = sorted(archive.glob("*.csv"))
    if not histories:
        raise ValueError(f"No CSV histories in {archive}")
    for path in histories:
        rows = read_rows(path.read_bytes())
        if rows:
            isin = path.stem
            fund = funds.get(
                isin, {"name": isin, "source_url": rows[max(rows)]["source_url"]}
            )
            yield isin, fund, rows


def verify(store: Store, archive: Path) -> None:
    release = Release.load(store)
    expected = set()
    count = 0
    for isin, fund, rows in import_batches(archive):
        expected.add(isin)
        entry = release.shards.get(isin[-2:], {}).get(isin)
        if entry is None or entry["fund"] != fund or entry["latest"] != rows[max(rows)]:
            raise ValueError(f"Archive metadata differs for {isin}")
        chunks = json.loads(store.require(entry["history"]))
        actual = {}
        for key in chunks.values():
            actual.update(read_rows(store.require(key)))
        if actual != rows:
            raise ValueError(f"Archive observations differ for {isin}")
        count += len(rows)
    if expected != {isin for shard in release.shards.values() for isin in shard}:
        raise ValueError("Archive ISINs differ")
    if release.key is None:
        raise ValueError("No active archive release")
    LOG.info("Verified %d observations across %d share classes", count, len(expected))


def release_objects(pointer: bytes, read: Callable[[str], bytes]) -> set[str]:
    """Find immutable objects referenced by both releases in an active pointer."""
    reachable: set[str] = set()
    visited: set[str] = set()

    def add(key: str) -> None:
        if (
            not isinstance(key, str)
            or not key.startswith(OBJECTS)
            or any(part in ("", ".", "..") for part in key.split("/"))
        ):
            raise ValueError(f"Invalid archive object key: {key!r}")
        reachable.add(key)

    def manifest(key: str) -> dict:
        add(key)
        if key in visited:
            return {}
        visited.add(key)
        return json.loads(read(key))

    active = json.loads(pointer)
    for key in (active["current"], active.get("previous")):
        if key is None or key in visited:
            continue
        root = manifest(key)
        add(root["catalog"])
        add(root["latest"])
        if "nav_status" in root:
            add(root["nav_status"])
        if "nav_recovery" in root:
            add(root["nav_recovery"])
        if fund_data := root.get("fund_data"):
            add(fund_data["latest"])
            for history in fund_data["histories"].values():
                add(history)
        if portfolio_data := root.get("portfolios"):
            add(portfolio_data["index"])
            for history in portfolio_data["histories"].values():
                add(history)
            for quarter in portfolio_data["quarters"].values():
                add(quarter["key"])
        for shard in root["shards"].values():
            for entry in manifest(shard).values():
                for chunk in manifest(entry["history"]).values():
                    add(chunk)
                for journal in entry.get("corrections", {}).values():
                    add(journal)
    if active["current"] is None:
        raise ValueError("Archive has no active release")
    return reachable


def prune(store: Store, now: datetime) -> int:
    active = store.read(ACTIVE)
    if active is None:
        return 0
    reachable = release_objects(active[0], store.require)
    cutoff = now - timedelta(days=7)
    retired = (
        item["Key"]
        for item in store.objects()
        if item["LastModified"] < cutoff and item["Key"] not in reachable
    )
    count = 0
    for keys in batched(retired, 1000):
        store.delete(keys)
        count += len(keys)
    return count


def main(argv: Sequence[str] | None = None) -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_parser = commands.add_parser("collect")
    collect_parser.add_argument(
        "--warn-stale",
        action="store_true",
        help="warn about stale valuations without failing collection",
    )
    collect_parser.add_argument(
        "--warn-partial",
        action="store_true",
        help="warn about missed share classes with archived NAVs when every provider returns quotes",
    )
    collect_parser.add_argument(
        "--distinguish-provider-outages",
        action="store_true",
        help="exit with status 75 when any provider returns no NAVs",
    )
    commands.add_parser("collect-fund-data")
    commands.add_parser("collect-portfolios")
    recovery_parser = commands.add_parser("recover-navs")
    recovery_parser.add_argument("--historical", action="store_true")
    commands.add_parser("prune")
    status_parser = commands.add_parser("status")
    status_parser.add_argument(
        "--recovery", action="store_true", help="show unresolved NAV windows"
    )
    import_parser = commands.add_parser("import")
    import_parser.add_argument("archive", type=Path)
    import_parser.add_argument(
        "--fill-missing", action="store_true", help="preserve any existing NAV by date"
    )
    commands.add_parser("verify").add_argument("archive", type=Path)
    for command in ("backup", "restore"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--s3-bucket", required=True)
        subparser.add_argument("--s3-region", required=True)
        if command == "restore":
            subparser.add_argument("--target-bucket", required=True)
            subparser.add_argument("--version-id")
            subparser.add_argument("key")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(max_pool_connections=PARALLELISM),
    )
    store = Store(client, os.environ.get("R2_BUCKET", "fondarkivet-nav"))
    match args.command:
        case "status":
            release = Release.load(store)
            if release.key is None:
                parser.exit(1, "No active archive release\n")
            if args.recovery:
                key = release.manifest.get("nav_recovery")
                print(store.require(key).decode().rstrip() if key else "[]")
        case "verify":
            verify(store, args.archive)
        case "import":
            publish(
                store,
                lambda: import_batches(args.archive),
                fill_missing=args.fill_missing,
            )
        case "prune":
            LOG.info("Removed %d unreachable objects", prune(store, datetime.now(UTC)))
        case "backup":
            from .backup import backup

            backup(
                store, boto3.client("s3", region_name=args.s3_region), args.s3_bucket
            )
        case "restore":
            from .backup import restore

            restore(
                Store(client, args.target_bucket),
                boto3.client("s3", region_name=args.s3_region),
                args.s3_bucket,
                args.key,
                args.version_id,
            )
        case "collect-fund-data":
            day = today()
            publish_fund_data(store, collect_fund_data(day), day)
        case "collect-portfolios":
            publish_portfolios(store)
        case "recover-navs":
            publish(
                store,
                lambda: (),
                fill_missing=True,
                recovery="historical" if args.historical else "daily",
            )
        case "collect":
            collection = fetch_quotes(retry_misses=True)
            status = publish(
                store,
                lambda: (
                    (
                        isin,
                        {"name": name, "source_url": row["source_url"]},
                        {row["date"]: row},
                    )
                    for isin, (name, row) in collection.quotes.items()
                ),
                collection=collection,
            )
            stale = [row["isin"] for row in status["share_classes"] if row["stale"]]
            summary = (
                f"NAV collection: {len(collection.quotes)} succeeded, "
                f"{len(collection.failures)} failed, {len(stale)} stale"
            )
            LOG.info(summary)
            failed = [
                f"{isin} ({provider})"
                for isin, provider in sorted(collection.failures.items())
            ]
            failed_detail = f"Failed: {', '.join(failed) or 'none'}"
            stale_detail = f"Stale: {', '.join(stale) or 'none'}"
            available = {
                row["isin"]
                for row in status["share_classes"]
                if row["latest_date"] is not None
            }
            missing = collection.failures.keys() - available
            failure_details = []
            if collection.failed_providers:
                providers = ", ".join(sorted(collection.failed_providers))
                failure_details.append(f"Providers with no NAVs collected: {providers}")
            if missing:
                failure_details.append(
                    f"Missing archived NAVs: {', '.join(sorted(missing))}"
                )
            warn_partial = (
                args.warn_partial
                and bool(collection.failures)
                and bool(collection.quotes)
                and not failure_details
            )
            LOG.log(logging.WARNING if warn_partial else logging.INFO, failed_detail)
            LOG.log(logging.WARNING if stale else logging.INFO, stale_detail)
            for detail in failure_details:
                LOG.error(detail)
            if path := os.getenv("GITHUB_STEP_SUMMARY"):
                details = (summary, failed_detail, stale_detail, *failure_details)
                with Path(path).open("a", encoding="utf-8") as handle:
                    handle.write("\n".join(f"- {line}" for line in details) + "\n")
                if stale and args.warn_stale:
                    print(f"::warning title=Stale NAVs::{stale_detail}")
                if warn_partial:
                    print(f"::warning title=Missed NAVs::{failed_detail}")
            if collection.failed_providers and args.distinguish_provider_outages:
                parser.exit(75)
            if (collection.failures and not warn_partial) or (
                stale and not args.warn_stale
            ):
                parser.exit(1)
