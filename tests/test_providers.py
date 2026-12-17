import json
import unittest
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from urllib.error import HTTPError

from fondarkivet import collector
from fondarkivet.fund_sources import _dnb_fetch
from fondarkivet.funds import Fund
from fondarkivet.providers import (
    avanza,
    bnp_paribas,
    danske_invest,
    dnb,
    financial_times,
    fondlista,
    handelsbanken,
    lansforsakringar,
    nordea,
    nordnet,
    plus,
    seb,
    spiltan,
    swedbank_robur,
)


class ProviderTest(unittest.TestCase):
    def test_nav_collection_fetches_providers_concurrently(self):
        funds = {
            "amf": [Fund("SE0000000001", "AMF test fund")],
            "seb": [Fund("SE0000000002", "SEB test fund")],
        }
        both_started = Barrier(2, timeout=5)

        def fetch(share_classes):
            both_started.wait()
            return {
                fund.isin: (fund.name, {"currency": fund.currency})
                for fund in share_classes
            }

        with (
            patch.object(collector, "registry", return_value=funds),
            patch.dict(collector.PROVIDERS, {name: (fetch, {}) for name in funds}),
        ):
            result = collector.fetch_quotes()

        self.assertEqual(list(result.quotes), ["SE0000000001", "SE0000000002"])
        self.assertEqual(result.failures, {})

    def test_bnp_paribas_uses_the_matching_share_class_currency(self):
        fund = Fund("LU2572684624", "BNP Paribas Global Environment Classic SEK")
        share_class = {"isin": fund.isin, "currency": "SEK"}

        def page(**overrides):
            return BytesIO(
                json.dumps(
                    {
                        "fundshare_selection": share_class | overrides,
                        "nav": {
                            "compartment_currency": "EUR",
                            "two_latest_nav": {
                                "EUR": [{"date": "2026-01-05", "nav": 110.12}],
                                "SEK": [
                                    {"date": "2026-01-02", "nav": 1208.25},
                                    {"date": "2026-01-05", "nav": 1212.37},
                                ],
                            },
                        },
                    }
                ).encode()
            )

        with patch.object(bnp_paribas, "open_url", return_value=page()) as fetch:
            _, quote = bnp_paribas.fetch_quotes([fund])[fund.isin]
        self.assertEqual(quote["currency"], "SEK")
        self.assertEqual(quote["date"], "2026-01-05")
        self.assertEqual(quote["nav"], "1212.37")
        fetch.assert_called_once_with(
            f"{bnp_paribas.FUNDSHEET_URL}/{fund.isin}", timeout=30
        )

        for overrides in ({"isin": "LU0347711466"}, {"currency": "EUR"}):
            with (
                self.subTest(overrides=overrides),
                patch.object(bnp_paribas, "open_url", return_value=page(**overrides)),
                self.assertRaises(ValueError),
            ):
                bnp_paribas.fetch_quotes([fund])

    def test_danske_invest_collects_navs_in_the_registered_currency(self):
        funds = [
            Fund("LU1349997640", "Danske Invest SICAV Aktiv Förmögenhetsförvaltning"),
            Fund("GG00BM7S1D05", "Danske Invest PCC Limited Hedge"),
            Fund("LU0087139933", "Euro class", currency="EUR"),
            Fund("LU0010000010", "Currency mismatch"),
            Fund("LU1678982460", "Missing NAV"),
            Fund("LU2282194526", "Zero NAV"),
        ]
        retail, alternative, euro, mismatch, missing, zero = funds

        def row(fund, currency, nav, day="27.11.2026"):
            return f"""
            <tr class="product-element">
                <td><span data-searchfilter-text>{fund.name}
                    <span class="hide">{fund.isin}</span></span></td>
                <td></td><td>{currency}</td>
                <td><span class="hide">20261127000000</span>{day}</td>
                <td><span class="hide">9000000004701770</span>{nav}</td>
            </tr>
            """

        def page(*rows):
            return BytesIO(
                f"""<table id="contentTable">
                <thead><tr><th>Namn på fond</th><th></th><th>Valuta</th>
                    <th>NAV-kurs<br>datum</th><th>NAV-<br>kurs</th></tr></thead>
                <tbody>{"".join(rows)}</tbody>
                </table>""".encode()
            )

        with (
            patch.object(collector, "registry", return_value={"danske_invest": funds}),
            patch.object(
                danske_invest,
                "open_url",
                side_effect=[
                    page(
                        row(retail, "SEK", "4.701,77"),
                        row(euro, "EUR", "9,2"),
                        row(mismatch, "EUR", "9,2"),
                    ),
                    page(row(missing, "SEK", "-", "-")),
                    page(row(zero, "SEK", "0,00")),
                    page(row(alternative, "SEK", "2.363,98")),
                ],
            ) as fetch,
            self.assertLogs("fondarkivet.collector", level="WARNING"),
        ):
            result = collector.fetch_quotes()

        urls = [danske_invest.LIST_URL.format(group) for group in (74, 33, 77, 116)]
        self.assertEqual([call.args[0] for call in fetch.call_args_list], urls)
        self.assertEqual(
            result.quotes.keys(), {retail.isin, alternative.isin, euro.isin}
        )
        self.assertEqual(
            result.quotes[retail.isin],
            (
                retail.name,
                {
                    "isin": retail.isin,
                    "date": "2026-11-27",
                    "nav": "4701.77",
                    "currency": "SEK",
                    "source_url": urls[0],
                },
            ),
        )
        self.assertEqual(result.quotes[alternative.isin][1]["source_url"], urls[-1])
        self.assertEqual(result.quotes[euro.isin][1]["nav"], "9.2")
        self.assertEqual(result.quotes[euro.isin][1]["currency"], "EUR")
        self.assertEqual(
            result.failures,
            dict.fromkeys((mismatch.isin, missing.isin, zero.isin), "danske_invest"),
        )

    def test_nordea_uses_the_matching_share_class_nav_in_sek(self):
        fund = Fund("FI0008813399", "Nordea Nordic Fund A Acc SEK", slug="nordic")
        details = {
            "ISIN": fund.isin,
            "BasisValuta": "SEK",
            "LatestNAV": {"@Date": "2026-01-02T00:00:00+01:00", "#": "3.27868"},
        }

        def page(**overrides):
            data = json.dumps({"Fund": details | overrides})
            return BytesIO(
                f"<vue-chart-line :chart-data='{data}'></vue-chart-line>".encode()
            )

        with patch.object(nordea, "open_url", return_value=page()):
            _, quote = nordea.fetch_quotes([fund])[fund.isin]
        self.assertEqual(
            quote,
            {
                "isin": fund.isin,
                "date": "2026-01-02",
                "nav": "3.27868",
                "currency": "SEK",
                "source_url": "https://www.nordeafunds.com/sv/fonder/nordic",
            },
        )
        for overrides in ({"ISIN": "FI0008813324"}, {"BasisValuta": "EUR"}):
            with (
                self.subTest(overrides=overrides),
                patch.object(nordea, "open_url", return_value=page(**overrides)),
                self.assertRaises(ValueError),
            ):
                nordea.fetch_quotes([fund])

    def test_nordea_uses_share_class_currency_when_the_base_currency_differs(self):
        fund = Fund("LU0390857802", "Nordea European High Yield Bond", slug="bond")
        data = json.dumps(
            {
                "Fund": {
                    "ISIN": fund.isin,
                    "BasisValuta": "EUR",
                    "LatestNAV": {"@Date": "2026-01-02", "#": "390.5792"},
                }
            }
        )
        html = f"""
        <dl class="fund-info-list">
          <dt>Namn</dt><dd>Nordea 1, SICAV - European High Yield Bond Fund - HB - SEK</dd>
        </dl>
        <vue-chart-line :chart-data='{data}'></vue-chart-line>
        """
        with patch.object(nordea, "open_url", return_value=BytesIO(html.encode())):
            _, quote = nordea.fetch_quotes([fund])[fund.isin]
        self.assertEqual(quote["nav"], "390.5792")
        self.assertEqual(quote["currency"], "SEK")

    def test_collection_keeps_valid_quotes_from_partial_provider_responses(self):
        missing = Fund("SE0000000001", "Missing", slug="missing")
        spiltan_fund = Fund("SE0000000002", "Spiltan", slug="valid")
        timed_out = Fund("SE0000000003", "Unavailable", slug="unavailable")
        quoted = Fund("SE0000000004", "PLUS", slug="valid")
        unavailable = Fund("SE0000000005", "AMF")
        html = b"""
        <expandable-content><a href="/fonder/valid">Spiltan</a>
          <span class="fund-table-cell-label">NAV-kurs</span><span>101,25 kr</span>
          <span class="fund-table-cell-updated"><time datetime="2026-01-02"></time></span>
        </expandable-content>
        """
        quote = (quoted.name, {"nav": "102.00", "currency": "SEK"})
        with (
            patch.object(
                collector,
                "registry",
                return_value={
                    "spiltan": [missing, spiltan_fund],
                    "plus": [timed_out, quoted],
                    "amf": [unavailable],
                },
            ),
            patch.dict(collector.PROVIDERS, {"amf": (lambda _: {}, {})}),
            patch.object(spiltan, "open_url", return_value=BytesIO(html)) as fetch_page,
            patch.object(
                plus,
                "_fetch_quote",
                side_effect=[TimeoutError("timeout")] * 3 + [quote],
            ) as fetch_fund,
            patch.object(collector, "sleep") as pause,
            self.assertLogs("fondarkivet.collector", level="WARNING"),
        ):
            result = collector.fetch_quotes()
        fetch_page.assert_called_once()
        self.assertEqual(fetch_fund.call_count, 4)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(
            result.failures,
            {missing.isin: "spiltan", timed_out.isin: "plus", unavailable.isin: "amf"},
        )
        self.assertEqual(result.failed_providers, {"amf"})
        self.assertEqual(result.quotes[quoted.isin], quote)
        self.assertEqual(result.quotes[spiltan_fund.isin][1]["nav"], "101.25")

    def test_collection_retries_only_transient_http_errors(self):
        error = HTTPError("https://example.org", 404, "Missing", None, None)
        with (
            patch.object(collector, "sleep") as pause,
            self.assertRaises(HTTPError),
        ):

            def fetch():
                raise error

            collector.fetch_with_retry(fetch)
        pause.assert_not_called()

    def test_second_pass_retries_only_missed_share_classes(self):
        quoted = Fund("SE0000000001", "Quoted")
        missed = Fund("SE0000000002", "Missed")
        first_quote = (quoted.name, {"nav": "10"})
        second_quote = (missed.name, {"nav": "20"})
        with (
            patch.object(collector, "registry", return_value={"amf": [quoted, missed]}),
            patch.object(
                collector,
                "_fetch_provider",
                side_effect=[
                    ({quoted.isin: first_quote}, {missed.isin: "amf"}),
                    ({missed.isin: second_quote}, {}),
                ],
            ) as fetch,
            patch.object(collector, "sleep") as pause,
        ):
            result = collector.fetch_quotes(retry_misses=True)
        pause.assert_called_once_with(collector.MISSED_NAV_RETRY_DELAY)
        fetch.assert_called_with("amf", [missed])
        self.assertEqual(
            result.quotes, {quoted.isin: first_quote, missed.isin: second_quote}
        )
        self.assertEqual(result.failures, {})

    def test_dnb_collects_share_classes_from_one_swedish_fund_list(self):
        fund = Fund("NO0010827819", "DNB Teknologi S SEK")
        euro = Fund("LU0302296495", "DNB Fund Technology", currency="EUR")
        other_market = Fund("NO0010337678", "DNB Teknologi A", currency="NOK")
        undated = Fund("NO0012740127", "DNB Europe Index S SEK")
        details = {
            "isin": fund.isin,
            "currency": "SEK",
            "markets": ["SE"],
            "date": "2026-01-01T23:00:00+00:00",
            "fundNav": 268.0005,
            "managementFee": 0.012,
            "sri": 4,
            "income": "Ackumulativ",
        }
        props = {
            "types": [{"id": "1", "title": "Equity fund"}],
            "funds": [
                {
                    "market": "SE",
                    "type": "1",
                    "fundUmbrella": "DNB UCITS",
                    "classes": [
                        details,
                        details | {"isin": euro.isin, "currency": "EUR"},
                        details
                        | {
                            "isin": other_market.isin,
                            "currency": "NOK",
                            "markets": ["NO"],
                        },
                        details | {"isin": undated.isin, "date": None},
                    ],
                }
            ],
        }
        data = '4:I[123,[],""]\n5:' + json.dumps(
            ["$", "$L4", None, props], separators=(",", ":")
        )
        with (
            patch.object(
                collector,
                "registry",
                return_value={"dnb": [fund, euro, other_market, undated]},
            ),
            patch.object(dnb, "open_url", return_value=BytesIO(data.encode())) as fetch,
            self.assertLogs("fondarkivet.collector", level="WARNING"),
        ):
            result = collector.fetch_quotes()

        fetch.assert_called_once()
        request = fetch.call_args.args[0]
        self.assertEqual(request.full_url, dnb.LIST_URL)
        self.assertEqual(request.get_header("Rsc"), "1")
        self.assertEqual(request.get_header("Cookie"), dnb.MARKET_COOKIE)
        self.assertEqual(
            result.failures, {other_market.isin: "dnb", undated.isin: "dnb"}
        )
        self.assertEqual(result.quotes[euro.isin][1]["currency"], "EUR")
        self.assertEqual(
            result.quotes[fund.isin],
            (
                fund.name,
                {
                    "isin": fund.isin,
                    "date": "2026-01-02",
                    "nav": "268.0005",
                    "currency": "SEK",
                    "source_url": dnb.LIST_URL,
                },
            ),
        )

        with patch.object(dnb, "open_url", return_value=BytesIO(data.encode())):
            _, values = _dnb_fetch(dnb.fetch_share_classes(), fund)
        self.assertEqual(
            {field: value for field, value, _ in values},
            {
                "management_fee": Decimal("1.2"),
                "risk_indicator": 4,
                "distribution_policy": "accumulating",
                "category": "Equity fund",
            },
        )

    def test_seb_requires_the_registered_share_class_and_a_dated_nav(self):
        fund = Fund("SE0000775298", "SEB Sverigefond")
        payload = {
            "isin": fund.isin,
            "issuer": {"companyName": "SEB Investment Management AB"},
            "currency": "SEK",
            "price": {
                "lastUpdated": "2026-01-02T00:00:00.000Z",
                "nav": 58.5603,
                "currency": "SEK",
            },
        }
        with patch.object(
            seb,
            "open_url",
            side_effect=lambda *a, **kw: BytesIO(json.dumps(payload).encode()),
        ):
            _, quote = seb.fetch_quotes([fund])[fund.isin]
            self.assertEqual(quote["nav"], "58.5603")
            self.assertEqual(quote["date"], "2026-01-02")
            with self.assertRaises(ValueError):
                seb.fetch_quotes([replace(fund, isin="SE0000000001")])
            payload["issuer"]["companyName"] = "External Fund Company"
            with self.assertRaises(ValueError):
                seb.fetch_quotes([fund])
            payload["issuer"]["companyName"] = "SEB Funds AB"
            payload["currency"] = "EUR"
            with self.assertRaises(ValueError):
                seb.fetch_quotes([fund])
            payload["currency"] = "SEK"
            payload["price"]["currency"] = "EUR"
            with self.assertRaises(ValueError):
                seb.fetch_quotes([fund])
            payload["currency"] = "EUR"
            euro = replace(fund, currency="EUR")
            _, quote = seb.fetch_quotes([euro])[fund.isin]
            self.assertEqual(quote["currency"], "EUR")
            del payload["price"]["lastUpdated"]
            with self.assertRaises(KeyError):
                seb.fetch_quotes([euro])

    def test_handelsbanken_reads_the_currency_of_the_matching_share_class(self):
        fund = Fund(
            "SE0008103048",
            "Handelsbanken Aktiv 30 (A1 NOK)",
            security_id="F00000WWR8",
            share_class="A1 NOK",
            currency="NOK",
        )
        sections = {
            "fund_information": {
                "isin": fund.isin,
                "fundCompany": "Handelsbanken Fonder AB",
                "shareClass": fund.share_class,
                "navKurs": "1\u00a0234,56 NOK (2026-01-02)",
            }
        }
        with patch.object(handelsbanken, "fetch_sections", return_value=sections):
            _, quote = handelsbanken.fetch_quotes([fund])[fund.isin]
            with self.assertRaises(ValueError):
                handelsbanken.fetch_quotes([replace(fund, currency="SEK")])

        self.assertEqual(quote["currency"], "NOK")
        self.assertEqual(quote["nav"], "1234.56")
        self.assertEqual(quote["date"], "2026-01-02")

    def test_seb_collection_retries_an_incomplete_response(self):
        fund = Fund("SE0000775298", "SEB Sverigefond")
        incomplete = {"isin": fund.isin, "currency": "SEK"}
        complete = {
            **incomplete,
            "issuer": {"companyName": "SEB Funds AB"},
            "price": {
                "lastUpdated": "2026-01-02T00:00:00.000Z",
                "nav": 58.5603,
                "currency": "SEK",
            },
        }
        with (
            patch.object(collector, "registry", return_value={"seb": [fund]}),
            patch.object(
                seb,
                "open_url",
                side_effect=[
                    BytesIO(json.dumps(payload).encode())
                    for payload in (incomplete, complete)
                ],
            ) as fetch,
            patch.object(collector, "sleep") as pause,
        ):
            result = collector.fetch_quotes()
        self.assertEqual(fetch.call_count, 2)
        pause.assert_called_once_with(2)
        self.assertEqual(result.failures, {})
        self.assertEqual(result.quotes[fund.isin][1]["date"], "2026-01-02")

    def test_financial_times_requires_a_dated_nav_in_the_registered_currency(self):
        fund = Fund("LU2908689552", "Fidelity Japan Value A2-Dis-JPY", currency="JPY")
        html = b"""
        <div class="mod-tearsheet-overview__header__symbol">LU2908689552:JPY</div>
        <div class="mod-tearsheet-overview__quote">
          <ul class="mod-tearsheet-overview__quote__bar"><li>
            <span class="mod-ui-data-list__label">Price (JPY)</span>
            <span class="mod-ui-data-list__value">9,751.90</span>
          </li></ul>
          <div class="mod-disclaimer">Data delayed, as of Jan 2 2026.</div>
        </div>
        <footer><div class="mod-disclaimer">As of Sep 30 2025.</div></footer>
        """
        with patch.object(
            financial_times, "open_url", return_value=BytesIO(html)
        ) as fetch:
            name, quote = financial_times.fetch_quotes([fund])[fund.isin]
        self.assertEqual(name, fund.name)
        self.assertEqual(quote["date"], "2026-01-02")
        self.assertEqual(quote["nav"], "9751.90")
        self.assertEqual(quote["currency"], "JPY")
        self.assertEqual(quote["source_url"], fetch.call_args.args[0].full_url)

        for original, replacement in (
            (b"LU2908689552:JPY", b"LU2908689552:EUR"),
            (b"LU2908689552:JPY", b"LU0413544379:JPY"),
            (b"Price (JPY)", b"Price (EUR)"),
            (b"9,751.90", b"--"),
            (b"as of Jan 2 2026.", b""),
        ):
            with (
                self.subTest(original=original),
                patch.object(
                    financial_times,
                    "open_url",
                    return_value=BytesIO(html.replace(original, replacement)),
                ),
                self.assertRaises(ValueError),
            ):
                financial_times.fetch_quotes([fund])

    def test_fondlista_selects_the_requested_share_class(self):
        isin = "SE0004807097"
        fund = Fund(isin, "Storebrand FRN Företagsobligation A SEK H")
        url = f"https://storebrand.fondlista.se/details/{isin}/1"
        html = b"""
        <script id="__NEXT_DATA__">
        {"props":{"pageProps":{"details":{"morningstar":[
          {"Isin":"SE0006964656","LegalName":"Storebrand FRN B"},
          {"Isin":"SE0004807097","LegalName":"Storebrand FRN A",
           "LastPrice":{"Date":"2026-01-02T00:00:00","Value":136.3379,
                        "Currency":{"Id":"SEK"}}}
        ]}}}}
        </script>
        """
        with patch.object(fondlista, "open_url", return_value=BytesIO(html)):
            name, quote = fondlista.fetch_quote(fund, url)

        self.assertEqual(name, fund.name)
        self.assertEqual(
            quote,
            {
                "isin": isin,
                "date": "2026-01-02",
                "nav": "136.3379",
                "currency": "SEK",
                "source_url": url,
            },
        )

    def test_lansforsakringar_reads_swedish_nav_from_fund_facts(self):
        fund = Fund("SE0000837338", "Länsförsäkringar Fastighetsfond A")
        html = """
        <h1>Länsförsäkringar Fastighetsfond A</h1>
        <section id="FundFacts">
          <div><h3>ISIN</h3><div>SE0000837338</div></div>
          <div><h3>Kurs</h3><div>5&nbsp;640,97</div></div>
          <div><h3>Basvaluta</h3><div>SEK</div></div>
          <div><h3>Datum</h3><div>2026-01-02</div></div>
        </section>
        """
        with patch.object(
            lansforsakringar,
            "open_url",
            side_effect=lambda *a, **kw: BytesIO(html.encode()),
        ):
            _, quote = lansforsakringar._fetch_quote(fund)
            with self.assertRaises(ValueError):
                lansforsakringar._fetch_quote(replace(fund, isin="SE0005188836"))

        self.assertEqual(quote["date"], "2026-01-02")
        self.assertEqual(quote["nav"], "5640.97")

    def test_swedbank_robur_uses_the_structured_nav_date(self):
        fund = Fund("SE0000987224", "Swedbank Robur Realränta A")
        html = b"""
        <script type="application/ld+json">{"@type":"Organization"}</script>
        <script type="application/ld+json">
          {"@type":"InvestmentFund","name":"Swedbank Robur Realranta A",
           "identifier":{"propertyID":"ISIN","value":"SE0000987224"},
           "price":150.94,"priceCurrency":"SEK","priceValidUntil":"2026-01-02T00:00:00",
           "dateCreated":"2002-11-25T00:00:00"}
        </script>
        """
        with patch.object(swedbank_robur, "open_url", return_value=BytesIO(html)):
            _, quote = swedbank_robur._fetch_quote(fund)

        self.assertEqual(quote["date"], "2026-01-02")
        self.assertEqual(quote["nav"], "150.94")

    def test_plus_uses_the_latest_point_and_stockholm_date(self):
        # The newest point is 23:00 UTC on January 1, midnight in Stockholm.
        data = b"[[1767308400000,149.604870],[1767222000000,150.123456]]"
        isin = "SE0000000001"
        entry = {
            "provider": "plus",
            "name": "Example PLUS fund",
            "slug": "example-fund",
            "page_id": 123,
        }
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "fund_registry.json"
            registry.write_text(json.dumps({isin: entry}), encoding="utf-8")
            with (
                patch.object(collector, "REGISTRY", registry),
                patch.object(plus, "open_url", return_value=BytesIO(data)) as urlopen,
            ):
                quotes = collector.fetch_quotes().quotes

        urlopen.assert_called_once_with(
            "https://www.plusfonder.se/tools/GetCoursesChartData?pageId=123", timeout=30
        )
        self.assertEqual(set(quotes), {isin})
        name, quote = quotes[isin]
        self.assertEqual(name, "Example PLUS fund")
        self.assertEqual(quote["source_url"], "https://www.plusfonder.se/example-fund")
        self.assertEqual(quote["date"], "2026-01-02")
        self.assertEqual(quote["nav"], "149.604870")

    def test_rejects_invalid_registry_before_fetching_quotes(self):
        fund = {"name": "Example fund", "provider": "plus", "slug": "example"}
        valid = f'"SE0000000001": {json.dumps(fund | {"page_id": 1})}'
        unknown = {"name": "Example fund", "provider": "other"}
        invalid_entries = {
            "Duplicate key": valid,
            "Unknown provider": f'"SE0000000002": {json.dumps(unknown)}',
            "missing 'page_id'": f'"SE0000000002": {json.dumps(fund)}',
        }
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "fund_registry.json"
            with (
                patch.object(collector, "REGISTRY", registry),
                patch.object(plus, "open_url") as urlopen,
            ):
                for message, invalid in invalid_entries.items():
                    with self.subTest(message=message):
                        registry.write_text(f"{{{valid}, {invalid}}}", encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, message):
                            collector.fetch_quotes()
                urlopen.assert_not_called()

    def test_nordnet_checks_the_share_class_and_currency_before_using_its_nav(self):
        isin = "SE0005993102"
        fund = Fund(
            isin,
            "Nordnet Suomi Indeksi",
            slug="nordnet-suomi-indeksi-eur-a401761d",
            currency="EUR",
            market="fi",
        )
        data = {
            "initialProps": {
                "orderBookBffData": {
                    "instrument": {
                        "isin": isin,
                        "orderBook": {"currency": "EUR"},
                    },
                    "navInfo": {
                        "latestNav": {"date": "2026-01-02", "value": 165.99},
                        "previousNav": {"date": "2025-12-30", "value": 165.98},
                    },
                }
            }
        }
        encoded = json.dumps(json.dumps(data))
        html = f"<script>window.__initialProps__={encoded};window.other=1;</script>"
        with patch.object(
            nordnet, "open_url", side_effect=lambda *a, **kw: BytesIO(html.encode())
        ):
            _, quote = nordnet._fetch_quote(fund)
            with self.assertRaisesRegex(ValueError, "Unexpected Nordnet share class"):
                nordnet._fetch_quote(replace(fund, isin="SE0002756973"))
            with self.assertRaisesRegex(ValueError, "Unexpected Nordnet currency"):
                nordnet._fetch_quote(replace(fund, currency="SEK"))

        self.assertEqual(quote["date"], "2026-01-02")
        self.assertEqual(quote["nav"], "165.99")
        self.assertEqual(quote["currency"], "EUR")
        self.assertEqual(
            quote["source_url"],
            "https://www.nordnet.fi/rahastot/lista/nordnet-suomi-indeksi-eur-a401761d",
        )

    def test_avanza_uses_the_dated_nav_for_the_requested_share_class(self):
        fund = Fund("SE0001718388", "Avanza Zero", page_id=41567)
        data = b"""{
            "isin": "SE0001718388",
            "nav": 557.4500,
            "navDate": "2026-01-02T00:00:00",
            "currency": "SEK",
            "developmentOneDay": -1.08593
        }"""
        with patch.object(
            avanza, "open_url", side_effect=lambda *a, **kw: BytesIO(data)
        ) as open_url:
            name, quote = avanza.fetch_quotes([fund])[fund.isin]
            open_url.assert_called_once_with(
                "https://www.avanza.se/_api/fund-guide/guide/41567", timeout=30
            )
            with self.assertRaisesRegex(ValueError, "Unexpected Avanza share class"):
                avanza.fetch_quotes([replace(fund, isin="SE0011527613")])
            with self.assertRaisesRegex(
                ValueError, "Invalid fund name, NAV, date, or currency"
            ):
                avanza.fetch_quotes([replace(fund, currency="EUR")])

        self.assertEqual(name, fund.name)
        self.assertEqual(
            quote,
            {
                "isin": fund.isin,
                "date": "2026-01-02",
                "nav": "557.4500",
                "currency": "SEK",
                "source_url": "https://www.avanza.se/_api/fund-guide/guide/41567",
            },
        )
