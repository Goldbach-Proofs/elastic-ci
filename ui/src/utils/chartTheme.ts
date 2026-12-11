import type { EChartsCoreOption } from "echarts/core";

export const CHART_MONO_FONT = "ui-monospace, monospace";

export const CHART_COLORS = {
  tooltipBg: "#0e1722",
  tooltipBorder: "#2f435c",
  text: "#e6edf3",
  textSoft: "#c9d4e0",
  muted: "#8b9bb0",
  axisLine: "#253445",
  splitLine: "#1d2b3b",
  ok: "#22c55e",
  okBright: "#4ade80",
  info: "#38bdf8",
  infoSoft: "#7dd3fc",
  purple: "#c084fc",
  warn: "#f59e0b",
  warnBright: "#fbbf24",
  err: "#ef4444",
  errBright: "#f87171",
  slate: "#64748b",
} as const;

export function darkTooltip(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    trigger: "axis",
    backgroundColor: CHART_COLORS.tooltipBg,
    borderColor: CHART_COLORS.tooltipBorder,
    textStyle: { color: CHART_COLORS.text, fontSize: 12 },
    ...overrides,
  };
}

export function darkShadowAxisPointer(): Record<string, unknown> {
  return {
    type: "shadow",
    shadowStyle: { color: "rgba(56, 189, 248, 0.08)" },
  };
}

export function darkLegend(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    top: 0,
    right: 6,
    itemWidth: 11,
    itemHeight: 8,
    textStyle: { color: CHART_COLORS.muted, fontSize: 11 },
    ...overrides,
  };
}

export function darkCategoryXAxis(
  data: string[],
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  const labelOverrides = (overrides.axisLabel as Record<string, unknown> | undefined) || {};
  const rest = { ...overrides };
  delete rest.axisLabel;
  return {
    type: "category",
    data,
    axisLine: { lineStyle: { color: CHART_COLORS.axisLine } },
    axisTick: { show: false },
    axisLabel: {
      color: CHART_COLORS.muted,
      fontSize: 11,
      fontFamily: CHART_MONO_FONT,
      ...labelOverrides,
    },
    ...rest,
  };
}

export function darkValueYAxis(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const labelOverrides = (overrides.axisLabel as Record<string, unknown> | undefined) || {};
  const nameTextOverrides = (overrides.nameTextStyle as Record<string, unknown> | undefined) || {};
  const rest = { ...overrides };
  delete rest.axisLabel;
  delete rest.nameTextStyle;
  return {
    type: "value",
    nameGap: 10,
    nameTextStyle: { color: CHART_COLORS.muted, fontSize: 11, ...nameTextOverrides },
    axisLabel: {
      color: CHART_COLORS.muted,
      fontSize: 11,
      fontFamily: CHART_MONO_FONT,
      ...labelOverrides,
    },
    splitLine: { lineStyle: { color: CHART_COLORS.splitLine, type: "dashed" } },
    ...rest,
  };
}

export function darkMarkLine(
  formatter: string,
  value: number,
  color: string,
  axis: "x" | "y" = "y",
  labelColor?: string,
): Record<string, unknown> {
  return {
    silent: true,
    animation: false,
    symbol: "none",
    lineStyle: { color, type: "dashed", width: 1 },
    label: {
      formatter,
      color: labelColor || color,
      fontSize: 10,
      position: "insideEndTop",
    },
    data: [axis === "x" ? { xAxis: value } : { yAxis: value }],
  };
}

export function darkChartOption(option: Record<string, unknown>): EChartsCoreOption {
  return {
    backgroundColor: "transparent",
    ...option,
  } as EChartsCoreOption;
}
