import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { Miniflare, convertV4MiniflareOptions } from "miniflare";

const header = "isin,date,nav,currency,source_url\n";
const isin = "SE0001184961";
const base = "https://fondarkivet.se";
const csvUrl = `${base}/v1/nav/${isin}.csv`;
const catalog = [{ isin, name: "Example fund", latest_date: "2025-09-07" }];

test("the Worker redirects the homepage according to the browser's language preferences", async (t) => {
  const runtime = new Miniflare(convertV4MiniflareOptions({
    name: "fondarkivet",
    modules: true,
    scriptPath: fileURLToPath(new URL("../src/fondarkivet/web/worker.js", import.meta.url)),
    compatibilityDate: "2026-11-23",
    assets: {
      directory: fileURLToPath(new URL("../dist/worker/", import.meta.url)),
      binding: "ASSETS",
      run_worker_first: ["/", "/index.html", "/v1/*"],
      routerConfig: { has_user_worker: true },
    },
  }));
  t.after(() => runtime.dispose());

  const cases = [
    ["sv", "/sv/"],
    ["SV-se, en;q=0.8", "/sv/"],
    ["sv-FI;q=0.9, en;q=0.8", "/sv/"],
    ["sv;q=0.5, en-GB", "/en/"],
    ["sv, en", "/sv/"],
    ["en, sv", "/en/"],
    ["sv;q=0", "/en/"],
    ["sv;q=invalid, sv-FI;q=1.1, *", "/en/"],
    ["de, fi;q=0.8", "/en/"],
    ["de, sv;q=0.8", "/sv/"],
    [null, "/en/"],
  ];
  for (const [preference, destination] of cases) {
    const response = await runtime.dispatchFetch(`${base}/?ref=example`, {
      redirect: "manual",
      headers: preference === null ? {} : { "Accept-Language": preference },
    });
    assert.equal(response.status, 302, preference);
    assert.equal(response.headers.get("location"), `${destination}?ref=example`, preference);
    assert.equal(response.headers.get("vary"), "Accept-Language");
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.equal(response.headers.get("set-cookie"), null);
  }

  const head = await runtime.dispatchFetch(`${base}/index.html`, {
    method: "HEAD",
    redirect: "manual",
    headers: { "Accept-Language": "sv-SE" },
  });
  assert.equal(head.status, 302);
  assert.equal(head.headers.get("location"), "/sv/");
  assert.equal(await head.text(), "");

  const pages = [
    ["/en/", "en", "/en/funds/", "/sv/"],
    ["/sv/", "sv", "/sv/fonder/", "/en/"],
    ["/en/funds/", "en", "/sv/fonder/", "/sv/fonder/"],
    ["/sv/fonder/", "sv", "/en/funds/", "/en/funds/"],
    ["/en/funds/detail/", "en", "/en/funds/", "/sv/fonder/detail/"],
    ["/sv/fonder/detail/", "sv", "/sv/fonder/", "/en/funds/detail/"],
    ["/en/api/", "en", "/v1/funds.json", "/sv/api/"],
    ["/sv/api/", "sv", "/v1/funds.json", "/en/api/"],
  ];
  for (const [path, lang, link, alternate] of pages) {
    const response = await runtime.dispatchFetch(base + path, { redirect: "manual" });
    assert.equal(response.status, 200, path);
    const html = await response.text();
    assert.ok(html.includes(`<html lang="${lang}"`), path);
    assert.ok(html.includes(`href="${link}"`), path);
    assert.ok(html.includes('href="/style.css"'), path);
    const otherLang = lang === "en" ? "sv" : "en";
    assert.ok(html.includes(`rel="canonical" href="${base}${path}"`), path);
    assert.ok(html.includes(`rel="alternate" href="${base}${path}" hreflang="${lang}"`), path);
    assert.ok(html.includes(`rel="alternate" href="${base}${alternate}" hreflang="${otherLang}"`), path);
  }

  for (const path of ["/style.css", "/logo.png", "/site.webmanifest"]) {
    const response = await runtime.dispatchFetch(base + path);
    assert.equal(response.status, 200, path);
    await response.body.cancel();
  }

  const robots = await runtime.dispatchFetch(base + "/robots.txt");
  assert.ok((await robots.text()).includes(`Sitemap: ${base}/sitemap-index.xml`));
  const index = await runtime.dispatchFetch(base + "/sitemap-index.xml");
  assert.ok((await index.text()).includes(`<loc>${base}/sitemap-0.xml</loc>`));
  const sitemap = await runtime.dispatchFetch(base + "/sitemap-0.xml");
  const urls = [...(await sitemap.text()).matchAll(/<loc>([^<]+)<\/loc>/g)].map((match) => match[1]);
  assert.deepEqual(urls.sort(), pages.map(([path]) => base + path).sort());
});

