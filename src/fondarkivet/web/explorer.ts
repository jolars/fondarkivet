import { csvParseRows } from "d3-dsv";
import { catalogPath, explorerCopy } from "./explorer-copy";
import type { createChart, Observation } from "./nav-chart";

interface Fund {
  isin: string;
  name: string;
}

const explorer = document.querySelector<HTMLElement>("#explorer")!;
const lang = explorer.dataset.lang as keyof typeof explorerCopy;
const copy = explorerCopy[lang];
const locale = lang === "sv" ? "sv-SE" : "en";
const byName = new Intl.Collator(locale);
const valuationDate = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });
const navValue = new Intl.NumberFormat(locale, {
  style: "currency",
  currency: "SEK",
  maximumFractionDigits: 8,
});
const search = document.querySelector<HTMLInputElement>("#fund-search")!;
const catalogStatus = document.querySelector("#catalog-status")!;
const catalogRetry = document.querySelector<HTMLButtonElement>("#catalog-retry")!;
const results = document.querySelector("#fund-results")!;
const heading = document.querySelector<HTMLHeadingElement>("#fund-heading")!;
const historyStatus = document.querySelector("#history-status")!;
const historyRetry = document.querySelector<HTMLButtonElement>("#history-retry")!;
const summary = document.querySelector<HTMLElement>("#fund-summary")!;
const latestNav = document.querySelector("#latest-nav")!;
const latestDate = document.querySelector<HTMLTimeElement>("#latest-date")!;
const download = document.querySelector<HTMLAnchorElement>("#history-download")!;
const chartPanel = document.querySelector<HTMLElement>("#chart-panel")!;
const chartElement = document.querySelector<HTMLElement>("#nav-chart")!;
const rangeButtons = document.querySelectorAll<HTMLButtonElement>("[data-range]");
const languageLink = document.querySelector<HTMLAnchorElement>(".language-link")!;

let catalog: Fund[] = [];
let catalogReady = false;
let selectedIsin: string | null = null;
let pending: AbortController | undefined;
let history: Observation[] = [];
let chart: ReturnType<typeof createChart> | undefined;

function selectionUrl(base: string, isin: string | null) {
  const url = new URL(base, location.href);
  if (isin) url.searchParams.set("isin", isin);
  else url.searchParams.delete("isin");
  return url;
}

function markSelection() {
  for (const link of results.querySelectorAll<HTMLAnchorElement>("a")) {
    if (link.dataset.isin === selectedIsin) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
  }
}

function showResults() {
  const query = search.value.trim().toLocaleLowerCase(locale);
  const matches = catalog.filter(({ name, isin }) =>
    name.toLocaleLowerCase(locale).includes(query) || isin.toLowerCase().includes(query),
  );
  const items = matches.map(({ isin, name }) => {
    const link = document.createElement("a");
    link.href = selectionUrl(location.href, isin).href;
    link.dataset.isin = isin;
    link.textContent = `${name} · ${isin}`;
    const item = document.createElement("li");
    item.append(link);
    return item;
  });
  results.replaceChildren(...items);
  catalogStatus.textContent = catalog.length === 0 ? copy.emptyCatalog : matches.length ? "" : copy.noMatches;
  markSelection();
}

async function loadCatalog() {
  catalogStatus.textContent = copy.catalogLoading;
  catalogRetry.hidden = true;
  try {
    const response = await fetch(catalogPath);
    if (!response.ok) throw new Error(`Catalog returned ${response.status}`);
    const funds: Fund[] = await response.json();
    catalog = funds.sort((a, b) => byName.compare(a.name, b.name) || a.isin.localeCompare(b.isin));
  } catch {
    catalogStatus.textContent = copy.catalogError;
    catalogRetry.hidden = false;
    return;
  }
  catalogReady = true;
  search.disabled = false;
  showResults();
  void showSelection();
}

function parseHistory(text: string): Observation[] {
  const [columns, ...rows] = csvParseRows(text);
  const dateColumn = columns?.indexOf("date") ?? -1;
  const navColumn = columns?.indexOf("nav") ?? -1;
  if (dateColumn < 0 || navColumn < 0) throw new Error("History is missing required columns");

  return rows.map((row): Observation => {
    const timestamp = Date.parse(row[dateColumn]);
    const value = Number(row[navColumn]);
    if (!Number.isFinite(timestamp) || !row[navColumn]?.trim() || !Number.isFinite(value)) {
      throw new Error("Invalid NAV observation");
    }
    return [timestamp, value];
  });
}

function drawRange(range: string) {
  let visible = history;
  if (range === "year") {
    const cutoff = new Date(history.at(-1)![0]);
    const month = cutoff.getUTCMonth();
    cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 1);
    if (cutoff.getUTCMonth() !== month) cutoff.setUTCDate(0);
    visible = history.filter(([date]) => date >= cutoff.getTime());
  }
  chart?.draw(visible);
  for (const button of rangeButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.range === range));
  }
}

async function showSelection(focusDetails = false) {
  if (!catalogReady) return;
  pending?.abort();
  const isin = new URLSearchParams(location.search).get("isin")?.trim().toUpperCase();
  const fund = catalog.find((entry) => entry.isin === isin);
  selectedIsin = fund?.isin ?? null;
  languageLink.href = selectionUrl(languageLink.href, selectedIsin).href;
  markSelection();
  heading.textContent = fund ? `${fund.name} · ${fund.isin}` : copy.historyTitle;
  summary.hidden = chartPanel.hidden = download.hidden = historyRetry.hidden = true;
  if (!fund) {
    historyStatus.textContent = isin ? copy.unknown : copy.choose;
    return;
  }

  if (focusDetails) heading.focus();
  pending = new AbortController();
  const { signal } = pending;
  const url = `/v1/nav/${encodeURIComponent(fund.isin)}.csv`;
  historyStatus.textContent = copy.historyLoading;
  try {
    const response = await fetch(url, { signal });
    if (!response.ok) throw new Error(`History returned ${response.status}`);
    const observations = parseHistory(await response.text());
    if (signal.aborted) return;
    download.href = url;
    download.hidden = false;
    const latest = observations.at(-1);
    if (!latest) {
      historyStatus.textContent = copy.emptyHistory;
      return;
    }
    const [date, value] = latest;
    latestNav.textContent = navValue.format(value);
    latestDate.dateTime = new Date(date).toISOString().slice(0, 10);
    latestDate.textContent = valuationDate.format(date);
    summary.hidden = false;

    const { createChart } = await import("./nav-chart");
    if (signal.aborted) return;
    history = observations;
    chartPanel.hidden = false;
    chart ??= createChart(chartElement, copy.nav, locale);
    chartElement.setAttribute("aria-label", `${copy.nav} · ${fund.name}`);
    drawRange("all");
    historyStatus.textContent = "";
  } catch {
    if (signal.aborted) return;
    chartPanel.hidden = true;
    historyStatus.textContent = copy.historyError;
    historyRetry.hidden = false;
  }
}

search.addEventListener("input", showResults);
catalogRetry.addEventListener("click", () => void loadCatalog());
historyRetry.addEventListener("click", () => void showSelection());
window.addEventListener("popstate", () => void showSelection());
results.addEventListener("click", (event) => {
  const link = (event.target as Element).closest<HTMLAnchorElement>("a[data-isin]");
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  if (link.href !== location.href) window.history.pushState(null, "", link.href);
  void showSelection(matchMedia("(max-width: 54.99rem)").matches);
});
for (const button of rangeButtons) {
  button.addEventListener("click", () => drawRange(button.dataset.range!));
}

explorer.hidden = false;
void loadCatalog();
