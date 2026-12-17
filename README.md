# Fondarkivet <img src="https://raw.githubusercontent.com/jolars/fondarkivet/refs/heads/main/src/fondarkivet/web/public/logo.png" align="right" width="96" alt="A green archive box with a line chart" />

Fondarkivet aims to cover every non-ETF mutual fund share class that retail
customers can buy through Avanza or Nordnet in Sweden. We count each ISIN once
and archive NAVs in the share class's published currency. Each nightly run tries
to record one quote per configured share class, using the fund's valuation date.
Historical NAVs from Pensionsmyndigheten can extend coverage for some share
classes. A missed refresh can leave a gap if a fund manager replaces a quote
before the next successful run.

## API

The public API at [fondarkivet.se](https://fondarkivet.se/) serves these files
without an API key.

  | Path                 | Contents                                                                        |
  | -------------------- | ------------------------------------------------------------------------------- |
  | `/v1/funds.json`     | Fund names, share-class ISINs, currencies, latest quote dates, and source links |
  | `/v1/nav/latest.csv` | Latest archived NAV for each share class                                        |
  | `/v1/nav/{isin}.csv` | Archived NAVs for one share class, sorted by valuation date                     |

CSV columns are `isin,date,nav,currency,source_url`. Dates use ISO 8601 and NAVs
use a decimal point. The currency column gives the share class's published
currency. Each row links to its source.

`/v1/nav/status.json` reports the latest NAV collection attempt and the status
of registered and archived share classes. `latest_date` is the valuation date.
`last_collected_at` is the last successful read from the source, including reads
that returned a repeat quote. A tracked series is marked stale when its
valuation date is older than its `stale_after_days` threshold at the time of the
attempt. The default threshold is seven calendar days. Monthly Fokus, Microcap,
and Nordea's private market funds use 45 days. Dates and staleness can be null
for classes awaiting their first quote. Archived classes retain their histories.

## Fund data API

  | Path                        | Contents                                        |
  | --------------------------- | ----------------------------------------------- |
  | `/v1/fund-data/latest.json` | Latest fee and profile observations by ISIN     |
  | `/v1/fund-data/{isin}.json` | Fee and profile history and events for one ISIN |

In the latest snapshot, `fields` maps each field name to an observation or to
`null` when the value is unknown. In the share-class history, each field maps to
an array of observations. Each observation has a `value`, a `scope` of `fund` or
`share_class`, an `observed_on` date, and a `source_url`. The archive also
records `effective_on`, `period_start`, and `period_end` when disclosed. Fees
are decimal strings in percentage points, so `"0.4"` means 0.4%.

Histories also include an `events` array for distributions, mergers, and
closures. Distribution records contain the amount per unit, currency, and the
dates reported by the issuer. Merger records link to the successor ISIN when
known. An ISIN without collected fund data returns HTTP 404.

Fees and profiles come from fund providers. Available fields vary by share class
and source. Additional facts and events are recorded in
[`fund_data_sources.json`](src/fondarkivet/fund_data_sources.json).

For share classes that appear in Sweden's premium pension fund list, `ppm`
contains listings by pension fund number and fee observations before and after
the pension rebate. The latest snapshot contains the latest fee observation per
fund number. A listing can include its start and end dates.

Historical NAVs and PPM records from the agency are processed data from
[Pensionsmyndigheten's
website](https://www.pensionsmyndigheten.se/statistik-och-rapporter/statistik/statistik-for-premiepension).

## Portfolio API

`/v1/portfolios/index.json` maps share-class ISINs to Finansinspektionen fund
IDs. Multiple share classes can share the same portfolio.
`/v1/portfolios/{fund_id}.json` gives the fund's quarterly history, including
net assets in SEK and up to ten of its largest reported holdings. Each
observation links to the source file. Holding weights are in percentage points.

[Finansinspektionen](https://www.fi.se/sv/vara-register/fondinnehav/) publishes
the data about two months after quarter-end. Coverage depends on which funds FI
reports and which share classes we can match.

## NAV sources

- [AMF Fonder](https://www.amf.se/spara-hos-amf/fonder/fondutbud/)
- [Avanza Fonder](https://investors.avanza.se/om/avanza-fonder/vara-fonder/)
- [BNP Paribas Asset
  Management](https://www.bnpparibas-am.com/en-se/fundexplorer/)
- [Carnegie Fonder](https://www.carnegiefonder.se/fonder/)
- [Danske
  Invest](https://www.danskeinvest.se/w/show_list.return_short?p_nFundgroup=74&p_nId=74)
- [DNB Asset Management](https://dnbam.com/se/vara-fonder/fonder)
- [Handelsbanken
  Fonder](https://www.handelsbanken.se/sv/om-oss/svenska-dotterbolag/handelsbanken-fonder/fondlista-komplett)
- [Länsförsäkringar](https://lf.fondlista.se/sv/1)
- [Nordea Funds](https://www.nordeafunds.com/sv/fonder/vara-fonder)
- [PLUSfonder](https://www.plusfonder.se/)
- [SEB Funds](https://seb.se/marknaden-och-kurslistor/fondlista)
- [Financial Times
  Markets](https://markets.ft.com/data/funds/tearsheet/summary?s=SE0000810905:SEK)
  publishes NAVs for [Skandia Fonder](https://www.skandia.se/fonder) and some
  Fidelity share classes.
- [Spiltan Fonder](https://www.spiltanfonder.se/fonder)
- [Storebrand](https://storebrand.fondlista.se/)
- [Swedbank Robur](https://swedbankrobur.fondlista.se/sv)
- Nordnet publishes quotes for [Nordnet Sverige
  Index](https://www.nordnet.se/fonder/lista/nordnet-sverige-index-sek-aa7a9014)
  and [IKC
  Avkastningsfond](https://www.nordnet.se/fonder/lista/ikc-avkastningsfond-sek-43ad6174),
  as well as Fidelity share classes.

For local development and deployment, see the [operations
guide](docs/operations.md).
