import { csvParseRows } from "d3-dsv";
import { catalogPath, detailPath, explorerCopy, type Fund } from "./explorer-copy";
import type { createChart, Observation } from "./nav-chart";

const details = document.querySelector<HTMLElement>("#fund-details")!;
const lang = details.dataset.lang as keyof typeof explorerCopy;
const copy = explorerCopy[lang];
const locale = lang === "sv" ? "sv-SE" : "en";
const valuationDate = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });
let navValue: Intl.NumberFormat;
const count = new Intl.NumberFormat(locale);
const PAGE_SIZE = 25;
const heading = document.querySelector<HTMLHeadingElement>("#fund-heading")!;
const isinLabel = document.querySelector<HTMLElement>("#fund-isin")!;
const historyStatus = document.querySelector("#history-status")!;
const historyRetry = document.querySelector<HTMLButtonElement>("#history-retry")!;
const summary = document.querySelector<HTMLElement>("#fund-summary")!;
const latestNav = document.querySelector("#latest-nav")!;
const latestDate = document.querySelector<HTMLTimeElement>("#latest-date")!;
const download = document.querySelector<HTMLAnchorElement>("#history-download")!;
const chartElement = document.querySelector<HTMLElement>("#nav-chart")!;
const tableBody = document.querySelector("#history-table tbody")!;
const tableStatus = document.querySelector("#table-status")!;
const tableControls = document.querySelector<HTMLElement>("#table-controls")!;
const newer = document.querySelector<HTMLButtonElement>("#table-newer")!;
const older = document.querySelector<HTMLButtonElement>("#table-older")!;
const rangeButtons = document.querySelectorAll<HTMLButtonElement>("[data-range]");
const languageLink = document.querySelector<HTMLAnchorElement>(".language-link")!;

const isin = new URLSearchParams(location.search).get("isin")?.trim().toUpperCase();
let history: Observation[] = [];
let visibleHistory: Observation[] = [];
let tableOffset = 0;
let chart: ReturnType<typeof createChart> | undefined;

interface PortfolioObservation {
  date: string;
  assets_sek: number;
  holdings: { name: string; weight_pct: number }[];
  source_url: string;
}

async function loadPortfolio(isin: string) {
  const indexResponse = await fetch("/v1/portfolios/index.json");
  if (!indexResponse.ok) return;
  const index: Record<string, string> = await indexResponse.json();
  const id = index[isin];
  if (!id || !/^[0-9]+$/.test(id)) return;
  const response = await fetch(`/v1/portfolios/${id}.json`);
  if (!response.ok) return;
  const { observations }: { observations: PortfolioObservation[] } = await response.json();
  if (!observations?.length) return;

  const section = document.querySelector<HTMLElement>("#fund-portfolio")!;
  const quarters = section.querySelector<HTMLSelectElement>("#portfolio-date")!;
  const holdings = section.querySelector<HTMLTableElement>("#portfolio-holdings")!;
  const assets = section.querySelector("#fund-assets")!;
  const source = section.querySelector<HTMLAnchorElement>("#portfolio-source")!;
  const value = new Intl.NumberFormat(locale, { style: "currency", currency: "SEK", maximumFractionDigits: 0 });
  const weight = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 2 });
  const byDate = new Map(observations.map((observation) => [observation.date, observation]));
  const dates = [...byDate.keys()].sort().reverse();
  quarters.replaceChildren(...dates.map((day) => new Option(valuationDate.format(Date.parse(day)), day)));

  function renderPortfolio() {
    const observation = byDate.get(quarters.value)!;
    assets.textContent = value.format(observation.assets_sek);
    source.href = observation.source_url;
    const rows = observation.holdings.map((holding) => {
      const row = document.createElement("tr");
      row.insertCell().textContent = holding.name;
      row.insertCell().textContent = weight.format(holding.weight_pct / 100);
      return row;
    });
    holdings.tBodies[0].replaceChildren(...rows);
    holdings.hidden = !rows.length;
  }

  quarters.onchange = renderPortfolio;
  renderPortfolio();
  section.hidden = false;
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

