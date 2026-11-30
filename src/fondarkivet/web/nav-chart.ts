import { LineChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { init, use } from "echarts/core";
import { SVGRenderer } from "echarts/renderers";

use([LineChart, GridComponent, TooltipComponent, SVGRenderer]);

export type Observation = [timestamp: number, nav: number];
const DAY = 24 * 60 * 60 * 1000;

export function createChart(element: HTMLElement, label: string, locale: string) {
  const chart = init(element);
  const style = getComputedStyle(element);
  const text = style.getPropertyValue("--text").trim();
  const accent = style.getPropertyValue("--accent").trim();
  const border = style.getPropertyValue("--border").trim();
  const background = style.getPropertyValue("--background").trim();
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });
  const month = new Intl.DateTimeFormat(locale, {
    month: "short", year: "numeric", timeZone: "UTC",
  });
  const day = new Intl.DateTimeFormat(locale, {
    day: "numeric", month: "short", timeZone: "UTC",
  });
  const nav = new Intl.NumberFormat(locale, { maximumFractionDigits: 8 });
  const resize = new ResizeObserver(() => {
    if (element.clientWidth > 0) chart.resize();
  });
  resize.observe(element);

  return {
    draw(observations: Observation[]) {
      const firstDate = observations[0][0];
      const lastDate = observations.at(-1)![0];
      const single = observations.length === 1;
      const tickDate = lastDate - firstDate < 180 * DAY ? day : month;
      chart.setOption({
        animation: false,
        useUTC: true,
        color: [accent],
        textStyle: { color: text },
        grid: { top: 32, right: 16, bottom: 8, left: 8, outerBoundsMode: "auto" },
        tooltip: {
          trigger: "axis",
          renderMode: "richText",
          backgroundColor: background,
          textStyle: { color: text },
          borderColor: border,
          formatter(params) {
            const point = Array.isArray(params) ? params[0] : params;
            if (!point) return "";
            const [timestamp, value] = point.value as Observation;
            return `${date.format(timestamp)}\n${nav.format(value)} SEK`;
          },
        },
        xAxis: {
          type: "time",
          min: single ? firstDate - DAY : null,
          max: single ? firstDate + DAY : null,
          minInterval: DAY,
          splitNumber: 4,
          axisLabel: {
            color: text,
            hideOverlap: true,
            formatter: (value: number) => tickDate.format(value),
          },
        },
        yAxis: {
          type: "value",
          name: label,
          nameTextStyle: { color: text, align: "left" },
          scale: true,
          axisLabel: { color: text, formatter: (value: number) => nav.format(value) },
          splitLine: { lineStyle: { color: border } },
        },
        series: [{ type: "line", showSymbol: single, data: observations }],
      });
    },
  };
}
