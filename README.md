# Fondarkivet <img src="https://raw.githubusercontent.com/jolars/fondarkivet/refs/heads/main/src/fondarkivet/web/logo.png" align="right" width="96" alt="A green archive box with a line chart" />

Fondarkivet serves investors in Sweden and tracks selected fund share classes
whose NAVs are published in Swedish kronor (SEK). ETFs are outside the archive's
scope. Each nightly run tries to record one quote per configured share class,
using the fund's valuation date. Historical NAVs from Pensionsmyndigheten can
extend coverage for some share classes. A missed refresh can leave a gap if a
fund manager replaces a quote before the next successful run.

## API

The public API at [fondarkivet.se](https://fondarkivet.se/) serves these files
without an API key.

  | Path                 | Contents                                                                        |
  | -------------------- | ------------------------------------------------------------------------------- |
  | `/v1/funds.json`     | Fund names, share-class ISINs, currencies, latest quote dates, and source links |
  | `/v1/nav/latest.csv` | Latest archived NAV for each share class                                        |
  | `/v1/nav/{isin}.csv` | Archived NAVs for one share class, sorted by valuation date                     |

CSV columns are `isin,date,nav,currency,source_url`. Dates use ISO 8601 and NAVs
use a decimal point. Each row links to its source.

`/v1/nav/status.json` reports the latest NAV collection attempt and the status
of registered and archived share classes. `latest_date` is the valuation date.
`last_collected_at` is the last successful read from the source, including reads
that returned a repeat quote. A tracked series is marked stale when its
valuation date is older than its `stale_after_days` threshold at the time of the
attempt. The default threshold is seven calendar days. Monthly Fokus and
Microcap use 45 days. Dates and staleness can be null for classes awaiting their
first quote. Archived classes retain their histories.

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

Fees and profiles come from the fund providers listed below. Available fields
vary by share class and source. Additional facts and events are recorded in
[`fund_data_sources.json`](src/fondarkivet/fund_data_sources.json).

For share classes that appear in Sweden's premium pension fund list, `ppm`
contains listings by pension fund number and fee observations before and after
the pension rebate. The latest snapshot contains the latest fee observation per
fund number. A listing can include its start and end dates.

Historical NAVs and PPM records from the agency are processed data from
[Pensionsmyndigheten's
website](https://www.pensionsmyndigheten.se/statistik-och-rapporter/statistik/statistik-for-premiepension).

## NAV sources

- [AMF Fonder](https://www.amf.se/spara-hos-amf/fonder/fondutbud/)
- [Handelsbanken
  Fonder](https://www.handelsbanken.se/sv/om-oss/svenska-dotterbolag/handelsbanken-fonder/fondlista-komplett)
- [Länsförsäkringar](https://lf.fondlista.se/sv/1)
- [PLUSfonder](https://www.plusfonder.se/)
- [Spiltan Fonder](https://www.spiltanfonder.se/fonder)
- [Storebrand](https://storebrand.fondlista.se/)
- [Swedbank Robur](https://swedbankrobur.fondlista.se/sv)
- Nordnet publishes quotes for [Nordnet Sverige
  Index](https://www.nordnet.se/fonder/lista/nordnet-sverige-index-sek-aa7a9014)
  and [IKC
  Avkastningsfond](https://www.nordnet.se/fonder/lista/ikc-avkastningsfond-sek-43ad6174).

## Tracked share classes

Edit the [fund registry](src/fondarkivet/fund_registry.json) to add, rename, or
stop collecting a share class. Use its ISIN as the key, set `name` to the name
you want in the public catalog, and set `provider` to the source of the NAV. For
example, IKC Avkastningsfond uses `nordnet` because Nordnet supplies its quote.

- `handelsbanken` requires `security_id` and the expected `share_class`.
- `nordnet` and `spiltan` require the fund page's `slug`.
- `plus` requires the fund page's `slug` and numeric `page_id`.

The other providers look up funds by ISIN. Removing an entry stops collecting
new quotes for that share class and keeps its archived NAVs available.

## Run locally

With [uv](https://docs.astral.sh/uv/) installed, run:

```sh
uv run --locked fondarkivet archive site
```

To collect fund data and generate the JSON endpoints locally, run:

```sh
uv run --locked fondarkivet-fund-data archive site
```

The collector keeps observations in `archive` and generates the website in
`site`. Run `uv build` to create a wheel and source distribution in `dist/`.

To fill missing dates using Pensionsmyndigheten's annual price files, run
`uv run --locked fondarkivet-ppm-backfill archive site 2024 2025`. The command
uses SEK-listed share classes that match by ISIN. It compares overlapping quotes
with issuer NAVs and imports dates where the reported buy and sell prices agree.
Existing archive rows take precedence. The agency's annual files begin in 2000.

Serve the CSV-backed site locally with
`uv run python -m http.server --directory site`. To preview the Cloudflare
Worker with Node.js 24, run `npm ci` and `npm run preview`. The Worker uses a
local R2 bucket during preview. Run `npm run build` followed by
`npm run deploy:check` to validate the deployment without publishing.

## Publish

Production keeps the archive in a private Cloudflare R2 bucket. Set up
`fondarkivet.se` as an active Cloudflare zone and enable R2 on the account.

1. Create an R2 Standard bucket named `fondarkivet-nav`. Create an [R2 API
   token](https://developers.cloudflare.com/r2/api/tokens/) with Object Read &
   Write permission scoped to that bucket. Add its Access Key ID and Secret
   Access Key to GitHub Actions as `R2_ACCESS_KEY_ID` and
   `R2_SECRET_ACCESS_KEY`.

2. Set `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` as GitHub Actions
   secrets. Use an [Edit Cloudflare Workers
   token](https://developers.cloudflare.com/workers/ci-cd/external-cicd/github-actions/)
   for deployment, scoped to the account and zone.

3. Before setting `PUBLISH_NAV`, seed the bucket from the existing CSV archive.
   Use the `data` branch if it exists, or a local copy of the archive otherwise.
   With `CLOUDFLARE_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, and `R2_SECRET_ACCESS_KEY`
   available in the local environment, run:

   ```sh
   uv run --locked fondarkivet-r2 import archive
   uv run --locked fondarkivet-r2 verify archive
   ```

4. Set the repository variable `PUBLISH_NAV` to `true` after the new workflows
   are on `main`. Run **Deploy Worker** to attach the custom domain. Run
   **Refresh NAVs** manually to check the first collection and compare the
   public catalog, latest snapshot, and sample histories with the seed and
   current observations.

**Refresh NAVs** runs at 03:17 UTC each night. It updates the affected NAV
histories and refreshes fund data in a separate step. It also prunes
unreferenced objects weekly. **Deploy Worker** runs when the Worker or its
deployment configuration changes.

To publish a prepared backfill, run
`uv run --locked fondarkivet-r2 import archive --fill-missing`. Existing R2
observations take precedence for dates already in the archive.

### Back up and restore production data

Create a private S3 general purpose bucket in your AWS account. Use the
Stockholm region (`eu-north-1`), Bucket owner enforced, Block all public access,
and SSE-S3 encryption. Enable [S3 Object
Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-configure.html)
and set default fixed retention to 30 days in Governance mode. Enabling Object
Lock also enables versioning and is permanent for the bucket.

Set [lifecycle
rules](https://docs.aws.amazon.com/AmazonS3/latest/userguide/lifecycle-configuration-examples.html)
to expire current versions after 30 days for `daily/` and 366 days for
`monthly/`. Expire noncurrent versions after one day under both prefixes.

Configure [GitHub OIDC in
AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws)
with audience `sts.amazonaws.com`. Restrict the backup role's trust to the
subject `repo:jolars@13087841/fondarkivet@1472328181:ref:refs/heads/main`. Give
the role these permissions.

- `s3:PutObject` and `s3:GetObject` on the backup bucket's `daily/*` and
  `monthly/*` objects. The uploader uses conditional writes and reads object
  metadata to verify retries.
- `s3:PutObjectRetention` on the bucket's `monthly/*` objects.
- `cloudwatch:PutMetricData` with the `cloudwatch:namespace` condition set to
  `Fondarkivet/Backup`.

Set the repository variables `BACKUP_AWS_ROLE_ARN` and `BACKUP_AWS_REGION`.
Create a bucket-scoped **Object Read Only** R2 token and store its keys as
`R2_BACKUP_ACCESS_KEY_ID` and `R2_BACKUP_SECRET_ACCESS_KEY`. Set
`BACKUP_S3_BUCKET` to the bucket name to enable backups.

Run **Refresh NAVs** with **backup only** enabled to create the first snapshot.
Use the same option after importing a backfill. Backups include the current and
previous releases, NAVs, fund data, and any correction histories. The first
verified backup each UTC month is also saved with a 366-day governance lock.

In CloudWatch, create an SNS-backed alarm on `Fondarkivet/Backup` →
`VerifiedSnapshot` in the backup region. Use an hourly sum and alert when 26 of
26 periods have a sum below one. Treat missing data as breaching and confirm the
SNS subscription.

For a restore drill, create a disposable R2 bucket. Use an AWS identity with
read access to the backup, including `s3:GetObjectVersion` when selecting a
specific version, and an R2 token with read and write access to the restore
bucket. Set `CLOUDFLARE_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, and
`R2_SECRET_ACCESS_KEY` for that target.

```sh
uv run --locked fondarkivet-r2 restore \
  --s3-bucket "$BACKUP_S3_BUCKET" --s3-region "$BACKUP_AWS_REGION" \
  --target-bucket "$RESTORE_R2_BUCKET" "$BACKUP_OBJECT_KEY"
```

Take the object key and optional `--version-id` from the backup job log. The
restore activates the release after checking the bundle and uploading its
objects. Point a test Worker at the restored bucket and compare the catalog,
latest NAVs, sampled histories, and fund-data responses with the captured
release. Run this drill before relying on backups and repeat it quarterly.