test("the Worker streams a 50-year history and serves the matching snapshots", async (t) => {
  const runtime = new Miniflare(convertV4MiniflareOptions({
    name: "fondarkivet",
    modules: true,
    scriptPath: fileURLToPath(new URL("../src/fondarkivet/web/worker.js", import.meta.url)),
    compatibilityDate: "2026-11-23",
    r2Buckets: ["NAV_ARCHIVE"],
  }));
  t.after(() => runtime.dispose());
  const bucket = await runtime.getR2Bucket("NAV_ARCHIVE");

  const unavailable = await runtime.dispatchFetch(csvUrl);
  assert.equal(unavailable.status, 503);
  await unavailable.text();

  const chunks = {};
  const expected = [header];
  let latest;
  for (let year = 1976; year <= 2025; year++) {
    const rows = Array.from({ length: 250 }, (_, index) => {
      const day = new Date(Date.UTC(year, 0, index + 1)).toISOString().slice(0, 10);
      return `${isin},${day},101.5000,SEK,https://example.org/fund\n`;
    });
    chunks[year] = `objects/${year}/chunk.csv`;
    await bucket.put(chunks[year], header + rows.join(""));
    expected.push(...rows);
    latest = rows.at(-1);
  }
  const release = {
    shards: { "61": "objects/shard/61.json" },
    catalog: "objects/catalog/funds.json",
    latest: "objects/latest/latest.csv",
  };
  await bucket.put(release.shards["61"], JSON.stringify({
    [isin]: { history: "objects/history/manifest.json" },
  }));
  await bucket.put("objects/history/manifest.json", JSON.stringify(chunks));
  await bucket.put(release.catalog, JSON.stringify(catalog));
  await bucket.put(release.latest, header + latest);
  await bucket.put("objects/first/release.json", JSON.stringify(release));
  await bucket.put("active.json", JSON.stringify({ current: "objects/first/release.json" }));

  const history = await runtime.dispatchFetch(csvUrl);
  assert.equal(history.status, 200);
  assert.equal(history.headers.get("access-control-allow-origin"), "*");
  const validator = history.headers.get("etag");
  assert.equal(validator, '"history"');

  const decoder = new TextDecoder();
  const expectedText = expected.join("");
  let offset = 0;
  let parts = 0;
  for await (const part of history.body) {
    const text = decoder.decode(part, { stream: true });
    assert.equal(text, expectedText.slice(offset, offset + text.length));
    offset += text.length;
    parts++;
  }
  assert.equal(offset, expectedText.length);
  assert.ok(parts > 1);

  const funds = await runtime.dispatchFetch(`${base}/v1/funds.json`);
  assert.deepEqual(await funds.json(), catalog);
  const snapshot = await runtime.dispatchFetch(`${base}/v1/nav/latest.csv`);
  assert.equal(await snapshot.text(), header + latest);

  const head = await runtime.dispatchFetch(csvUrl, { method: "HEAD" });
  assert.equal(head.status, 200);
  assert.equal(head.headers.get("etag"), validator);
  assert.equal(await head.text(), "");

  const nextRelease = { ...release, latest: "objects/new-latest/latest.csv" };
  await bucket.put("objects/second/release.json", JSON.stringify(nextRelease));
  await bucket.put("active.json", JSON.stringify({ current: "objects/second/release.json" }));
  const cached = await runtime.dispatchFetch(csvUrl, { headers: { "If-None-Match": validator } });
  assert.equal(cached.status, 304);
  assert.equal(await cached.text(), "");

  const statusUrl = `${base}/v1/nav/status.json`;
  const unpublishedStatus = await runtime.dispatchFetch(statusUrl);
  assert.equal(unpublishedStatus.status, 404);
  await unpublishedStatus.text();
  const status = { attempted_at: "2025-09-08T03:17:00+00:00", share_classes: [] };
  const statusRelease = { ...nextRelease, nav_status: "objects/status-id/nav-status.json" };
  await bucket.put(statusRelease.nav_status, JSON.stringify(status));
  await bucket.put("objects/third/release.json", JSON.stringify(statusRelease));
  await bucket.put("active.json", JSON.stringify({ current: "objects/third/release.json" }));
  const statusResponse = await runtime.dispatchFetch(statusUrl);
  assert.equal(statusResponse.status, 200);
  assert.equal(statusResponse.headers.get("content-type"), "application/json; charset=utf-8");
  assert.deepEqual(await statusResponse.json(), status);

  const unknown = await runtime.dispatchFetch(`${base}/v1/nav/SE0001184061.csv`);
  assert.equal(unknown.status, 404);
  await unknown.text();
});

