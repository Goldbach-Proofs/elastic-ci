<script setup lang="ts">
import { computed } from "vue";
import type { EChartsCoreOption } from "echarts/core";
import { BarChart3, Clock, Cpu, Crosshair } from "lucide-vue-next";
import EChart from "./EChart.vue";
import type { AdminWorkloadAnalytics, WorkloadScatterPoint } from "../api";
import {
  CHART_COLORS,
  CHART_MONO_FONT,
  darkCategoryXAxis,
  darkChartOption,
  darkLegend,
  darkMarkLine,
  darkShadowAxisPointer,
  darkTooltip,
  darkValueYAxis,
} from "../utils/chartTheme";
import { fmtMemMb, fmtMs, fmtPct } from "../utils/format";

const props = defineProps<{
  analytics: AdminWorkloadAnalytics | null;
}>();

const emit = defineEmits<{
  (e: "open-job", jobId: string): void;
}>();

function fmtInt(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

function fmtHours(h: number): string {
  if (h >= 100) return `${h.toFixed(0)}h`;
  if (h >= 10) return `${h.toFixed(1)}h`;
  return `${h.toFixed(2)}h`;
}

const stageSegments = computed(() => {
  const sc = props.analytics?.stage_compute_24h;
  if (!sc || sc.total_worker_hours <= 0) return [];
  const tot = sc.total_worker_hours;
  const items = [
    { key: "compile", label: "用户提交编译", hours: sc.compile_hours, color: "#38bdf8", extra: "" },
    { key: "replay", label: "Leck 内核重放", hours: sc.replay_hours, color: "#c084fc", extra: "" },
    {
      key: "dep",
      label: "冷依赖补编",
      hours: sc.dep_compile_hours,
      color: "#f59e0b",
      extra: sc.dep_compile_jobs > 0 ? ` · 触发 ${fmtInt(sc.dep_compile_jobs)} 单` : "",
    },
    {
      key: "other",
      label: "缓存拉取 / 准备",
      hours: Number((sc.cache_fetch_hours + sc.other_hours).toFixed(2)),
      color: "#64748b",
      extra: "",
    },
  ];
  const rawSum = items.reduce((acc, it) => acc + Math.max(0, it.hours), 0) || 1;
  return items.map((it) => ({
    ...it,
    pct: (Math.max(0, it.hours) / tot) * 100,
    barPct: (Math.max(0, it.hours) / rawSum) * 100,
  }));
});

const hasBinsData = computed(() =>
  (props.analytics?.duration_bins_24h || []).some((b) => b.jobs > 0),
);

const durationBinsChartOption = computed<EChartsCoreOption>(() => {
  const bins = props.analytics?.duration_bins_24h || [];
  const labels = bins.map((b) => b.label);
  const jobs = bins.map((b) => b.jobs);
  const compH = bins.map((b) => b.compile_hours);
  const repH = bins.map((b) => b.replay_hours);
  const depH = bins.map((b) => b.dep_hours);
  const othH = bins.map((b) => b.other_hours);

  return darkChartOption({
    animationDuration: 240,
    grid: { top: 40, left: 54, right: 56, bottom: 26 },
    tooltip: darkTooltip({
      axisPointer: darkShadowAxisPointer(),
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [];
        if (!list.length) return "";
        const idx = Number((list[0] as { dataIndex?: number }).dataIndex ?? 0);
        const b = bins[idx];
        if (!b) return "";
        const totH = props.analytics?.total_worker_hours_24h || 0;
        const share = totH > 0 ? `${((b.worker_hours / totH) * 100).toFixed(1)}%` : "-";
        return [
          `<div style="font-family:var(--mono);margin-bottom:4px;color:#94a3b8">耗时区间：${b.label}</div>`,
          `<div>作业单数：<b>${fmtInt(b.jobs)}</b> 单</div>`,
          `<div>消耗机时：<b>${fmtHours(b.worker_hours)}</b>（占全集群 <b>${share}</b>）</div>`,
          `<div style="color:#38bdf8">● 编译：${fmtHours(b.compile_hours)}</div>`,
          `<div style="color:#c084fc">● Leck 重放：${fmtHours(b.replay_hours)}</div>`,
          `<div style="color:#f59e0b">● 冷依赖：${fmtHours(b.dep_hours)}</div>`,
          `<div style="color:#94a3b8">● 拉取/其他：${fmtHours(b.other_hours)}</div>`,
        ].join("");
      },
    }),
    legend: darkLegend(),
    xAxis: darkCategoryXAxis(labels, { axisLabel: { color: CHART_COLORS.textSoft } }),
    yAxis: [
      darkValueYAxis({ name: "单数" }),
      darkValueYAxis({
        name: "机时 (h)",
        nameTextStyle: { color: CHART_COLORS.info },
        axisLabel: { color: CHART_COLORS.infoSoft },
        splitLine: { show: false },
      }),
    ],
    series: [
      {
        name: "单数",
        type: "bar",
        yAxisIndex: 0,
        barMaxWidth: 24,
        barGap: "18%",
        itemStyle: { color: "rgba(148, 163, 184, 0.28)", borderColor: CHART_COLORS.slate, borderWidth: 1, borderRadius: [3, 3, 0, 0] },
        data: jobs,
      },
      { name: "编译机时", type: "bar", yAxisIndex: 1, stack: "hours", barMaxWidth: 24, itemStyle: { color: CHART_COLORS.info }, data: compH },
      { name: "重放机时", type: "bar", yAxisIndex: 1, stack: "hours", barMaxWidth: 24, itemStyle: { color: CHART_COLORS.purple }, data: repH },
      { name: "冷依赖机时", type: "bar", yAxisIndex: 1, stack: "hours", barMaxWidth: 24, itemStyle: { color: CHART_COLORS.warn }, data: depH },
      { name: "其他机时", type: "bar", yAxisIndex: 1, stack: "hours", barMaxWidth: 24, itemStyle: { color: CHART_COLORS.slate, borderRadius: [3, 3, 0, 0] }, data: othH },
    ],
  });
});

