import { csvParse } from "d3-dsv";
import { catalogPath, detailPath, explorerCopy, type Fund, type SortColumn } from "./explorer-copy";

const explorer = document.querySelector<HTMLElement>("#explorer")!;
const lang = explorer.dataset.lang as keyof typeof explorerCopy;
const copy = explorerCopy[lang];
const locale = lang === "sv" ? "sv-SE" : "en";
const byName = new Intl.Collator(locale, { numeric: true });
const valuationDate = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });
const navValue = new Intl.NumberFormat(locale, { maximumFractionDigits: 8 });
const feeValue = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 4 });
const count = new Intl.NumberFormat(locale);
const PAGE_SIZE = 30;

const search = document.querySelector<HTMLInputElement>("#fund-search")!;
const maximumFee = document.querySelector<HTMLInputElement>("#maximum-fee")!;
const maximumFeeValue = document.querySelector<HTMLOutputElement>("#maximum-fee-value")!;
const catalogStatus = document.querySelector("#catalog-status")!;
const catalogRetry = document.querySelector<HTMLButtonElement>("#catalog-retry")!;
const table = document.querySelector<HTMLElement>("#catalog-table")!;
const results = document.querySelector("#fund-results")!;
const sortButtons = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-sort]"));
const pagination = document.querySelector<HTMLElement>("#catalog-pages")!;
const pageRange = document.querySelector("#catalog-range")!;
const previous = document.querySelector<HTMLButtonElement>("#catalog-previous")!;
const next = document.querySelector<HTMLButtonElement>("#catalog-next")!;
const companyFilter = document.querySelector<HTMLDetailsElement>("#company-filter")!;
const companyOptions = document.querySelector<HTMLElement>("#company-options")!;
const companyCount = document.querySelector<HTMLElement>("#company-count")!;
const companyClear = document.querySelector<HTMLButtonElement>("#company-clear")!;

const companiesByHost = new Map([
  ["amf.fondlista.se", "AMF"],
  ["avanza.se", "Avanza Fonder"],
  ["carnegiefonder.se", "Carnegie Fonder"],
  ["danskeinvest.se", "Danske Invest"],
  ["dnbam.com", "DNB"],
  ["shb-be.fondlista.se", "Handelsbanken"],
  ["lf.fondlista.se", "Länsförsäkringar"],
  ["nordeafunds.com", "Nordea"],
  ["nordnet.dk", "Nordnet"],
  ["nordnet.fi", "Nordnet"],
  ["nordnet.no", "Nordnet"],
  ["nordnet.se", "Nordnet"],
  ["plusfonder.se", "PLUSfonder"],
  ["seb.se", "SEB"],
  ["spiltanfonder.se", "Spiltan Fonder"],
  ["storebrand.fondlista.se", "Storebrand"],
  ["swedbankrobur.fondlista.se", "Swedbank Robur"],
]);

let catalog: Array<Fund & { nav: number | null; fee: number | null; company: string }> = [];
const saved = history.state?.fundsBrowser;
const selectedCompanies = new Set<string>(saved?.companies ?? []);
let sort: SortColumn = saved?.sort ?? "name";
let ascending: boolean = saved?.ascending ?? true;
let page: number = saved?.page ?? 0;
search.value = saved?.query ?? "";

function fundCompany(fund: Fund) {
  // Some archive sources distribute data on behalf of a different company.
  if (fund.isin === "SE0004544823") return "IKC";
  if (fund.name.startsWith("Skandia ")) return "Skandia";
  const host = URL.parse(fund.source_url ?? "")?.hostname.replace(/^www\./, "");
  return (host && companiesByHost.get(host)) || copy.otherCompany;
}

function renderCompanies() {
  const companies = [...new Set(catalog.map((fund) => fund.company))].sort(byName.compare);
  for (const company of selectedCompanies) {
    if (!companies.includes(company)) selectedCompanies.delete(company);
  }
  companyOptions.replaceChildren(...companies.map((company) => {
    const label = document.createElement("label");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = company;
    checkbox.checked = selectedCompanies.has(company);
    label.append(checkbox, company);
    return label;
  }));
  companyFilter.hidden = companies.length === 0;
}