function renderTable() {
  const total = visibleHistory.length;
  const end = Math.min(tableOffset + PAGE_SIZE, total);
  const rows = [];
  for (let offset = tableOffset; offset < end; offset++) {
    const [date, nav] = visibleHistory[total - offset - 1];
    const row = document.createElement("tr");
    const dateCell = row.insertCell();
    const time = document.createElement("time");
    time.dateTime = new Date(date).toISOString().slice(0, 10);
    time.textContent = valuationDate.format(date);
    dateCell.append(time);
    row.insertCell().textContent = navValue.format(nav);
    rows.push(row);
  }
  tableBody.replaceChildren(...rows);
  tableStatus.textContent = copy.rows(count.format(tableOffset + 1), count.format(end), count.format(total));
  tableControls.hidden = total <= PAGE_SIZE;
  newer.setAttribute("aria-disabled", String(tableOffset === 0));
  older.setAttribute("aria-disabled", String(end === total));
}

function drawRange(range: string) {
  visibleHistory = history;
  if (range === "year") {
    const cutoff = new Date(history.at(-1)![0]);
    const month = cutoff.getUTCMonth();
    cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 1);
    if (cutoff.getUTCMonth() !== month) cutoff.setUTCDate(0);
    visibleHistory = history.filter(([date]) => date >= cutoff.getTime());
  }
  tableOffset = 0;
  renderTable();
  chart?.draw(visibleHistory);
  for (const button of rangeButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.range === range));
  }
}

async function loadDetails() {
  if (!isin || !/^[A-Z]{2}[A-Z0-9]{9}[0-9]$/.test(isin)) {
    historyStatus.textContent = copy.unknown;
    return;
  }
  const alternate = detailPath(lang === "sv" ? "en" : "sv", isin);
  languageLink.href = alternate;
  document.querySelector<HTMLLinkElement>(`link[rel="alternate"][hreflang="${languageLink.hreflang}"]`)!.href = alternate;
  document.querySelector<HTMLLinkElement>('link[rel="canonical"]')!.href = detailPath(lang, isin);

  historyRetry.hidden = true;
  historyStatus.textContent = copy.historyLoading;
  const url = `/v1/nav/${isin}.csv`;
  let observations;
  let fund: Fund | undefined;
  try {
    const catalogResponse = await fetch(catalogPath);
    if (!catalogResponse.ok) throw new Error(`Catalog returned ${catalogResponse.status}`);
    const catalog: Fund[] = await catalogResponse.json();
    fund = catalog.find((entry) => entry.isin === isin);
    if (!fund) {
      historyStatus.textContent = copy.unknown;
      return;
    }
    heading.textContent = fund.name;
    document.title = `${fund.name} | Fondarkivet`;
    isinLabel.textContent = `ISIN · ${fund.isin}`;
    isinLabel.hidden = false;
    void loadPortfolio(isin).catch(() => {});
    const response = await fetch(url);
    if (!response.ok) throw new Error(`History returned ${response.status}`);
    observations = parseHistory(await response.text());
    navValue = new Intl.NumberFormat(locale, {
      style: "currency",
      currency: fund.currency,
      currencyDisplay: "code",
      maximumFractionDigits: 8,
    });
  } catch {
    historyStatus.textContent = copy.historyError;
    historyRetry.hidden = false;
    return;
  }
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
  history = observations;
  drawRange("all");
  chartElement.hidden = false;
  summary.hidden = false;
  historyStatus.textContent = "";

  try {
    const { createChart } = await import("./nav-chart");
    const label = `${copy.nav} (${fund.currency})`;
    chart ??= createChart(chartElement, label, locale, navValue);
    chartElement.setAttribute("aria-label", `${label} · ${fund.name}`);
    chart.draw(visibleHistory);
  } catch {
    chartElement.hidden = true;
    historyStatus.textContent = copy.chartError;
  }
}

historyRetry.addEventListener("click", () => void loadDetails());
for (const button of rangeButtons) {
  button.addEventListener("click", () => drawRange(button.dataset.range!));
}
for (const [button, step] of [[newer, -PAGE_SIZE], [older, PAGE_SIZE]] as const) {
  button.addEventListener("click", () => {
    if (button.getAttribute("aria-disabled") === "true") return;
    tableOffset += step;
    renderTable();
  });
}

details.hidden = false;
void loadDetails();