interface ScatterDatum {
  value: [number, number];
  pt: WorkloadScatterPoint;
}

const scatterChartOption = computed<EChartsCoreOption>(() => {
  const pts = props.analytics?.scatter_points_24h || [];
  const accepted: ScatterDatum[] = [];
  const rejected: ScatterDatum[] = [];
  const errored: ScatterDatum[] = [];

  for (const pt of pts) {
    const durSec = Math.max(0.5, pt.total_ms / 1000);
    const memGib = Number(((pt.peak_mem_mb || 0) / 1024).toFixed(2));
    const item: ScatterDatum = { value: [durSec, memGib], pt };
    if (pt.verdict === "accepted") accepted.push(item);
    else if (pt.verdict === "rejected") rejected.push(item);
    else errored.push(item);
  }

  const fmtLogSec = (v: number): string => {
    if (v < 60) return `${Math.round(v)}s`;
    if (v < 3600) return `${Math.round(v / 60)}m`;
    return `${(v / 3600).toFixed(v % 3600 === 0 ? 0 : 1)}h`;
  };

  return darkChartOption({
    animation: false,
    grid: { top: 38, left: 54, right: 22, bottom: 32 },
    tooltip: darkTooltip({
      trigger: "item",
      formatter: (params: unknown) => {
        const d = (params as { data?: ScatterDatum })?.data;
        if (!d?.pt) return "";
        const p = d.pt;
        const vColor = p.verdict === "accepted" ? "#4ade80" : p.verdict === "rejected" ? "#fbbf24" : "#f87171";
        return [
          `<div style="font-family:var(--mono);color:#38bdf8;margin-bottom:3px">${p.job_id}</div>`,
          `<div style="font-family:var(--mono);font-size:11px;color:#cbd5e1;margin-bottom:4px">${p.task_id || "-"} (${p.file_count}f)</div>`,
          `<div>结果：<b style="color:${vColor}">${p.verdict}</b>${p.error_code ? ` · <span style="color:#f87171">${p.error_code}</span>` : ""}${p.submitter ? ` · @${p.submitter}` : ""}</div>`,
          `<div>总耗时：<b>${fmtMs(p.total_ms)}</b>（编译 ${fmtMs(p.compile_ms)} / 重放 ${fmtMs(p.leck_replay_ms)}）</div>`,
          `<div>峰值内存：<b>${fmtMemMb(p.peak_mem_mb)}</b></div>`,
          `<div style="color:#8b9bb0;font-size:11px;margin-top:3px">点击圆点可直接打开作业详情与日志</div>`,
        ].join("");
      },
    }),
    legend: darkLegend({ itemWidth: 10, itemHeight: 10 }),
    xAxis: {
      type: "log",
      logBase: 10,
      min: 1,
      name: "耗时（对数）",
      nameLocation: "middle",
      nameGap: 20,
      nameTextStyle: { color: CHART_COLORS.muted, fontSize: 11 },
      axisLine: { lineStyle: { color: CHART_COLORS.axisLine } },
      axisLabel: {
        color: CHART_COLORS.muted,
        fontSize: 11,
        fontFamily: CHART_MONO_FONT,
        formatter: (val: number) => fmtLogSec(val),
      },
      splitLine: { lineStyle: { color: CHART_COLORS.splitLine, type: "dashed" } },
    },
    yAxis: darkValueYAxis({
      name: "峰值内存 (GiB)",
      min: 0,
      nameTextStyle: { padding: [0, 0, 0, 18] },
    }),
    series: [
      {
        name: `通过 (${accepted.length})`,
        type: "scatter",
        symbolSize: (val: number[]) => (val[0] >= 600 ? 9 : val[0] >= 60 ? 6 : 4),
        itemStyle: { color: "rgba(34, 197, 94, 0.72)" },
        markLine: darkMarkLine("10m 重型线", 600, "rgba(251, 191, 36, 0.55)", "x", CHART_COLORS.warnBright),
        data: accepted,
      },
      {
        name: `拒绝 (${rejected.length})`,
        type: "scatter",
        symbolSize: (val: number[]) => (val[0] >= 600 ? 10 : 6),
        itemStyle: { color: "rgba(245, 158, 11, 0.85)" },
        data: rejected,
      },
      {
        name: `异常 (${errored.length})`,
        type: "scatter",
        symbolSize: 9,
        itemStyle: { color: "rgba(248, 113, 113, 0.92)", borderColor: "#fecaca", borderWidth: 1 },
        data: errored,
      },
    ],
  });
});