async function readLatestNavs() {
  const response = await fetch("/v1/nav/latest.csv");
  if (!response.ok) throw new Error(`Latest NAVs returned ${response.status}`);
  const rows = new Map<string, { nav: number; date: string; currency: string }>();
  for (const { isin, date, nav, currency } of csvParse(await response.text())) {
    const value = Number(nav);
    if (isin && date && currency && nav?.trim() && Number.isFinite(value)) rows.set(isin, { nav: value, date, currency });
  }
  return rows;
}

type FeeFields = Partial<Record<"ongoing_charges" | "transaction_costs" | "performance_fee", { value: string } | null>>;

async function readTotalFees() {
  const response = await fetch("/v1/fund-data/latest.json");
  if (!response.ok) throw new Error(`Fund data returned ${response.status}`);
  const funds: Array<{ isin: string; fields: FeeFields }> = await response.json();
  const fees = new Map<string, number>();
  for (const { isin, fields } of funds) {
    const ongoing = fields.ongoing_charges?.value;
    const transactions = fields.transaction_costs?.value;
    const performance = fields.performance_fee?.value ?? "0";
    if (!ongoing?.trim() || !transactions?.trim() || !performance.trim()) continue;
    const total = Number(ongoing) + Number(transactions) + Number(performance);
    if (Number.isFinite(total)) fees.set(isin, total);
  }
  return fees;
}

function renderRow(fund: (typeof catalog)[number]) {
  const row = document.createElement("tr");
  const name = document.createElement("th");
  name.scope = "row";
  const link = document.createElement("a");
  link.href = detailPath(lang, fund.isin);
  link.textContent = fund.name;
  name.append(link);
  row.append(name);
  const nav = row.insertCell();
  nav.className = "numeric";
  nav.textContent = fund.nav === null ? "—" : `${navValue.format(fund.nav)} ${fund.currency}`;
  const fee = row.insertCell();
  fee.className = "numeric";
  fee.textContent = fund.fee === null ? "—" : feeValue.format(fund.fee / 100);
  const dateCell = row.insertCell();
  if (fund.latest_date) {
    const date = document.createElement("time");
    date.dateTime = fund.latest_date;
    date.textContent = valuationDate.format(new Date(fund.latest_date));
    dateCell.append(date);
  } else {
    dateCell.textContent = "—";
  }
  row.insertCell().textContent = fund.isin;
  return row;
}

function showResults() {
  const query = search.value.trim().toLocaleLowerCase(locale);
  const feeLimit = maximumFee.valueAsNumber;
  const anyFee = maximumFee.value === maximumFee.max;
  const feeLabel = anyFee ? copy.anyFee : `≤ ${feeValue.format(feeLimit / 100)}`;
  maximumFeeValue.value = feeLabel;
  maximumFee.setAttribute("aria-valuetext", feeLabel);
  const matches = catalog.filter(({ name, isin, company, fee }) =>
    (!selectedCompanies.size || selectedCompanies.has(company))
      && (anyFee || (fee !== null && fee <= feeLimit + Number.EPSILON * Math.max(1, feeLimit)))
      && (name.toLocaleLowerCase(locale).includes(query) || isin.toLowerCase().includes(query)),
  );
  matches.sort((a, b) => {
    const left = a[sort];
    const right = b[sort];
    if (left == null || right == null) {
      if (left != null) return -1;
      if (right != null) return 1;
    }
    if (sort === "nav" && a.currency !== b.currency) {
      return byName.compare(a.currency, b.currency);
    }
    const order = typeof left === "number" && typeof right === "number"
      ? left - right
      : byName.compare(String(left), String(right));
    return (ascending ? order : -order) || byName.compare(a.name, b.name) || byName.compare(a.isin, b.isin);
  });

  page = Math.min(page, Math.max(0, Math.ceil(matches.length / PAGE_SIZE) - 1));
  const start = page * PAGE_SIZE;
  const end = Math.min(start + PAGE_SIZE, matches.length);
  results.replaceChildren(...matches.slice(start, end).map(renderRow));
  table.hidden = matches.length === 0;
  catalogStatus.textContent = catalog.length === 0 ? copy.emptyCatalog
    : copy.matches(matches.length, count.format(matches.length));
  pagination.hidden = matches.length <= PAGE_SIZE;
  pageRange.textContent = pagination.hidden ? "" : copy.pageRange(count.format(start + 1), count.format(end), count.format(matches.length));
  previous.setAttribute("aria-disabled", String(page === 0));
  next.setAttribute("aria-disabled", String(end === matches.length));

  for (const button of sortButtons) {
    const header = button.closest("th")!;
    if (button.dataset.sort === sort) header.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    else header.removeAttribute("aria-sort");
  }
  companyCount.hidden = selectedCompanies.size === 0;
  companyCount.textContent = `(${count.format(selectedCompanies.size)})`;
  companyClear.disabled = selectedCompanies.size === 0;
  history.replaceState({
    ...history.state,
    fundsBrowser: {
      query: search.value, sort, ascending, page,
      companies: [...selectedCompanies], maximumFee: anyFee ? null : maximumFee.value,
    },
  }, "");
}

