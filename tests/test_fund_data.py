import json
import tempfile
import unittest
from pathlib import Path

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
