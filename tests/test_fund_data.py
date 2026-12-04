import json
import tempfile
import unittest
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fondarkivet import fund_sources, ppm, ppm_backfill
from fondarkivet.fund_data import event_record, merge_history, observation, snapshot
from fondarkivet.fund_data_cli import build
from fondarkivet.fund_sources import _amf_values, _load_curated, _spiltan_values
from fondarkivet.funds import Fund

ISIN = "SE0004297927"
SOURCE = "https://example.org/fund"


def fee(value, observed_on, **dates):
    record = observation("management_fee", value, SOURCE, observed_on, **dates)
    return {"fields": {"management_fee": [record]}, "events": []}


class FundDataTest(unittest.TestCase):
    def test_ppm_historical_prices_require_native_sek_and_equal_buy_and_sell(self):
        source = (
            "FONDNUMMER\tDATUM\tVALUTAKURS_KÖP\tVALUTAKURS_SÄLJ\t"
            "FONDKURS_KÖP\tFONDKURS_SÄLJ\n"
            "123679\t2005-01-03\t1\t1\t100,5\t100,5\n"
            "123679\t2005-01-04\t1\t1\t100,5\t100,6\n"
            "123679\t2005-01-05\t1,1\t1,1\t100,5\t100,5\n"
            "123679\t2005-01-06\t1\t1\t100,5\t100,5\n"
            "123679\t2005-01-06\t1\t1\t100,6\t100,6\n"
        )
        with patch.object(ppm, "download", return_value=source.encode("latin-1")):
            prices, rejected = ppm.historical_series(f"{SOURCE}/prices.txt", {"123679"})
        self.assertEqual(prices, {("123679", "2005-01-03"): Decimal("100.5")})
        self.assertEqual(rejected, {("123679", f"2005-01-0{day}") for day in (4, 5, 6)})

    def test_local_backfill_does_not_confirm_ppm_prices_with_ppm_daily_rows(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ppm, "files", return_value=(SOURCE, {2025: SOURCE})),
            patch.object(
                ppm,
                "fund_list",
                return_value=[
                    {"fund_number": "123679", "isin": ISIN, "currency": "SEK"}
                ],
            ),
            patch.object(
                ppm,
                "historical_prices",
                return_value={
                    ("123679", "2025-01-03"): Decimal(99),
                    ("123679", "2025-01-04"): Decimal(100),
                },
            ),
            patch.object(ppm, "daily_prices", return_value={}),
        ):
            archive = Path(directory)
            (archive / f"{ISIN}.csv").write_text(
                "isin,date,nav,currency,source_url\n"
                f"{ISIN},2025-01-04,100,SEK,{ppm.DAILY_PRICES}\n"
                f"{ISIN},2025-01-05,101,SEK,{SOURCE}\n"
            )
            self.assertEqual(ppm_backfill.collect(archive, {2025}), {})

    def test_ppm_only_history_preserves_listings_and_fee_observations(self):
        listing = {
            "fund_number": "123679",
            "status": "active",
            "observed_on": "2025-01-01",
        }
        fee = listing | {"before_rebate": "1.4", "after_rebate": "0.26"}
        del fee["status"]
        first = {
            "fields": {},
            "events": [],
            "ppm": {"listings": [listing], "fees": [fee]},
        }
        history = merge_history(ISIN, None, first)
        self.assertEqual(merge_history(ISIN, history, first), history)
        ended = listing | {
            "status": "ended",
            "observed_on": "2025-02-02",
            "ended_on": "2025-02-01",
        }
        updated = fee | {"after_rebate": "0.25", "observed_on": "2025-01-15"}
        incoming = first | {"ppm": {"listings": [ended], "fees": [updated]}}
        history = merge_history(ISIN, history, incoming)
        self.assertEqual(history["ppm"], {"listings": [ended], "fees": [fee, updated]})
        self.assertEqual(
            snapshot({ISIN: history}, "2025-02-02")[0]["ppm"],
            {"listings": [ended], "fees": [updated]},
        )

    def test_handelsbanken_unbenchmarked_class_still_collects_fees(self):
        fund = Fund(ISIN, "Example", share_class="A1 SEK")
        sections = {
            "fund_facts": {
                "isin": ISIN,
                "shareClass": "A1 SEK",
                "fundCompany": "Handelsbanken Fonder AB",
                "universeCurrency": "SEK",
                "benchmarkIndex": "Not Benchmarked",
                "perfStartDateOfFund": "2018-12-14T00:00:00",
            },
            "fees": {
                "annualCostImpact": 1.07,
                "managementFee": 0.8,
                "otherCosts": 0,
                "transactionCosts": 0.27,
            },
        }
        with patch.object(fund_sources, "fetch_sections", return_value=sections):
            _, values = fund_sources._handelsbanken_fetch(fund)
        fields = {field: value for field, value, _ in values}
        self.assertEqual(fields["ongoing_charges"], 0.8)
        self.assertEqual(fields["transaction_costs"], 0.27)
        self.assertEqual(fields["inception_date"], "2018-12-14")
        self.assertIsNone(fields["benchmark"])

    def test_nordnet_reads_zero_ongoing_cost_and_skips_category_benchmark(self):
        fund = Fund(ISIN, "Example", slug="example")
        payload = {
            "instrument": {"isin": ISIN, "orderBook": {"currency": "SEK"}},
            "fees": {"ongoingCost": 0, "totalFee": 0.2, "maximumPerformanceFee": 10},
            "details": {
                "morningstarValues": {
                    "globalCategoryName": "Swedish Equity",
                    "benchmark": {"type": "Category", "name": "Equity"},
                    "risk": {"value": 4, "maxValue": 7},
                }
            },
            "dividend": {"distributionType": "ACCUMULATED"},
        }
        with patch.object(fund_sources.nordnet, "fetch_details", return_value=payload):
            _, values = fund_sources._nordnet_fetch(fund)
        fields = {field: value for field, value, _ in values if value is not None}
        self.assertEqual(
            fields,
            {
                "ongoing_charges": 0,
                "category": "Swedish Equity",
                "risk_indicator": 4,
                "distribution_policy": "accumulating",
            },
        )

    def test_plus_reads_annual_fee_and_benchmark_from_the_requested_page(self):
        fund = Fund(ISIN, "Example", slug="example", page_id=123)
        html = """
        <section>
          <div class="js-pageid">123</div>
          <div class="ingress">Denna indexfond följer ett index som heter SIXPRX.</div>
        </section>
        <div class="bottom-right"><p>Årlig avgift om 0,20%</p></div>
        """.encode()
        with patch.object(
            fund_sources, "open_url", side_effect=lambda *a, **kw: BytesIO(html)
        ):
            _, values = fund_sources._plus_fetch(fund)
            with self.assertRaisesRegex(ValueError, "Unexpected PLUSfonder page"):
                fund_sources._plus_fetch(
                    Fund(ISIN, "Example", slug="example", page_id=456)
                )
        self.assertEqual(
            [(field, str(value), scope) for field, value, scope in values],
            [
                ("ongoing_charges", "0.20", "share_class"),
                ("strategy", "index", "fund"),
                ("benchmark", "SIXPRX", "fund"),
            ],
        )

    def test_unchanged_missing_and_reverting_values(self):
        def check(data):
            nonlocal history
            history = merge_history(ISIN, history, data)

        history = None
        check(fee("0.40", "2026-01-01"))
        check(fee("0.4", "2026-02-01"))
        check({"fields": {}, "events": []})
        check(fee("0", "2026-03-01"))
        check(fee("0.4", "2026-04-01"))

        self.assertEqual(
            [entry["value"] for entry in history["fields"]["management_fee"]],
            ["0.4", "0", "0.4"],
        )
        zero = snapshot({ISIN: history}, "2026-03-31")[0]["fields"]
        self.assertEqual(zero["management_fee"]["value"], "0")
        self.assertIsNone(zero["transaction_costs"])

    def test_future_effective_change_and_an_older_observation(self):
        history = merge_history(ISIN, None, fee("0.4", "2026-01-01"))
        history = merge_history(
            ISIN, history, fee("0.3", "2026-06-01", effective_on="2026-07-01")
        )
        history = merge_history(
            ISIN, history, fee("0.5", "2026-10-01", period_end="2025-12-31")
        )
        histories = {ISIN: history}
        for day, expected in (
            ("2025-12-31", "0.5"),
            ("2026-06-30", "0.4"),
            ("2026-07-01", "0.3"),
            ("2026-10-01", "0.3"),
        ):
            self.assertEqual(
                snapshot(histories, day)[0]["fields"]["management_fee"]["value"],
                expected,
            )

    def test_equal_values_can_describe_distinct_reporting_periods(self):
        first = fee("0.4", "2025-03-01", period_end="2024-12-31")
        second = fee("0.4", "2026-03-01", period_end="2025-12-31")
        amended = fee("0.5", "2026-04-01", period_end="2025-12-31")
        history = None
        for data in (first, second, amended, first, second):
            history = merge_history(ISIN, history, data)
        timeline = history["fields"]["management_fee"]
        self.assertEqual(
            [record["value"] for record in timeline], ["0.4", "0.4", "0.5"]
        )
        self.assertEqual(
            snapshot({ISIN: history}, "2026-04-01")[0]["fields"]["management_fee"],
            timeline[-1],
        )

    def test_learning_effective_date_preserves_first_observation(self):
        history = merge_history(ISIN, None, fee("0.4", "2026-02-01"))
        history = merge_history(
            ISIN, history, fee("0.4", "2026-03-01", effective_on="2026-01-15")
        )
        self.assertEqual(
            history["fields"]["management_fee"],
            fee("0.4", "2026-02-01", effective_on="2026-01-15")["fields"][
                "management_fee"
            ],
        )

    def test_event_corrections_and_local_rebuild(self):
        event = event_record(
            {
                "id": "merger-1",
                "type": "merger",
                "effective_on": "2026-05-20",
                "successor_isin": "SE0001184961",
                "conversion_ratio": "1.25",
                "source_url": SOURCE,
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            archive, site = Path(directory) / "archive", Path(directory) / "site"
            build(
                archive, site, {ISIN: {"fields": {}, "events": [event]}}, "2026-04-01"
            )
            corrected = event | {"effective_on": "2026-05-21"}
            build(
                archive,
                site,
                {ISIN: {"fields": {}, "events": [corrected]}},
                "2026-04-02",
            )
            build(archive, site, {}, "2026-06-01")
            self.assertEqual(
                json.loads((archive / "fund-data" / f"{ISIN}.json").read_bytes()),
                {"isin": ISIN, "fields": {}, "events": [corrected]},
            )
            self.assertEqual(
                json.loads((site / "v1" / "fund-data" / f"{ISIN}.json").read_bytes())[
                    "events"
                ],
                [corrected],
            )

    def test_pilot_uses_the_actual_fee_and_primary_benchmark(self):
        fields = {
            field: value
            for field, value, _ in _amf_values(
                {
                    "ManagementFee": 0.5,
                    "ActualManagementFee": 0.4,
                    "KID": {"SRI": 4, "OngoingCostsOtherCosts": 0.45},
                    "Benchmark": [
                        {"Type": "Category", "Name": "Global Equity"},
                        {"Type": "PrimaryBenchmark", "Name": "MSCI ACWI NR USD"},
                    ],
                }
            )
            if value is not None
        }
        self.assertEqual(
            fields,
            {
                "management_fee": 0.4,
                "ongoing_charges": 0.45,
                "benchmark": "MSCI ACWI NR USD",
                "risk_indicator": 4,
            },
        )

    def test_spiltan_combined_total_does_not_populate_ongoing_charges(self):
        html = """<section><h2>Fondfakta</h2>
        <div class="row"><p>ISIN</p><p>SE0004297927</p></div>
        <div class="row"><p>Förvaltningsavgift</p><p>0,20%</p></div>
        <div class="row"><p>Total kostnad *</p><p>0,22%</p></div>
        <div class="row"><p>In-/utträdesavgift</p><p>0%</p></div>
        <div class="row"><p>Risk</p><div class="fund-card-risk-indicator" title="4 av 7"></div></div>
        </section>""".encode()
        fields = {
            field: str(value)
            for field, value, _ in _spiltan_values(html, Fund(ISIN, "Example fund"))
        }
        self.assertEqual(
            fields,
            {
                "management_fee": "0.20",
                "entry_fee": "0",
                "exit_fee": "0",
                "risk_indicator": "4",
            },
        )
        distribution = _load_curated()["SE0000886699"]["events"][0]
        self.assertEqual(distribution["amount_per_unit"], "6.64")
        self.assertNotIn("ex_on", distribution)