async function loadCatalog() {
  catalogStatus.textContent = copy.catalogLoading;
  catalogRetry.hidden = true;
  try {
    const [response, latest, fees] = await Promise.all([
      fetch(catalogPath),
      readLatestNavs().catch(() => undefined),
      readTotalFees().catch(() => undefined),
    ]);
    if (!response.ok) throw new Error(`Catalog returned ${response.status}`);
    const funds: Fund[] = await response.json();
    catalog = funds.map((fund) => {
      const row = latest?.get(fund.isin);
      return {
        ...fund,
        nav: row && row.date === fund.latest_date && row.currency === fund.currency ? row.nav : null,
        fee: fees?.get(fund.isin) ?? null,
        company: fundCompany(fund),
      };
    });
  } catch {
    catalogStatus.textContent = copy.catalogError;
    catalogRetry.hidden = false;
    return;
  }
  search.disabled = false;
  const highestFee = catalog.reduce((highest, fund) => Math.max(highest, fund.fee ?? 0), 0);
  maximumFee.max = String((Math.ceil(highestFee * 100) + 1) / 100);
  maximumFee.value = saved?.maximumFee ?? maximumFee.max;
  maximumFee.disabled = !catalog.some((fund) => fund.fee !== null);
  renderCompanies();
  showResults();
}

const legacyIsin = new URLSearchParams(location.search).get("isin");
if (legacyIsin) {
  location.replace(detailPath(lang, legacyIsin));
} else {
  for (const input of [search, maximumFee]) {
    input.addEventListener("input", () => {
      page = 0;
      showResults();
    });
  }
  catalogRetry.addEventListener("click", () => void loadCatalog());
  companyOptions.addEventListener("change", (event) => {
    if (!(event.target instanceof HTMLInputElement)) return;
    const { checked, value } = event.target;
    if (checked) selectedCompanies.add(value);
    else selectedCompanies.delete(value);
    page = 0;
    showResults();
  });
  companyClear.addEventListener("click", () => {
    selectedCompanies.clear();
    for (const checkbox of companyOptions.querySelectorAll("input")) checkbox.checked = false;
    page = 0;
    showResults();
    companyFilter.querySelector("summary")?.focus();
  });
  companyFilter.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !companyFilter.open) return;
    companyFilter.open = false;
    companyFilter.querySelector("summary")?.focus();
  });
  document.addEventListener("click", (event) => {
    if (!event.composedPath().includes(companyFilter)) companyFilter.open = false;
  });
  for (const button of sortButtons) {
    button.addEventListener("click", () => {
      const column = button.dataset.sort as SortColumn;
      ascending = sort === column ? !ascending : column !== "nav" && column !== "latest_date";
      sort = column;
      page = 0;
      showResults();
    });
  }
  for (const [button, step] of [[previous, -1], [next, 1]] as const) {
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-disabled") === "true") return;
      page += step;
      showResults();
    });
  }
  explorer.hidden = false;
  void loadCatalog();
}
