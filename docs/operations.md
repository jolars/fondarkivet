# Development and operations

## Tracked share classes

Edit the [fund registry](../src/fondarkivet/fund_registry.json) to add, rename,
or stop collecting a share class. Use its ISIN as the key, set `name` to the
name you want in the public catalog, and set `provider` to the source of the
NAV. For example, IKC Avkastningsfond uses `nordnet` because Nordnet supplies
its quote. Set `currency` to the share class's published NAV currency when it
differs from SEK.

- Use `avanza` for SEK share classes and set `page_id` to the numeric ID from
  the fund page URL. The fund guide can convert foreign-currency NAVs to SEK
  while still reporting the share class's currency.
- `handelsbanken` requires `security_id` and the expected `share_class`.
- `nordea`, `nordnet`, and `spiltan` require the fund page's `slug`.
- For Nordnet, set `market` to `fi`, `no`, or `dk` if the fund page is on the
  Finnish, Norwegian, or Danish site.
- `plus` requires the fund page's `slug` and numeric `page_id`.

The other providers look up funds by ISIN. Removing an entry stops collecting
new quotes for that share class and keeps its archived NAVs available.

## Audit fund coverage

Run `task coverage:missing` to see the five fund companies with the most share
classes missing from the registry. The task fetches the Swedish Avanza and
Nordnet fund lists, counts each ISIN once, and uses Avanza's company name when
both brokers provide one.

Run the audit from the repository root with Python and `curl` available.

```sh
uv run --locked python scripts/audit-coverage.py \
  src/fondarkivet/web/coverage.json --csv /tmp/fondarkivet-coverage.csv
```

The union of buyable share classes in Avanza's and Nordnet's Swedish mutual fund
lists defines the coverage target. The audit matches those ISINs against the
local registry and the live NAV catalog. The landing page shows the dated
snapshot of published NAV coverage. The optional CSV shows where each ISIN
appears and which broker-listed share classes are missing.

The audit also checks the reporting ISIN for each active fund in
[Finansinspektionen's quarterly holdings
release](https://www.fi.se/sv/vara-register/fondinnehav/). This comparison
includes ETFs in the release and covers one reporting ISIN per fund. Use it to
compare against the FI release. Use the broker lists to measure retail
availability at the share-class level.

## Run locally

With [uv](https://docs.astral.sh/uv/) installed, run:

```sh
uv run --locked fondarkivet archive site
```

To collect fund data and generate the JSON endpoints locally, run:

```sh
uv run --locked fondarkivet-fund-data archive site
```

To collect FI portfolio histories for the fund detail pages, run
`uv run --locked python -m fondarkivet.portfolios archive site`. Use
`--latest-only` for a quicker preview. The weekly production workflow checks for
new and revised quarterly releases and publishes them to R2.

The collector keeps observations in `archive` and exports API files to
`site/v1/`. Run `uv build` to create a wheel and source distribution in `dist/`.

To fill missing dates using Pensionsmyndigheten's annual price files, run
`uv run --locked fondarkivet-ppm-backfill archive site 2024 2025`. The command
uses SEK-listed share classes that match by ISIN. It compares overlapping quotes
with issuer NAVs and imports dates where the reported buy and sell prices agree.
Existing archive rows take precedence. The agency's annual files begin in 2000.

In the devenv shell, run `npm ci` and then `task preview`. Open
<http://localhost:4321> to see changes as you edit the website. The preview
serves fund data from the local export in `site/v1`.

Run `npm run preview:static` to serve a production build alongside the local API
export at <http://127.0.0.1:8000>, or `npm run preview` to preview the
Cloudflare Worker with a local R2 bucket. Run `npm run build` followed by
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
histories, retries missed quotes once, and refreshes fund data in a separate
step. It checks Pensionsmyndigheten's daily prices for unresolved NAVs and
checks the historical workbooks during weekly maintenance. Recovery adds
verified missing observations and preserves existing quotes. The workflow keeps
unresolved cases in the archive and includes them in backups.

Run `uv run --locked fondarkivet-r2 status --recovery` to see open cases.

The weekly run also prunes unreferenced objects. **Deploy Worker** runs when the
Worker or its deployment configuration changes.

To publish a prepared backfill, run
`uv run --locked fondarkivet-r2 import archive --fill-missing`. Existing R2
observations take precedence for dates already in the archive.

## Backup and restore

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
