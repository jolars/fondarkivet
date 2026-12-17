import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import BadZipFile, ZipFile

import boto3
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber

from fondarkivet import nav_recovery, portfolios, ppm
from fondarkivet.backup import backup, checksum, restore, restore_bundle, write_bundle
from fondarkivet.collector import Collection
from fondarkivet.fund_data import observation
from fondarkivet.funds import Fund
from fondarkivet.r2 import (
    ACTIVE,
    Conflict,
    Release,
    Store,
    csv_bytes,
    import_batches,
    json_bytes,
    main,
    prune,
    publish,
    publish_fund_data,
    publish_portfolios,
    read_rows,
    release_objects,
    verify,
)

ISIN = "SE0001184961"
OTHER = "SE0004297927"
SOURCE = "https://example.org/fund"
FUND = {"name": "Example fund", "source_url": SOURCE}


def row(isin, day, nav="101.50"):
    return {
        "isin": isin,
        "date": day,
        "nav": nav,
        "currency": "SEK",
        "source_url": SOURCE,
    }


class MemoryStore:
    def __init__(self):
        self.data = {}
        self.versions = {}
        self.now = datetime.now(UTC)
        self.before_commit = None

    def read(self, key):
        if key in self.data:
            return self.data[key][0], self.versions[key]

    def require(self, key):
        return self.data[key][0]

    def put(self, key, content, etag=None):
        if key == ACTIVE and self.before_commit:
            before_commit, self.before_commit = self.before_commit, None
            before_commit()
        if self.versions.get(key) != etag:
            raise Conflict(key)
        self.data[key] = content, self.now
        self.versions[key] = content.hex()

    def objects(self):
        return [
            {"Key": key, "LastModified": timestamp}
            for key, (_, timestamp) in self.data.items()
            if key != ACTIVE
        ]

    def delete(self, keys):
        for key in keys:
            del self.data[key]
            del self.versions[key]