test("the Worker serves fund data and portfolio histories", async (t) => {
  const runtime = new Miniflare(convertV4MiniflareOptions({
    name: "fondarkivet",
    modules: true,
    scriptPath: fileURLToPath(new URL("../src/fondarkivet/web/worker.js", import.meta.url)),
    compatibilityDate: "2026-11-23",
    r2Buckets: ["NAV_ARCHIVE"],
  }));
  t.after(() => runtime.dispose());
  const bucket = await runtime.getR2Bucket("NAV_ARCHIVE");
  const active = "objects/release-id/release.json";
  const release = {};
  await bucket.put("active.json", JSON.stringify({ current: active }));
  await bucket.put(active, JSON.stringify(release));

  const latestUrl = `${base}/v1/fund-data/latest.json`;
  const historyUrl = `${base}/v1/fund-data/${isin}.json`;
  const unpublished = await runtime.dispatchFetch(latestUrl);
  assert.equal(unpublished.status, 404);
  await unpublished.text();
  const portfolioIndexUrl = `${base}/v1/portfolios/index.json`;
  const unpublishedPortfolios = await runtime.dispatchFetch(portfolioIndexUrl);
  assert.equal(unpublishedPortfolios.status, 404);
  await unpublishedPortfolios.text();

  release.fund_data = {
    latest: "objects/latest-id/latest.json",
    histories: { [isin]: "objects/history-id/history.json" },
  };
  const fields = { management_fee: { value: "0.4" } };
  const latest = [{ isin, fields }];
  const history = { isin, fields: { management_fee: [fields.management_fee] }, events: [] };
  await bucket.put(release.fund_data.latest, JSON.stringify(latest));
  await bucket.put(release.fund_data.histories[isin], JSON.stringify(history));
  release.portfolios = {
    index: "objects/portfolio-index/index.json",
    histories: { "12345": "objects/portfolio-id/12345.json" },
  };
  const portfolio = { fund_id: "12345", observations: [{ date: "2025-12-31", assets_sek: 1000 }] };
  await bucket.put(release.portfolios.index, JSON.stringify({ [isin]: "12345" }));
  await bucket.put(release.portfolios.histories["12345"], JSON.stringify(portfolio));
  await bucket.put(active, JSON.stringify(release));

  const snapshot = await runtime.dispatchFetch(latestUrl);
  assert.equal(snapshot.headers.get("content-type"), "application/json; charset=utf-8");
  assert.deepEqual(await snapshot.json(), latest);
  assert.deepEqual(await (await runtime.dispatchFetch(historyUrl)).json(), history);
  const head = await runtime.dispatchFetch(historyUrl, { method: "HEAD" });
  assert.equal(head.status, 200);
  assert.equal(head.headers.get("etag"), '"history-id"');
  assert.equal(await head.text(), "");
  const cached = await runtime.dispatchFetch(historyUrl, {
    headers: { "If-None-Match": head.headers.get("etag") },
  });
  assert.equal(cached.status, 304);
  const unknown = await runtime.dispatchFetch(`${base}/v1/fund-data/SE0001184061.json`);
  assert.equal(unknown.status, 404);
  await unknown.text();
  assert.deepEqual(await (await runtime.dispatchFetch(portfolioIndexUrl)).json(), { [isin]: "12345" });
  assert.deepEqual(await (await runtime.dispatchFetch(`${base}/v1/portfolios/12345.json`)).json(), portfolio);
  const unknownPortfolio = await runtime.dispatchFetch(`${base}/v1/portfolios/99999.json`);
  assert.equal(unknownPortfolio.status, 404);
  await unknownPortfolio.text();
});