function onScatterClick(params: unknown) {
  const jobId = (params as { data?: ScatterDatum })?.data?.pt?.job_id;
  if (jobId) {
    emit("open-job", jobId);
  }
}
</script>

<template>
  <div v-if="!analytics" class="card">
    <div class="empty-hint">正在加载 24h 算力与耗时剖析数据...</div>
  </div>

  <div v-else>
    <!-- #3a: 24h Four-Stage Worker-Hours Stacked Bar -->
    <div class="card">
      <div class="row-between" style="margin-bottom: 10px; flex-wrap: wrap; gap: 8px">
        <h3 style="margin: 0"><Cpu :size="15" />24h 四阶段算力构成（按真实机时占比）</h3>
        <span class="sub mono" style="margin: 0">
          共 {{ fmtInt(analytics.total_jobs_24h) }} 单 · 累计消耗 <b>{{ fmtHours(analytics.total_worker_hours_24h) }}</b> 机时
        </span>
      </div>

      <div v-if="!stageSegments.length" class="empty-hint">近 24 小时暂无已完成作业耗时数据</div>
      <div v-else class="storage-section">
        <div class="storage-bar-track">
          <div
            v-for="seg in stageSegments"
            :key="seg.key"
            class="storage-seg"
            :style="{ width: seg.barPct + '%', background: seg.color }"
            :title="`${seg.label}: ${fmtHours(seg.hours)} (${seg.pct.toFixed(1)}%)`"
          ></div>
        </div>
        <div class="storage-legend">
          <span v-for="seg in stageSegments" :key="`leg-${seg.key}`" class="storage-legend-item">
            <span class="storage-dot" :style="{ background: seg.color }"></span>
            {{ seg.label }} {{ fmtHours(seg.hours) }} ({{ seg.pct.toFixed(1) }}%){{ seg.extra }}
          </span>
        </div>
      </div>
    </div>

    <!-- #3b: 4-Tier Stratified Workload Latency Table -->
    <div class="card mt">
      <div class="row-between" style="margin-bottom: 8px; flex-wrap: wrap; gap: 8px">
        <h3 style="margin: 0"><Clock :size="15" />24h 按作业量级分层剖析（不再被小单淹没）</h3>
        <span class="sub" style="margin: 0">将题面检查、常规小证明、中型证明与重型大证书(≥10m)拆开统计</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>作业量级</th>
              <th>单数</th>
              <th>消耗机时 / 算力占比</th>
              <th>编译 / 重放机时</th>
              <th>P50 / P90 / Max 耗时</th>
              <th>峰值内存 P90 / Max</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="wc in analytics.workload_classes_24h" :key="wc.key">
              <td>
                <span class="badge" :class="wc.key === 'heavy_cert' ? 'b-warn' : wc.key === 'statement' ? 'b-muted' : 'b-info'">
                  {{ wc.label }}
                </span>
              </td>
              <td class="mono">{{ fmtInt(wc.jobs) }}</td>
              <td class="mono">
                <b>{{ fmtHours(wc.worker_hours) }}</b>
                <span class="sub" style="margin-left: 6px">({{ fmtPct(wc.worker_hours_share) }})</span>
              </td>
              <td class="mono">
                <span style="color: #38bdf8">{{ fmtHours(wc.compile_hours) }}</span>
                <span style="color: var(--muted)"> / </span>
                <span style="color: #c084fc">{{ fmtHours(wc.replay_hours) }}</span>
              </td>
              <td class="mono">
                {{ fmtMs(wc.p50_ms) }} / {{ fmtMs(wc.p90_ms) }} / <b>{{ fmtMs(wc.max_ms) }}</b>
              </td>
              <td class="mono">
                {{ fmtMemMb(wc.peak_mem_p90_mb) }} / <b>{{ fmtMemMb(wc.peak_mem_max_mb) }}</b>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- #2: Log-Scale Duration Histogram (Jobs vs Worker-Hours Scissor) -->
    <div class="card mt">
      <div class="row-between" style="margin-bottom: 6px; flex-wrap: wrap; gap: 8px">
        <h3 style="margin: 0"><BarChart3 :size="15" />24h 对数耗时分桶：单数 vs 机时剪刀差</h3>
        <span class="sub" style="margin: 0">左轴作业单数 · 右轴真实机时（堆叠编译 / Leck 重放 / 冷依赖）</span>
      </div>
      <div v-if="!hasBinsData" class="empty-hint">近 24 小时暂无分桶数据</div>
      <EChart v-else :option="durationBinsChartOption" height="250px" />
    </div>

    <!-- #4: Interactive Log-Duration x Peak-Memory Scatter Plot -->
    <div class="card mt">
      <div class="row-between" style="margin-bottom: 6px; flex-wrap: wrap; gap: 8px">
        <h3 style="margin: 0"><Crosshair :size="15" />24h 作业耗时 × 峰值内存分布（点击圆点钻取日志）</h3>
        <span class="sub mono" style="margin: 0">
          全量保留 ≥30s / ≥4GiB / 非通过作业 · 展示 {{ fmtInt(analytics.scatter_points_24h.length) }} / {{ fmtInt(analytics.scatter_total_jobs) }} 单
        </span>
      </div>
      <div v-if="!analytics.scatter_points_24h.length" class="empty-hint">近 24 小时暂无散点数据</div>
      <EChart v-else :option="scatterChartOption" height="285px" @chart-click="onScatterClick" />
    </div>
  </div>
</template>
