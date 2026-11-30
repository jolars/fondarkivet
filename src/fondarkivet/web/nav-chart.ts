import { scaleLinear, scaleUtc } from "d3-scale";

export type Observation = [timestamp: number, nav: number];
const DAY = 24 * 60 * 60 * 1000;

function graphic<K extends keyof SVGElementTagNameMap>(
  name: K,
  attributes: Record<string, string | number>,
  text?: string,
) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
  if (text !== undefined) node.textContent = text;
  return node;
}

function nearestObservation(observations: Observation[], target: number) {
  let low = 0;
  let high = observations.length - 1;
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if (observations[middle][0] < target) low = middle + 1;
    else high = middle;
  }
  const previous = observations[low - 1];
  const current = observations[low];
  return previous && target - previous[0] < current[0] - target ? previous : current;
}

export function createChart(element: HTMLElement, label: string, locale: string) {
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });
  const month = new Intl.DateTimeFormat(locale, {
    month: "short", year: "numeric", timeZone: "UTC",
  });
  const day = new Intl.DateTimeFormat(locale, {
    day: "numeric", month: "short", timeZone: "UTC",
  });
  const nav = new Intl.NumberFormat(locale, { maximumFractionDigits: 8 });
  const axisValue = new Intl.NumberFormat(locale, { notation: "compact", maximumSignificantDigits: 5 });
  const svg = graphic("svg", { width: "100%", height: "100%", "aria-hidden": "true" });
  const tooltip = document.createElement("span");
  tooltip.className = "nav-tooltip";
  tooltip.hidden = true;
  element.replaceChildren(svg, tooltip);

  let series: Observation[] = [];
  function render() {
    const { clientWidth: width, clientHeight: height } = element;
    if (!series.length || width === 0 || height === 0) return;
    const left = 66;
    const right = width - 16;
    const top = 32;
    const bottom = height - 28;
    const first = series[0][0];
    const last = series.at(-1)![0];
    const single = first === last;
    const x = scaleUtc().domain(single ? [first - DAY, last + DAY] : [first, last]).range([left, right]);
    let min = series[0][1];
    let max = min;
    for (const [, nav] of series) {
      min = Math.min(min, nav);
      max = Math.max(max, nav);
    }
    const padding = (max - min) * 0.05 || Math.abs(min) * 0.01 || 1;
    const y = scaleLinear().domain([min - padding, max + padding]).nice(4).range([bottom, top]);
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.replaceChildren(graphic("text", { x: 0, y: 15, fill: "currentColor" }, label));

    for (const value of y.ticks(4)) {
      const row = y(value);
      svg.append(
        graphic("line", { x1: left, x2: right, y1: row, y2: row, stroke: "var(--border)" }),
        graphic("text", { x: left - 6, y: row, "text-anchor": "end", "dominant-baseline": "middle", fill: "currentColor" }, axisValue.format(value)),
      );
    }

    const tickDate = last - first < 150 * DAY ? day : month;
    const ticks = last - first < 2 * DAY
      ? [...new Set(series.map(([time]) => time))].map((time) => new Date(time))
      : x.ticks(Math.max(2, Math.floor((right - left) / 92))).filter((tick, index, all) =>
        index === 0 || tickDate.format(tick) !== tickDate.format(all[index - 1]),
      );
    for (const tick of ticks) {
      const column = x(tick);
      const anchor = column < left + 20 ? "start" : column > right - 30 ? "end" : "middle";
      svg.append(graphic("text", { x: column, y: bottom + 18, "text-anchor": anchor, fill: "currentColor" }, tickDate.format(tick)));
    }

    svg.append(single
      ? graphic("circle", { cx: x(first), cy: y(series[0][1]), r: 4, fill: "var(--accent)" })
      : graphic("polyline", {
        points: series.map(([time, value]) => `${x(time).toFixed(2)},${y(value).toFixed(2)}`).join(" "),
        fill: "none", stroke: "var(--accent)", "stroke-width": 2, "stroke-linejoin": "round",
      }),
    );
    const marker = graphic("circle", { r: 4, fill: "var(--accent)", visibility: "hidden" });
    svg.append(marker);
    function hideTooltip() {
      tooltip.hidden = true;
      marker.setAttribute("visibility", "hidden");
    }
    hideTooltip();
    svg.onpointerleave = hideTooltip;
    svg.onpointermove = (event) => {
      const bounds = svg.getBoundingClientRect();
      const offset = event.clientX - bounds.left;
      const vertical = event.clientY - bounds.top;
      if (offset < left || offset > right || vertical < top || vertical > bottom) {
        hideTooltip();
        return;
      }
      const [time, value] = nearestObservation(series, +x.invert(offset));
      marker.setAttribute("cx", x(time).toString());
      marker.setAttribute("cy", y(value).toString());
      marker.setAttribute("visibility", "visible");
      tooltip.textContent = `${date.format(time)} · ${nav.format(value)} SEK`;
      tooltip.hidden = false;
    };
  }

  new ResizeObserver(render).observe(element);
  return {
    draw(observations: Observation[]) {
      series = observations;
      render();
    },
  };
}
