export const explorerCopy = {
  en: {
    title: "Explore funds",
    description: "Search by fund name or ISIN and see the latest published net asset values.",
    columns: { name: "Fund", isin: "ISIN", nav: "NAV", fee: "Total fee", latest_date: "Valuation date" },
    feeDescription: "Ongoing charges plus transaction costs and any reported performance fee. Entry and exit fees are excluded.",
    matches: (total: number, label: string) => total === 1 ? "1 result" : `${label} results`,
    previousPage: "Previous",
    nextPage: "Next",
    pageRange: (start: string, end: string, total: string) => `${start}–${end} of ${total}`,
    back: "Back to funds",
    detailNoScript: "Enable JavaScript to view the fund’s NAV and chart.",
    search: "Search by fund name or ISIN",
    company: "Fund company",
    otherCompany: "Other",
    clearCompanies: "Clear selection",
    maximumFee: "Max total fee",
    anyFee: "Any fee",
    catalog: "Fund share classes",
    catalogLoading: "Loading fund catalog…",
    catalogError: "Could not load the fund catalog.",
    emptyCatalog: "The archive has no fund share classes yet.",
    historyTitle: "NAV history",
    unknown: "This ISIN is missing from the archive. Search for another share class.",
    historyLoading: "Loading NAV history…",
    historyError: "Could not load the NAV history.",
    chartError: "Could not display the chart. The history table is available below.",
    emptyHistory: "No NAV observations are available for this share class.",
    retry: "Try again",
    latest: "Latest NAV",
    date: "Valuation date",
    nav: "NAV",
    range: "Date range",
    all: "Full history",
    year: "1 year",
    download: "Download CSV",
    table: "View NAV history as a table",
    portfolio: "Fund portfolio",
    portfolioDate: "Quarter end",
    fundAssets: "Fund net assets",
    largestHoldings: "Largest holdings",
    holding: "Holding",
    weight: "Share of net assets",
    earlier: "Older observations",
    later: "Newer observations",
    rows: (start: string, end: string, total: string) => `Observations ${start}–${end} of ${total}`,
    noScript: "Enable JavaScript to use the explorer. The fund catalog is also available as JSON.",
  },
  sv: {
    title: "Utforska fonder",
    description: "Sök på fondnamn eller ISIN och se de senaste publicerade andelskurserna.",
    columns: { name: "Fond", isin: "ISIN", nav: "Andelskurs", fee: "Total avgift", latest_date: "Värderingsdatum" },
    feeDescription: "Löpande avgifter plus transaktionskostnader och eventuell rapporterad prestationsbaserad avgift. Insättnings- och uttagsavgifter ingår inte.",
    matches: (total: number, label: string) => total === 1 ? "1 träff" : `${label} träffar`,
    previousPage: "Föregående",
    nextPage: "Nästa",
    pageRange: (start: string, end: string, total: string) => `${start}–${end} av ${total}`,
    back: "Tillbaka till fondlistan",
    detailNoScript: "Aktivera JavaScript för att se fondens andelskurser och diagram.",
    search: "Sök på fondnamn eller ISIN",
    company: "Fondbolag",
    otherCompany: "Övriga",
    clearCompanies: "Rensa val",
    maximumFee: "Maxavgift",
    anyFee: "Alla avgifter",
    catalog: "Andelsklasser",
    catalogLoading: "Läser in fondkatalogen…",
    catalogError: "Det gick inte att läsa in fondkatalogen.",
    emptyCatalog: "Det finns ännu inga andelsklasser i arkivet.",
    historyTitle: "Kurshistorik",
    unknown: "Detta ISIN finns inte i arkivet. Sök efter en annan andelsklass.",
    historyLoading: "Läser in kurshistoriken…",
    historyError: "Det gick inte att läsa in kurshistoriken.",
    chartError: "Det gick inte att visa diagrammet. Kurshistoriken finns i tabellen nedan.",
    emptyHistory: "Det finns inga andelskurser för denna andelsklass.",
    retry: "Försök igen",
    latest: "Senaste andelskurs",
    date: "Värderingsdatum",
    nav: "Andelskurs",
    range: "Tidsperiod",
    all: "Hela historiken",
    year: "1 år",
    download: "Ladda ner CSV",
    table: "Visa kurshistoriken som tabell",
    portfolio: "Fondens portfölj",
    portfolioDate: "Kvartalsslut",
    fundAssets: "Fondförmögenhet",
    largestHoldings: "Största innehav",
    holding: "Innehav",
    weight: "Andel av fondförmögenheten",
    earlier: "Äldre kurser",
    later: "Nyare kurser",
    rows: (start: string, end: string, total: string) => `Kurser ${start}–${end} av ${total}`,
    noScript: "Aktivera JavaScript för att utforska fonder. Fondkatalogen finns även som JSON.",
  },
};

export const catalogPath = "/v1/funds.json";

export interface Fund {
  isin: string;
  name: string;
  currency: string;
  latest_date: string | null;
  source_url?: string;
}

export const sortColumns = ["name", "nav", "fee", "latest_date", "isin"] as const;
export type SortColumn = typeof sortColumns[number];

export function fundsPath(lang: keyof typeof explorerCopy) {
  return lang === "sv" ? "/sv/fonder/" : "/en/funds/";
}

export function detailPath(lang: keyof typeof explorerCopy, isin?: string) {
  const path = `${fundsPath(lang)}detail/`;
  return isin ? `${path}?isin=${encodeURIComponent(isin)}` : path;
}