class R2ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()

    def publish(self, *batches):
        publish(
            self.store,
            lambda: (
                (isin, FUND, {item["date"]: item for item in rows})
                for isin, *rows in batches
            ),
        )

    def release(self):
        return Release.load(self.store)

    def entry(self, isin=ISIN):
        return self.release().shards[isin[-2:]][isin]

    def test_publishes_shared_quarterly_portfolio_and_keeps_its_objects(self):
        self.publish((ISIN, row(ISIN, "2025-01-02")), (OTHER, row(OTHER, "2025-01-02")))

        def report(assets):
            return f"""<Report xmlns="urn:fi">
              <Rapportinformation><Kvartalsslut>2024-12-31</Kvartalsslut></Rapportinformation>
              <Fondinformation>
                <Fond_institutnummer>12345</Fond_institutnummer>
                <Fond_ISIN-kod>{ISIN}</Fond_ISIN-kod>
                <Fond_namn>Example fund</Fond_namn>
                <Fondförmögenhet>{assets}</Fondförmögenhet>
                <Förvaltningsavgift><Andelsklass_namn>Example fund B SEK</Andelsklass_namn></Förvaltningsavgift>
                <FinansiellaInstrument><FinansielltInstrument>
                  <Instrumentnamn>Example holding</Instrumentnamn>
                  <Andel_av_fondförmögenhet_instrument>6.25</Andel_av_fondförmögenhet_instrument>
                </FinansielltInstrument></FinansiellaInstrument>
              </Fondinformation>
            </Report>"""

        raw = BytesIO()
        with ZipFile(raw, "w") as archive:
            archive.writestr("Fund_2025-03-01 12.00.xml", report(2000))
            archive.writestr("Fund_2025-02-01 12.00.xml", report(1000))

        with (
            patch.object(
                portfolios, "quarter_sources", return_value={"2024Q4": SOURCE}
            ),
            patch.object(
                portfolios, "download_quarter", return_value=raw.getvalue()
            ) as download,
            patch.object(
                portfolios,
                "registry",
                return_value={
                    "provider": [
                        Fund(ISIN, "Example fund A SEK"),
                        Fund(OTHER, "Example fund (B SEK)"),
                    ]
                },
            ),
        ):
            publish_portfolios(self.store)
            published = self.release()
            publish_portfolios(self.store)
        download.assert_called_once_with(SOURCE)
        self.assertEqual(self.release().key, published.key)
        manifest = published.manifest["portfolios"]
        self.assertEqual(
            json.loads(self.store.require(manifest["index"])),
            {ISIN: "12345", OTHER: "12345"},
        )
        history_key = manifest["histories"]["12345"]
        history = json.loads(self.store.require(history_key))
        (observation,) = history["observations"]
        self.assertEqual(observation["assets_sek"], 2000)
        self.assertEqual(observation["holdings"][0]["weight_pct"], 6.25)
        reachable = release_objects(self.store.require(ACTIVE), self.store.require)
        self.assertTrue(
            {manifest["index"], history_key, manifest["quarters"]["2024Q4"]["key"]}
            <= reachable
        )

    def test_retries_are_noops_and_backfills_preserve_latest_and_missing_funds(self):
        older = row(ISIN, "1999-12-31", "5.12345678")
        recent = row(ISIN, "2025-01-01")
        other = row(OTHER, "2025-01-02")
        self.publish((ISIN, recent, older), (OTHER, other))
        old_entry = self.entry(OTHER)
        before = self.store.data.copy()
        self.publish((ISIN, recent, older))
        self.assertEqual(self.store.data, before)

        corrected = older | {"nav": "5.12345679"}

        old_chunks = json.loads(self.store.require(self.entry()["history"]))
        self.publish((ISIN, corrected))
        entry = self.entry()
        chunks = json.loads(self.store.require(entry["history"]))
        self.assertEqual(chunks["2025"], old_chunks["2025"])
        self.assertEqual(
            read_rows(self.store.require(chunks["1999"])), {older["date"]: corrected}
        )
        self.assertEqual(entry["latest"], recent)
        self.assertEqual(self.entry(OTHER), old_entry)
        amended = recent | {"nav": "102.5000"}
        self.publish((ISIN, amended))
        self.assertEqual(self.entry()["latest"], amended)

    def test_failed_upload_leaves_the_active_release_unchanged(self):
        original = row(ISIN, "2025-01-01")
        self.publish((ISIN, original))
        before = self.release().key

        def fail_commit():
            raise OSError("simulated upload failure")

        self.store.before_commit = fail_commit
        with self.assertRaises(OSError):
            self.publish((ISIN, row(ISIN, "2025-01-02")))
        self.assertEqual(self.release().key, before)
        self.assertEqual(self.entry()["latest"], original)

    def test_fill_missing_preserves_existing_quotes_after_concurrent_collection(self):
        recent = row(ISIN, "2025-01-03")
        collected = row(ISIN, "2025-01-02")
        historical = row(ISIN, "2025-01-01", "100")
        self.publish((ISIN, recent))
        self.store.before_commit = lambda: self.publish((ISIN, collected))
        incoming = {
            historical["date"]: historical,
            collected["date"]: collected | {"nav": "90"},
            recent["date"]: recent | {"nav": "90"},
        }
        publish(self.store, lambda: [(ISIN, FUND, incoming)], fill_missing=True)
        entry = self.entry()
        chunks = json.loads(self.store.require(entry["history"]))
        self.assertEqual(entry["latest"], recent)
        self.assertEqual(
            read_rows(self.store.require(chunks["2025"])),
            {record["date"]: record for record in (historical, collected, recent)},
        )

    def test_conflicting_publish_rebases_the_batch(self):
        self.publish((ISIN, row(ISIN, "2025-01-01")))
        other = row(OTHER, "2025-01-02")
        self.store.before_commit = lambda: self.publish((OTHER, other))
        recent = row(ISIN, "2025-01-03")
        self.publish((ISIN, recent))
        self.assertEqual(self.entry()["latest"], recent)
        self.assertEqual(self.entry(OTHER)["latest"], other)

    def test_imports_legacy_rows_and_verifies_exact_values(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)
            past = row(ISIN, "1988-08-08", "5.5000")
            recent = row(ISIN, "2025-01-02")
            other = row(OTHER, "2025-01-01")
            (archive / f"{ISIN}.csv").write_bytes(csv_bytes([recent, past]))
            (archive / f"{OTHER}.csv").write_bytes(csv_bytes([other]))
            (archive / "funds.json").write_bytes(json_bytes({ISIN: FUND}))
            publish(self.store, lambda: import_batches(archive))
            verify(self.store, archive)
            self.assertEqual(self.entry(OTHER)["fund"]["name"], OTHER)
            (archive / f"{ISIN}.csv").write_bytes(csv_bytes([recent]))
            with self.assertRaisesRegex(ValueError, "observations differ"):
                verify(self.store, archive)

    def test_collection_backfills_names_and_csv_import_preserves_them(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)
            observation = row(ISIN, "2025-01-01")
            (archive / f"{ISIN}.csv").write_bytes(csv_bytes([observation]))
            publish(self.store, lambda: import_batches(archive))
            seeded = self.entry()
            self.assertEqual(seeded["fund"]["name"], ISIN)

            self.publish((ISIN, observation))
            named = self.entry()
            self.assertEqual(named["fund"], FUND)
            self.assertEqual(named["history"], seeded["history"])

            publish(self.store, lambda: import_batches(archive))
            self.assertEqual(self.entry(), named)

    def test_prune_keeps_both_releases_and_recent_orphans(self):
        self.store.now -= timedelta(days=10)
        self.publish((ISIN, row(ISIN, "1980-01-02")))
        first = self.release().key
        shared = self.entry()["history"]
        self.publish((OTHER, row(OTHER, "2025-01-01")))
        previous = self.release().key
        self.publish((OTHER, row(OTHER, "2025-01-02")))
        active = self.release().key
        self.store.now += timedelta(days=10)
        self.store.put("objects/recent-orphan", b"orphan")
        self.assertGreater(prune(self.store, self.store.now), 0)
        self.assertIsNone(self.store.read(first))
        for key in (active, previous, shared, "objects/recent-orphan"):
            self.assertIsNotNone(self.store.read(key))

    def test_fund_data_retries_and_preserves_both_releases(self):
        def metadata(value, day):
            fee = observation("management_fee", value, SOURCE, day)
            return {ISIN: {"fields": {"management_fee": [fee]}, "events": []}}

        self.store.now -= timedelta(days=10)
        self.publish((ISIN, row(ISIN, "2026-01-01")))
        self.store.before_commit = lambda: self.publish(
            (OTHER, row(OTHER, "2026-01-02"))
        )
        publish_fund_data(self.store, metadata("0.4", "2026-01-02"), "2026-01-02")
        first = self.release().manifest
        self.assertEqual(self.entry(OTHER)["latest"]["date"], "2026-01-02")
        before = self.store.data.copy()
        publish_fund_data(self.store, metadata("0.40", "2026-01-03"), "2026-01-03")
        self.assertEqual(self.store.data, before)

        self.publish((ISIN, row(ISIN, "2026-01-04")))
        self.assertEqual(self.release().manifest["fund_data"], first["fund_data"])
        publish_fund_data(self.store, metadata("0.3", "2026-01-04"), "2026-01-04")
        latest = self.release().manifest["fund_data"]
        self.store.now += timedelta(days=10)
        prune(self.store, self.store.now)
        for manifest in (latest, first["fund_data"]):
            self.assertIsNotNone(self.store.read(manifest["latest"]))
            self.assertIsNotNone(self.store.read(manifest["histories"][ISIN]))

    def test_future_fee_promotes_even_without_new_observations(self):
        self.publish((ISIN, row(ISIN, "2026-01-01")))
        fee = observation(
            "management_fee", "0.3", SOURCE, "2026-01-01", effective_on="2026-02-01"
        )
        incoming = {ISIN: {"fields": {"management_fee": [fee]}, "events": []}}
        publish_fund_data(self.store, incoming, "2026-01-01")
        before = self.release().manifest["fund_data"]
        self.assertIsNone(
            json.loads(self.store.require(before["latest"]))[0]["fields"][
                "management_fee"
            ]
        )
        publish_fund_data(self.store, {}, "2026-02-01")
        after = self.release().manifest["fund_data"]
        self.assertEqual(before["histories"], after["histories"])
        self.assertEqual(
            json.loads(self.store.require(after["latest"]))[0]["fields"][
                "management_fee"
            ],
            fee,
        )

    def test_status_and_corrections_follow_the_committed_release(self):
        first = datetime(2026, 11, 28, 4, tzinfo=UTC)
        quotes = {
            ISIN: (FUND["name"], row(ISIN, "2026-10-30")),
            OTHER: (FUND["name"], row(OTHER, "2026-11-17")),
        }
        funds = {
            ISIN: Fund(ISIN, FUND["name"], stale_after_days=45),
            OTHER: Fund(OTHER, FUND["name"]),
        }

        def collect(report):
            return publish(
                self.store,
                lambda: (
                    (isin, FUND, {quote["date"]: quote})
                    for isin, (_, quote) in report.quotes.items()
                ),
                collection=report,
            )

        initial = collect(Collection(first, funds, quotes, {}))
        self.assertEqual(
            [entry["stale"] for entry in initial["share_classes"]], [False, True]
        )
        next_day = first + timedelta(days=1)
        later = Collection(next_day, funds, {ISIN: quotes[ISIN]}, {OTHER: "issuer"})
        status = collect(later)
        repeated, failed = status["share_classes"]
        self.assertEqual(repeated["last_collected_at"], next_day.isoformat())
        self.assertEqual(failed["last_collected_at"], first.isoformat())
        self.assertEqual(failed["last_attempt"], "failed")
        self.assertEqual(failed["latest_date"], "2026-11-17")
        self.assertEqual(collect(Collection(first, funds, quotes, {})), status)

        revised = row(ISIN, "2026-10-30", "101.51")
        self.publish((ISIN, revised))
        key = self.release().key
        self.publish((ISIN, revised))
        self.assertEqual(self.release().key, key)
        audit = self.entry()["corrections"]["2026"]
        changes = self.store.require(audit).splitlines()
        self.assertEqual(len(changes), 1)
        record = json.loads(changes[0])
        self.assertEqual(record["previous"], quotes[ISIN][1])
        self.assertEqual(record["replacement"], revised)

        later = Collection(
            next_day + timedelta(days=1), {ISIN: funds[ISIN]}, {}, {ISIN: "issuer"}
        )
        archived = collect(later)["share_classes"][1]
        self.assertEqual(archived["tracking_status"], "archived")
        self.assertIsNone(archived["stale"])
        status_key = self.release().manifest["nav_status"]
        prune(self.store, self.store.now + timedelta(days=30))
        self.assertIn(audit, self.store.data)
        self.assertIn(status_key, self.store.data)

    def test_collection_can_warn_about_stale_quotes_and_still_fail_on_fetch_errors(
        self,
    ):
        day = datetime(2026, 12, 1, 4, tzinfo=UTC)
        quotes = {ISIN: (FUND["name"], row(ISIN, "2026-11-06"))}
        funds = {ISIN: Fund(ISIN, FUND["name"])}
        with tempfile.TemporaryDirectory() as directory:
            summary_path = Path(directory) / "summary.md"
            env = {
                "CLOUDFLARE_ACCOUNT_ID": "test",
                "R2_ACCESS_KEY_ID": "test",
                "R2_SECRET_ACCESS_KEY": "test",
                "GITHUB_STEP_SUMMARY": str(summary_path),
            }
            output = StringIO()
            with (
                patch.dict(os.environ, env),
                patch("fondarkivet.r2.boto3.client"),
                patch("fondarkivet.r2.Store", return_value=self.store),
                patch("fondarkivet.r2.fetch_quotes") as fetch,
                redirect_stdout(output),
            ):
                fetch.return_value = Collection(day, funds, quotes, {})
                with self.assertRaises(SystemExit) as strict:
                    main(["collect"])
                self.assertEqual(strict.exception.code, 1)

                fetch.return_value = Collection(
                    day + timedelta(days=1), funds, quotes, {}
                )
                main(["collect", "--warn-stale"])
                status = json.loads(
                    self.store.require(self.release().manifest["nav_status"])
                )
                self.assertTrue(status["share_classes"][0]["stale"])
                self.assertIn(
                    f"::warning title=Stale NAVs::Stale: {ISIN}", output.getvalue()
                )

                fetch.return_value = Collection(
                    day + timedelta(days=2), funds, {}, {ISIN: "issuer"}
                )
                with self.assertRaises(SystemExit) as failed:
                    main(["collect", "--warn-stale"])
                self.assertEqual(failed.exception.code, 1)

            self.assertIn(f"Failed: {ISIN} (issuer)", summary_path.read_text())

    def test_partial_collection_warns_when_archived_navs_cover_misses(self):
        day = datetime(2026, 12, 4, 4, tzinfo=UTC)
        new_isin = "NO0013741975"
        previous = row(OTHER, "2026-11-26")
        self.publish((OTHER, previous))
        funds = {isin: Fund(isin, FUND["name"]) for isin in (ISIN, OTHER)}
        quotes = {ISIN: (FUND["name"], row(ISIN, "2026-12-03"))}
        command = ["collect", "--warn-stale", "--warn-partial"]
        with tempfile.TemporaryDirectory() as directory:
            summary_path = Path(directory) / "summary.md"
            env = {
                "CLOUDFLARE_ACCOUNT_ID": "test",
                "R2_ACCESS_KEY_ID": "test",
                "R2_SECRET_ACCESS_KEY": "test",
                "GITHUB_STEP_SUMMARY": str(summary_path),
            }
            output = StringIO()
            with (
                patch.dict(os.environ, env),
                patch("fondarkivet.r2.boto3.client"),
                patch("fondarkivet.r2.Store", return_value=self.store),
                patch("fondarkivet.r2.fetch_quotes") as fetch,
                redirect_stdout(output),
            ):
                fetch.return_value = Collection(day, funds, quotes, {OTHER: "dnb"})
                main(command)
                self.assertEqual(self.entry(OTHER)["latest"], previous)
                self.assertEqual(self.entry()["latest"], quotes[ISIN][1])
                status = json.loads(
                    self.store.require(self.release().manifest["nav_status"])
                )
                missed = next(
                    row for row in status["share_classes"] if row["isin"] == OTHER
                )
                self.assertEqual(missed["last_attempt"], "failed")
                self.assertTrue(missed["stale"])
                self.assertIn(
                    f"::warning title=Missed NAVs::Failed: {OTHER} (dnb)",
                    output.getvalue(),
                )

                fetch.return_value = Collection(
                    day + timedelta(days=1), funds, quotes, {OTHER: "dnb"}, {"dnb"}
                )
                with self.assertRaises(SystemExit) as outage:
                    main(command)
                self.assertEqual(outage.exception.code, 1)

                fetch.return_value = Collection(
                    day + timedelta(days=2),
                    funds | {new_isin: Fund(new_isin, FUND["name"])},
                    quotes,
                    {new_isin: "dnb"},
                )
                with self.assertRaises(SystemExit) as missing:
                    main(command)
                self.assertEqual(missing.exception.code, 1)

            summary = summary_path.read_text()
            self.assertIn("Providers with no NAVs collected: dnb", summary)
            self.assertIn(f"Missing archived NAVs: {new_isin}", summary)

    def test_invalid_import_does_not_publish(self):
        self.publish((ISIN, row(ISIN, "2026-11-25")))
        key = self.release().key
        quote = row(ISIN, "2026-11-26")
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)
            csv = archive / f"{ISIN}.csv"
            for rows, message in (
                ([quote, quote], "Duplicate NAV date"),
                ([quote | {"currency": "eur"}], "Invalid observation"),
                ([quote | {"currency": "EUR"}], "Inconsistent NAV currency"),
            ):
                with self.subTest(message=message):
                    csv.write_bytes(csv_bytes(rows))
                    with self.assertRaisesRegex(ValueError, message):
                        publish(self.store, lambda: import_batches(archive))
                    self.assertEqual(self.release().key, key)

    def test_publish_keeps_the_native_currency_in_catalog_and_history(self):
        euro = row(OTHER, "2026-11-25") | {"currency": "EUR"}
        self.publish((ISIN, row(ISIN, "2026-11-25")), (OTHER, euro))
        release = self.release()
        entry = release.shards[OTHER[-2:]][OTHER]
        self.assertEqual(entry["latest"], euro)
        history = json.loads(self.store.require(entry["history"]))
        self.assertIn(b",EUR,", self.store.require(history["2026"]))
        catalog = json.loads(self.store.require(release.manifest["catalog"]))
        self.assertEqual(
            {fund["isin"]: fund["currency"] for fund in catalog},
            {ISIN: "SEK", OTHER: "EUR"},
        )

    def test_nav_recovery_survives_repeat_quotes_and_backfills_from_ppm(self):
        day = datetime(2026, 9, 21, 4, tzinfo=UTC)
        first = row(ISIN, "2026-09-18")
        latest = row(ISIN, "2026-09-23", "102.50")
        funds = {ISIN: Fund(ISIN, FUND["name"])}
        number = "123456"
        workbook = f"{ppm.ORIGIN}/2026.xlsx"

        def collect(days_later, quote=None):
            batch = [(ISIN, FUND, {quote["date"]: quote})] if quote else []
            collection = Collection(
                day + timedelta(days=days_later),
                funds,
                {ISIN: (FUND["name"], quote)} if quote else {},
                {} if quote else {ISIN: "issuer"},
            )
            publish(self.store, lambda: batch, collection=collection)

        def pending():
            return json.loads(
                self.store.require(self.release().manifest["nav_recovery"])
            )

        collect(0, first)
        collect(1)
        collect(2, first)
        self.assertIsNone(pending()[0]["before"])
        collect(3, latest)
        self.assertEqual(pending()[0]["before"], latest["date"])
        key = self.release().manifest["nav_recovery"]
        self.assertIn(
            key, release_objects(self.store.require(ACTIVE), self.store.require)
        )
        target = MemoryStore()
        bundle = BytesIO()
        write_bundle(self.store, bundle, self.store.require(ACTIVE))
        bundle.seek(0)
        restore_bundle(target, bundle)
        self.assertEqual(target.require(key), self.store.require(key))

        with (
            patch.object(ppm, "files", return_value=(SOURCE, {2026: workbook})),
            patch.object(
                ppm,
                "fund_list",
                return_value=[{"fund_number": number, "isin": ISIN, "currency": "SEK"}],
            ),
            patch.object(ppm, "daily_prices") as daily,
            patch.object(ppm, "historical_series") as historical,
        ):
            daily.return_value = {(number, "2026-09-21"): Decimal("101.75")}
            publish(self.store, lambda: (), fill_missing=True, recovery="daily")
            unmatched = json.loads(self.store.require(self.entry()["history"]))
            self.assertNotIn(
                "2026-09-21", read_rows(self.store.require(unmatched["2026"]))
            )
            daily.return_value = {(number, latest["date"]): Decimal(latest["nav"])}
            publish(self.store, lambda: (), fill_missing=True, recovery="daily")
            self.assertIsNotNone(pending()[0]["last_checked_at"])

            historical_prices = {
                (number, first["date"]): Decimal(first["nav"]),
                (number, "2026-09-21"): Decimal("101.75"),
                (number, "2026-09-22"): Decimal("101.88"),
                (number, latest["date"]): Decimal(latest["nav"]),
            }
            historical.return_value = historical_prices, {(number, "2026-09-20")}
            publish(self.store, lambda: (), fill_missing=True, recovery="historical")
            self.assertEqual(len(pending()), 1)

            historical.return_value = historical_prices, set()
            publish(self.store, lambda: (), fill_missing=True, recovery="historical")
            self.assertEqual(pending(), [])
            release_key = self.release().key
            publish(self.store, lambda: (), fill_missing=True, recovery="historical")
            self.assertEqual(self.release().key, release_key)

        chunks = json.loads(self.store.require(self.entry()["history"]))
        rows = read_rows(self.store.require(chunks["2026"]))
        self.assertEqual(
            list(rows), ["2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23"]
        )
        self.assertEqual(rows["2026-09-21"]["source_url"], ppm.DAILY_PRICES)
        self.assertEqual(rows["2026-09-22"]["source_url"], workbook)
        self.assertEqual(self.entry()["latest"], latest)
        manifest = self.release().manifest
        self.assertEqual(
            read_rows(self.store.require(manifest["latest"])), {latest["date"]: latest}
        )
        catalog = json.loads(self.store.require(manifest["catalog"]))
        self.assertEqual(
            [(fund["isin"], fund["latest_date"]) for fund in catalog],
            [(ISIN, latest["date"])],
        )

    def test_skipped_refresh_creates_a_recovery_window_on_next_publication(self):
        funds = {ISIN: Fund(ISIN, FUND["name"])}
        for day in (18, 22):
            quote = row(ISIN, f"2026-09-{day}")
            collection = Collection(
                datetime(2026, 9, day, 4, tzinfo=UTC),
                funds,
                {ISIN: (FUND["name"], quote)},
                {},
            )
            publish(
                self.store,
                lambda quote=quote: [(ISIN, FUND, {quote["date"]: quote})],
                collection=collection,
            )
        key = self.release().manifest["nav_recovery"]
        [window] = json.loads(self.store.require(key))
        self.assertEqual(
            (window["after"], window["before"]), ("2026-09-18", "2026-09-22")
        )

    def test_workbook_cannot_corroborate_a_conflicting_daily_series(self):
        number = "123456"
        window = {"isin": ISIN, "after": "2026-09-18", "before": "2026-09-24"}
        workbook = f"{ppm.ORIGIN}/2026.xlsx"
        rows, _ = nav_recovery.observations(
            [window],
            {ISIN: FUND["name"]},
            {number: ISIN},
            {ISIN: {"2026-09-18": Decimal(100), "2026-09-24": Decimal(102)}},
            {
                (number, "2026-09-18"): (Decimal(99), ppm.DAILY_PRICES),
                (number, "2026-09-21"): (Decimal(101), ppm.DAILY_PRICES),
            },
            {
                (number, "2026-09-18"): (Decimal(100), workbook),
                (number, "2026-09-22"): (Decimal(102), workbook),
                (number, "2026-09-24"): (Decimal(102), workbook),
            },
            datetime(2026, 9, 25, tzinfo=UTC),
            rejected=set(),
            completed_years={2026},
            archived_dates={},
        )
        self.assertEqual(set(rows[ISIN]), {"2026-09-22"})

    def test_recovery_bounds_a_retired_share_class(self):
        window = {"isin": ISIN, "after": "2026-09-18", "before": None}
        collection = Collection(datetime(2026, 9, 23, 4, tzinfo=UTC), {}, {}, {})
        [retired] = nav_recovery.track_misses(
            [window],
            {},
            {"share_classes": [{"isin": ISIN, "tracking_status": "archived"}]},
            collection,
        )
        self.assertEqual(retired["before"], "2026-09-23")
        daily = {
            ("123456", day): (Decimal(100), ppm.DAILY_PRICES)
            for day in ("2026-09-18", "2026-09-22", "2026-09-24")
        }
        rows, _ = nav_recovery.observations(
            [retired],
            {ISIN: FUND["name"]},
            {"123456": ISIN},
            {ISIN: {"2026-09-18": Decimal(100)}},
            daily,
            {},
            datetime(2026, 9, 25, tzinfo=UTC),
            rejected=set(),
            completed_years=set(),
            archived_dates={},
        )
        self.assertEqual(set(rows[ISIN]), {"2026-09-22"})

    def test_recovery_caches_a_first_nav_and_isolates_failed_workbooks(self):
        number = "123456"
        funds = {ISIN: Fund(ISIN, FUND["name"])}
        self.publish((OTHER, row(OTHER, "2026-01-02")))
        publish(
            self.store,
            lambda: (),
            collection=Collection(
                datetime(2026, 1, 4, 4, tzinfo=UTC),
                funds,
                {},
                {ISIN: "issuer"},
            ),
        )
        with (
            patch.object(
                ppm,
                "files",
                return_value=(SOURCE, {2025: "2025.xlsx", 2026: "2026.xlsx"}),
            ),
            patch.object(
                ppm,
                "fund_list",
                return_value=[{"fund_number": number, "isin": ISIN, "currency": "SEK"}],
            ),
            patch.object(ppm, "daily_prices") as daily,
            patch.object(ppm, "historical_series") as historical,
        ):
            daily.return_value = {(number, "2026-01-02"): Decimal(100)}
            publish(self.store, lambda: (), fill_missing=True, recovery="daily")
            latest = row(ISIN, "2026-01-05")
            publish(
                self.store,
                lambda: [(ISIN, FUND, {latest["date"]: latest})],
                collection=Collection(
                    datetime(2026, 1, 6, 4, tzinfo=UTC),
                    funds,
                    {ISIN: (FUND["name"], latest)},
                    {},
                ),
            )
            daily.return_value = {(number, latest["date"]): Decimal(latest["nav"])}
            publish(self.store, lambda: (), fill_missing=True, recovery="daily")
            chunks = json.loads(self.store.require(self.entry()["history"]))
            self.assertEqual(
                read_rows(self.store.require(chunks["2026"]))["2026-01-02"][
                    "source_url"
                ],
                ppm.DAILY_PRICES,
            )

            prices = {
                (number, "2026-01-02"): Decimal(100),
                (number, "2026-01-03"): Decimal(101),
                (number, latest["date"]): Decimal(latest["nav"]),
            }
            historical.side_effect = [BadZipFile("corrupt workbook"), (prices, set())]
            publish(self.store, lambda: (), fill_missing=True, recovery="historical")
            chunks = json.loads(self.store.require(self.entry()["history"]))
            self.assertIn("2026-01-03", read_rows(self.store.require(chunks["2026"])))
            self.assertTrue(
                json.loads(self.store.require(self.release().manifest["nav_recovery"]))
            )

            historical.side_effect = [({}, set()), (prices, set())]
            publish(self.store, lambda: (), fill_missing=True, recovery="historical")
            self.assertEqual(
                json.loads(self.store.require(self.release().manifest["nav_recovery"])),
                [],
            )

    def test_backup_and_restore_round_trip_with_retry(self):
        self.publish((ISIN, row(ISIN, "2026-11-25")))
        self.publish((ISIN, row(ISIN, "2026-11-25", "102.50")))
        publish_fund_data(
            self.store,
            {
                ISIN: {
                    "fields": {
                        "management_fee": [
                            observation("management_fee", "0.4", SOURCE, "2026-11-26")
                        ]
                    },
                    "events": [],
                }
            },
            "2026-11-26",
        )
        s3 = Mock()
        saved = {}

        def put_object(**request):
            self.assertEqual(request["IfNoneMatch"], "*")
            self.assertEqual(request["ChecksumAlgorithm"], "SHA256")
            key = request["Key"]
            if key in saved:
                raise ClientError(
                    {"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject"
                )
            content = request["Body"].read()
            digest = checksum(BytesIO(content))
            self.assertEqual(request["ChecksumSHA256"], digest)
            saved[key] = content, digest
            return {"ChecksumSHA256": digest, "VersionId": "version"}

        s3.put_object.side_effect = put_object
        s3.head_object.side_effect = lambda **request: {
            "ChecksumSHA256": saved[request["Key"]][1],
            "VersionId": "version",
        }
        now = datetime(2026, 11, 27, 4, tzinfo=UTC)
        backup(self.store, s3, "s3-backups", now)
        backup(self.store, s3, "s3-backups", now)
        self.assertEqual(
            set(saved),
            {
                f"daily/2026-11-27/{self.release().key.split('/')[1]}.tar.gz",
                "monthly/2026-11.tar.gz",
            },
        )
        request = s3.put_object.call_args.kwargs
        self.assertEqual(
            request["ObjectLockRetainUntilDate"], now + timedelta(days=366)
        )

        content, digest = saved["monthly/2026-11.tar.gz"]
        s3.get_object.return_value = {
            "Body": StreamingBody(BytesIO(content), len(content)),
            "ChecksumSHA256": digest,
        }
        target = MemoryStore()
        pointer = self.store.require(ACTIVE)
        keys = sorted(release_objects(pointer, self.store.require))
        with (
            patch.object(target, "put", side_effect=[None, OSError("interrupted")]),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            restore_bundle(target, BytesIO(content))
        self.assertNotIn(ACTIVE, target.data)
        target.put(keys[0], self.store.require(keys[0]))
        restore(target, s3, "s3-backups", "monthly/2026-11.tar.gz", "version")
        self.assertEqual(s3.get_object.call_args.kwargs["VersionId"], "version")
        self.assertEqual(set(target.data), set(keys) | {ACTIVE})
        for key in target.data:
            self.assertEqual(target.require(key), self.store.require(key))

        empty = MemoryStore()
        with self.assertRaises(OSError):
            restore_bundle(empty, BytesIO(b"corrupt bundle"))
        self.assertFalse(empty.data)

        self.publish((ISIN, row(ISIN, "2026-11-28")))
        backup(self.store, s3, "s3-backups", now + timedelta(days=1))
        self.assertEqual(len(saved), 3)
        self.assertEqual(saved["monthly/2026-11.tar.gz"], (content, digest))

        del self.store.data[self.release().manifest["latest"]]
        with self.assertRaises(KeyError):
            write_bundle(self.store, BytesIO(), self.store.require(ACTIVE))

    def test_s3_adapter_uses_create_only_and_compare_and_swap(self):
        client = boto3.client(
            "s3",
            region_name="auto",
            endpoint_url="https://example.org",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        store = Store(client, "test-bucket")
        params = {"Bucket": "test-bucket", "Key": ACTIVE, "Body": b"{}"}
        with Stubber(client) as stub:
            stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
            stub.add_response("put_object", {}, params | {"IfNoneMatch": "*"})
            stub.add_client_error(
                "put_object",
                "PreconditionFailed",
                http_status_code=412,
                expected_params=params | {"IfMatch": '"old-etag"'},
            )
            self.assertIsNone(store.read(ACTIVE))
            store.put(ACTIVE, b"{}")
            with self.assertRaises(Conflict):
                store.put(ACTIVE, b"{}", '"old-etag"')
            stub.assert_no_pending_responses()
