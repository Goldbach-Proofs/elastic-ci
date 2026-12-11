<script setup lang="ts">
import { computed } from "vue";
import type { EChartsCoreOption } from "echarts/core";
import { AlertTriangle, Clock, HardDrive, Layers, Server } from "lucide-vue-next";
import EChart from "./EChart.vue";
import type { HostTelemetryView, PublicStatus } from "../api";
import {
  dayjs,
  errorMeta,
  fmtHourShort,
  fmtMs,
  fmtPct,
  fmtRelative,
  fmtTime,
  formatZramPhys,
} from "../utils/format";

const props = defineProps<{
  pubStatus: PublicStatus;
  nowMs: number;
}>();

const passRate24h = computed(() => {
  const ps = props.pubStatus;
  if (!ps || ps.jobs_24h_total === 0) return null;
  return ps.jobs_24h_accepted / ps.jobs_24h_total;
});

const hourlyMax = computed(() => {
  const buckets = props.pubStatus.hourly_24h || [];
  let max = 0;
  for (const b of buckets) {
    const tot = b.accepted + b.rejected + b.error;
    if (tot > max) max = tot;
  }
  return max;
});

const throughputChartOption = computed<EChartsCoreOption>(() => {
  const buckets = props.pubStatus.hourly_24h || [];
  const labels = buckets.map((b) => fmtHourShort(b.hour_utc));
  const accepted = buckets.map((b) => b.accepted);
  const rejected = buckets.map((b) => b.rejected);
  const errors = buckets.map((b) => b.error);
  return {
    backgroundColor: "transparent",
    animationDuration: 260,
    grid: { top: 30, left: 42, right: 14, bottom: 26 },
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow", shadowStyle: { color: "rgba(56, 189, 248, 0.08)" } },
      backgroundColor: "#0e1722",
      borderColor: "#2f435c",
      textStyle: { color: "#e6edf3", fontSize: 12 },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [];
        if (!list.length) return "";
        const idx = Number((list[0] as { dataIndex?: number }).dataIndex ?? 0);
        const b = buckets[idx];
        if (!b) return "";
        const tot = b.accepted + b.rejected + b.error;
        const rate = tot > 0 ? `${((b.accepted / tot) * 100).toFixed(1)}%` : "-";
        return [
          `<div style="font-family:var(--mono);margin-bottom:4px;color:#94a3b8">${dayjs(b.hour_utc).format("MM/DD HH:00")} – ${dayjs(b.hour_utc).add(1, "hour").format("HH:00")}</div>`,
          `<div>合计：<b>${tot}</b> 单（通过率 <b>${rate}</b>）</div>`,
          `<div style="color:#4ade80">● 通过：${b.accepted}</div>`,
          `<div style="color:#fbbf24">● 拒绝：${b.rejected}</div>`,
          `<div style="color:#f87171">● 异常：${b.error}</div>`,
        ].join("");
      },
    },
    legend: {
      top: 0,
      right: 4,
      itemWidth: 10,
      itemHeight: 10,
      textStyle: { color: "#8b9bb0", fontSize: 12 },
    },
    xAxis: {
      type: "category",
      data: labels,
      axisLine: { lineStyle: { color: "#253445" } },
      axisTick: { show: false },
      axisLabel: {
        color: "#8b9bb0",
        fontSize: 11,
        fontFamily: "ui-monospace, monospace",
        interval: (index: number) => index % 4 === 0 || index === labels.length - 1,
      },
    },
    yAxis: {
      type: "value",
      minInterval: 1,
      splitNumber: 3,
      axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
      splitLine: { lineStyle: { color: "#1d2b3b", type: "dashed" } },
    },
    series: [
      { name: "通过", type: "bar", stack: "jobs", barMaxWidth: 18, itemStyle: { color: "#22c55e", borderRadius: [0, 0, 2, 2] }, data: accepted },
      { name: "拒绝", type: "bar", stack: "jobs", barMaxWidth: 18, itemStyle: { color: "#f59e0b" }, data: rejected },
      { name: "异常", type: "bar", stack: "jobs", barMaxWidth: 18, itemStyle: { color: "#ef4444", borderRadius: [2, 2, 0, 0] }, data: errors },
    ],
  };
});

const hostHistoryOptions = computed<Record<string, EChartsCoreOption>>(() => {
  const result: Record<string, EChartsCoreOption> = {};
  const hosts = props.pubStatus.hosts || [];
  const histMap = props.pubStatus.host_history || {};
  for (const h of hosts) {
    const pts = histMap[h.hostname] || [];
    const labels = pts.map((p) => dayjs(p.sampled_at).format("HH:mm"));
    const cpu = pts.map((p) => p.cpu_pct);
    const ramGb = pts.map((p) => Number((p.mem_used_mb / 1024).toFixed(1)));
    const sliceGb = pts.map((p) => Number((p.slice_mem_used_mb / 1024).toFixed(1)));
    const zramGb = pts.map((p) => Number((p.zram_used_mb / 1024).toFixed(1)));
    const totalGb = Math.max(16, Math.round(h.mem_total_mb / 1024));
    const sliceCapGb = h.slice_mem_max_mb > 0 ? Math.round(h.slice_mem_max_mb / 1024) : 0;

    result[h.hostname] = {
      backgroundColor: "transparent",
      animation: false,
      grid: { top: 38, left: 48, right: 44, bottom: 24 },
      tooltip: {
        trigger: "axis",
        backgroundColor: "#0e1722",
        borderColor: "#2f435c",
        textStyle: { color: "#e6edf3", fontSize: 12 },
      },
      legend: {
        top: 0,
        right: 48,
        itemWidth: 12,
        itemHeight: 8,
        textStyle: { color: "#8b9bb0", fontSize: 11 },
      },
      xAxis: {
        type: "category",
        data: labels,
        boundaryGap: false,
        axisLine: { lineStyle: { color: "#253445" } },
        axisTick: { show: false },
        axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
      },
      yAxis: [
        {
          type: "value",
          name: "GiB",
          nameGap: 10,
          nameTextStyle: { color: "#8b9bb0", fontSize: 11, padding: [0, 14, 0, 0] },
          min: 0,
          max: totalGb,
          axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
          splitLine: { lineStyle: { color: "#1d2b3b", type: "dashed" } },
        },
        {
          type: "value",
          name: "CPU%",
          nameGap: 10,
          nameTextStyle: { color: "#38bdf8", fontSize: 11, padding: [0, 0, 0, 12] },
          min: 0,
          max: 100,
          axisLabel: { color: "#38bdf8", fontSize: 11, fontFamily: "ui-monospace, monospace" },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: "整机内存 (GiB)",
          type: "line",
          yAxisIndex: 0,
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#22c55e" },
          lineStyle: { width: 2, color: "#22c55e" },
          areaStyle: { color: "rgba(34, 197, 94, 0.10)" },
          data: ramGb,
        },
        {
          name: "Worker Slice (GiB)",
          type: "line",
          yAxisIndex: 0,
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#c084fc" },
          lineStyle: { width: 2, color: "#c084fc" },
          markLine:
            sliceCapGb > 0
              ? {
                  silent: true,
                  animation: false,
                  symbol: "none",
                  lineStyle: { color: "#f59e0b", type: "dashed", width: 1 },
                  label: { formatter: `护栏 ${sliceCapGb}G`, color: "#fbbf24", fontSize: 10, position: "insideEndTop" },
                  data: [{ yAxis: sliceCapGb }],
                }
              : undefined,
          data: sliceGb,
        },
        {
          name: "ZRAM (GiB)",
          type: "line",
          yAxisIndex: 0,
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#f59e0b" },
          lineStyle: { width: 1.5, color: "#f59e0b" },
          data: zramGb,
        },
        {
          name: "CPU (%)",
          type: "line",
          yAxisIndex: 1,
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#38bdf8" },
          lineStyle: { width: 2, color: "#38bdf8" },
          data: cpu,
        },
      ],
    };
  }
  return result;
});

const errorTotal24h = computed(() =>
  (props.pubStatus.error_breakdown_24h || []).reduce((acc, item) => acc + item.count, 0),
);

const stageCards = computed(() => {
  const st = props.pubStatus.stage_latency_24h;
  return [
    { name: "1. 缓存 / 源码拉取", p50: st?.cache_fetch_p50_ms, p95: st?.cache_fetch_p95_ms },
    { name: "2. 冷依赖补编", p50: st?.dep_compile_p50_ms, p95: st?.dep_compile_p95_ms },
    { name: "3. 用户提交编译", p50: st?.compile_p50_ms, p95: st?.compile_p95_ms },
    { name: "4. Leck 内核重放", p50: st?.leck_replay_p50_ms, p95: st?.leck_replay_p95_ms },
  ];
});

function fmtInt(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

function storageSummary(h: HostTelemetryView) {
  const total = Math.max(0, h.disk_total_gb || 0);
  const used = Math.max(0, h.disk_used_gb || 0);
  const free = Math.max(0, h.disk_free_gb || 0);
  const minFree = Math.max(0, h.disk_min_free_gb || 0);
  const largeGb = Math.max(0, h.cache_large_gb || 0);
  const smallGb = Math.max(0, h.cache_small_gb || 0);
  const ephGb = Math.max(0, h.cache_ephemeral_gb || 0);
  const cacheTotal = Math.max(0, h.cache_total_gb || largeGb + smallGb + ephGb);
  const workNet = Math.max(0, h.work_used_gb || 0);
  const workAndEph = workNet + ephGb;
  const sysGb = Math.max(0, used - largeGb - smallGb - workAndEph);

  const usedPct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
  const pctOfDisk = (gb: number) => (total > 0 ? Math.max(0, Math.min(100, (gb / total) * 100)) : 0);

  // Clamp stacked segments so total width never exceeds 100%
  const rawLargePct = pctOfDisk(largeGb);
  const rawSmallPct = pctOfDisk(smallGb);
  const rawWorkPct = pctOfDisk(workAndEph);
  const rawSysPct = pctOfDisk(sysGb);
  const segSum = rawLargePct + rawSmallPct + rawWorkPct + rawSysPct;
  const scale = segSum > 100 ? 100 / segSum : 1;

  const minFreeCeilingPct =
    total > 0 && minFree > 0 ? Math.max(5, Math.min(98, ((total - minFree) / total) * 100)) : null;
  const marginGb = minFree > 0 ? free - minFree : free - total * 0.15;

  const cacheMax = Math.max(0, h.cache_max_gb || 0);
  const cacheLow = Math.max(0, h.cache_low_gb || 0);
  const cacheScaleBase = Math.max(cacheMax, cacheTotal, 1);
  const cachePct = cacheMax > 0 ? (cacheTotal / cacheMax) * 100 : 0;
  const cacheLargePct = Math.min(100, (largeGb / cacheScaleBase) * 100);
  const cacheSmallPct = Math.min(100 - cacheLargePct, (smallGb / cacheScaleBase) * 100);
  const cacheEphPct = Math.min(100 - cacheLargePct - cacheSmallPct, (ephGb / cacheScaleBase) * 100);
  const cacheLowMarkerPct = cacheLow > 0 ? Math.min(99, (cacheLow / cacheScaleBase) * 100) : null;
  const cacheMaxMarkerPct = cacheMax > 0 && cacheTotal > cacheMax ? Math.min(99, (cacheMax / cacheScaleBase) * 100) : null;

  const smallSharePct = cacheTotal > 0 ? (smallGb / cacheTotal) * 100 : 0;
  const largeSharePct = cacheTotal > 0 ? (largeGb / cacheTotal) * 100 : 0;

  let badgeClass = "b-ok";
  let badgeText = "水位健康";
  if (total <= 0) {
    badgeClass = "b-muted";
    badgeText = "等待新版心跳";
  } else if (usedPct >= 85 || (minFree > 0 && free <= minFree)) {
    badgeClass = "b-err";
    badgeText = "逼近保底红线";
  } else if (usedPct >= 75 || (cacheMax > 0 && cacheTotal >= cacheMax * 0.92)) {
    badgeClass = "b-warn";
    badgeText = "接近缓存上限";
  }

  const marginClass =
    marginGb < 20 ? "storage-kpi-val-err" : marginGb < 80 ? "storage-kpi-val-warn" : "storage-kpi-val-ok";

  return {
    total,
    used,
    free,
    minFree,
    largeGb,
    smallGb,
    ephGb,
    cacheTotal,
    workNet,
    workAndEph,
    sysGb,
    usedPct,
    diskSegLargePct: rawLargePct * scale,
    diskSegSmallPct: rawSmallPct * scale,
    diskSegWorkPct: rawWorkPct * scale,
    diskSegSysPct: rawSysPct * scale,
    minFreeCeilingPct,
    marginGb,
    marginClass,
    cacheMax,
    cacheLow,
    cachePct,
    cacheLargePct,
    cacheSmallPct,
    cacheEphPct,
    cacheLowMarkerPct,
    cacheMaxMarkerPct,
    smallSharePct,
    largeSharePct,
    badgeClass,
    badgeText,
  };
}

const hostStorageHistoryOptions = computed<Record<string, EChartsCoreOption | null>>(() => {
  const result: Record<string, EChartsCoreOption | null> = {};
  const hosts = props.pubStatus.hosts || [];
  const histMap = props.pubStatus.host_history || {};
  for (const h of hosts) {
    const pts = (histMap[h.hostname] || []).filter((p) => (p.disk_total_gb || 0) > 0);
    if (pts.length < 2) {
      result[h.hostname] = null;
      continue;
    }
    const labels = pts.map((p) => dayjs(p.sampled_at).format("HH:mm"));
    const diskUsed = pts.map((p) => Number((p.disk_used_gb || 0).toFixed(1)));
    const cacheGb = pts.map((p) => Number((p.cache_total_gb || 0).toFixed(1)));
    const workGb = pts.map((p) => Number((p.work_used_gb || 0).toFixed(1)));
    const diskTotal = Math.max(
      100,
      Math.round(h.disk_total_gb || pts[pts.length - 1]?.disk_total_gb || 100),
    );
    const minFreeCap =
      h.disk_min_free_gb > 0 && diskTotal > h.disk_min_free_gb
        ? Math.round(diskTotal - h.disk_min_free_gb)
        : 0;
    const cacheCap = h.cache_max_gb > 0 ? Math.round(h.cache_max_gb) : 0;

    result[h.hostname] = {
      backgroundColor: "transparent",
      animation: false,
      grid: { top: 36, left: 52, right: 20, bottom: 24 },
      tooltip: {
        trigger: "axis",
        backgroundColor: "#0e1722",
        borderColor: "#2f435c",
        textStyle: { color: "#e6edf3", fontSize: 12 },
      },
      legend: {
        top: 0,
        right: 8,
        itemWidth: 12,
        itemHeight: 8,
        textStyle: { color: "#8b9bb0", fontSize: 11 },
      },
      xAxis: {
        type: "category",
        data: labels,
        boundaryGap: false,
        axisLine: { lineStyle: { color: "#253445" } },
        axisTick: { show: false },
        axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
      },
      yAxis: {
        type: "value",
        name: "GiB",
        nameGap: 10,
        nameTextStyle: { color: "#8b9bb0", fontSize: 11, padding: [0, 14, 0, 0] },
        min: 0,
        max: diskTotal,
        axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
        splitLine: { lineStyle: { color: "#1d2b3b", type: "dashed" } },
      },
      series: [
        {
          name: "整盘已用 (GiB)",
          type: "line",
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#22c55e" },
          lineStyle: { width: 2, color: "#22c55e" },
          areaStyle: { color: "rgba(34, 197, 94, 0.09)" },
          markLine:
            minFreeCap > 0
              ? {
                  silent: true,
                  animation: false,
                  symbol: "none",
                  lineStyle: { color: "#f87171", type: "dashed", width: 1 },
                  label: {
                    formatter: `保底红线 ${minFreeCap}G`,
                    color: "#f87171",
                    fontSize: 10,
                    position: "insideEndTop",
                  },
                  data: [{ yAxis: minFreeCap }],
                }
              : undefined,
          data: diskUsed,
        },
        {
          name: "本地缓存 (GiB)",
          type: "line",
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#c084fc" },
          lineStyle: { width: 2, color: "#c084fc" },
          markLine:
            cacheCap > 0
              ? {
                  silent: true,
                  animation: false,
                  symbol: "none",
                  lineStyle: { color: "#38bdf8", type: "dashed", width: 1 },
                  label: {
                    formatter: `缓存上限 ${cacheCap}G`,
                    color: "#7dd3fc",
                    fontSize: 10,
                    position: "insideEndTop",
                  },
                  data: [{ yAxis: cacheCap }],
                }
              : undefined,
          data: cacheGb,
        },
        {
          name: "并发 work/ (GiB)",
          type: "line",
          smooth: true,
          showSymbol: false,
          itemStyle: { color: "#f59e0b" },
          lineStyle: { width: 1.5, color: "#f59e0b" },
          data: workGb,
        },
      ],
    };
  }
  return result;
});
</script>

<template>
  <section>
    <div class="grid-4">
      <div class="card">
        <h3>24h 核验吞吐</h3>
        <div class="kpi">
          {{ pubStatus.jobs_24h_total }}
          <span v-if="passRate24h != null" class="badge b-ok" style="vertical-align: middle; margin-left: 6px">
            通过率 {{ fmtPct(passRate24h) }}
          </span>
        </div>
        <div class="sub">
          通过 {{ pubStatus.jobs_24h_accepted }} · 拒绝 {{ pubStatus.jobs_24h_rejected }} · 异常 {{ pubStatus.jobs_24h_error }}
        </div>
      </div>
      <div class="card">
        <h3>24h 中位 / P95 耗时</h3>
        <div class="kpi" style="font-size: 22px">
          {{ fmtMs(pubStatus.median_total_ms_24h) }}
          <span style="color: var(--muted); font-size: 16px">/ {{ fmtMs(pubStatus.p95_total_ms_24h) }}</span>
        </div>
        <div class="sub">
          单单峰值内存 P95：{{ pubStatus.stage_latency_24h.peak_mem_p95_mb != null ? `${(pubStatus.stage_latency_24h.peak_mem_p95_mb / 1024).toFixed(2)} GiB` : "-" }}
        </div>
      </div>
      <div class="card">
        <h3>24h 外部依赖缓存命中</h3>
        <div class="kpi">{{ fmtPct(pubStatus.cache_hit_rate_24h) }}</div>
        <div class="sub">
          Hit {{ pubStatus.cache_hits_24h }} / Miss {{ pubStatus.cache_misses_24h }} · 缓存池 {{ pubStatus.cache_pool_objects }} 对象 ({{ pubStatus.cache_pool_gb }} GB)
        </div>
      </div>
      <div class="card">
        <h3>证明主干 &amp; 底座快照</h3>
        <div class="kpi mono" style="font-size: 18px">{{ pubStatus.current_main_sha?.slice(0, 12) || "-" }}</div>
        <div class="sub mono">Base: {{ pubStatus.target_base_snapshot_id?.slice(0, 16) || "内置静态底座" }}</div>
      </div>
    </div>

    <div class="card">
      <h3><Layers :size="15" />档位容量与队列深度</h3>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>档位 (Tier)</th>
              <th>在线 Worker</th>
              <th>忙碌 Worker</th>
              <th>排队中</th>
              <th>运行中</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="t in pubStatus.tiers" :key="t.tier">
              <td class="mono">{{ t.tier }}</td>
              <td><span class="badge b-ok">{{ t.workers_online }}</span></td>
              <td>{{ t.workers_busy }}</td>
              <td><span class="badge" :class="t.jobs_queued > 0 ? 'b-warn' : 'b-muted'">{{ t.jobs_queued }}</span></td>
              <td><span class="badge" :class="t.jobs_running > 0 ? 'b-info' : 'b-muted'">{{ t.jobs_running }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card mt">
      <div class="row-between" style="margin-bottom: 10px">
        <h3 style="margin: 0"><Server :size="15" />物理宿主机资源遥测（含可控超售护栏）</h3>
        <span class="sub" style="margin: 0">按宿主机去重汇总，实时监控 CPU / 内存 / Worker Slice / ZRAM</span>
      </div>
      <div v-if="!pubStatus.hosts.length" class="empty-hint">暂无在线宿主机上报心跳</div>
      <div v-else class="host-grid">
        <div v-for="h in pubStatus.hosts" :key="h.hostname" class="host-card">
          <div class="row-between" style="margin-bottom: 12px">
            <div class="mono" style="font-weight: 600">
              {{ h.hostname }}
              <span v-for="tr in h.tiers" :key="tr" class="badge b-info" style="margin-left: 6px">{{ tr }}</span>
            </div>
            <div class="sub mono" style="margin: 0" :title="fmtTime(h.sampled_at)">
              {{ h.workers_online }} 在线 / {{ h.workers_busy }} 忙碌 · 更新于 {{ fmtRelative(h.sampled_at, nowMs) }}
            </div>
          </div>
          <div class="host-metrics">
            <div>
              <div class="host-metric-label">
                <span>CPU</span>
                <span class="mono">{{ h.cpu_pct.toFixed(1) }}% ({{ h.cpu_cores }}C)</span>
              </div>
              <div class="bar"><span :style="{ width: Math.min(100, h.cpu_pct) + '%' }"></span></div>
            </div>
            <div>
              <div class="host-metric-label">
                <span>整机内存</span>
                <span class="mono">
                  {{ (h.mem_used_mb / 1024).toFixed(1) }} / {{ (h.mem_total_mb / 1024).toFixed(1) }} GiB
                  ({{ h.mem_total_mb ? ((h.mem_used_mb / h.mem_total_mb) * 100).toFixed(1) : '0.0' }}%)
                </span>
              </div>
              <div class="bar">
                <span
                  :style="{
                    width: Math.min(100, h.mem_total_mb ? (h.mem_used_mb / h.mem_total_mb) * 100 : 0) + '%',
                    background: 'var(--ok)',
                  }"
                ></span>
              </div>
            </div>
            <div v-if="h.slice_mem_max_mb > 0">
              <div class="host-metric-label">
                <span>Worker Slice 护栏</span>
                <span class="mono">
                  {{ (h.slice_mem_used_mb / 1024).toFixed(1) }} / {{ (h.slice_mem_max_mb / 1024).toFixed(0) }} GiB
                  ({{ ((h.slice_mem_used_mb / h.slice_mem_max_mb) * 100).toFixed(1) }}%)
                </span>
              </div>
              <div class="bar">
                <span
                  :style="{
                    width: Math.min(100, (h.slice_mem_used_mb / h.slice_mem_max_mb) * 100) + '%',
                    background: (h.slice_mem_used_mb / h.slice_mem_max_mb) > 0.85 ? 'var(--warn)' : 'var(--purple)',
                  }"
                ></span>
              </div>
            </div>
            <div v-if="h.zram_total_mb > 0">
              <div class="host-metric-label">
                <span>ZRAM 气囊</span>
                <span class="mono">
                  {{ (h.zram_used_mb / 1024).toFixed(1) }} / {{ (h.zram_total_mb / 1024).toFixed(0) }} GiB
                </span>
              </div>
              <div class="bar">
                <span
                  :style="{
                    width: Math.min(100, (h.zram_used_mb / h.zram_total_mb) * 100) + '%',
                    background: 'var(--warn)',
                  }"
                ></span>
              </div>
              <div v-if="formatZramPhys(h) || h.zram_compr_ratio" class="sub mono" style="margin-top: 4px">
                <template v-if="formatZramPhys(h)">物理{{ formatZramPhys(h) }}</template>
                <template v-if="formatZramPhys(h) && h.zram_compr_ratio"> · </template>
                <template v-if="h.zram_compr_ratio">压缩比 {{ h.zram_compr_ratio }}x</template>
              </div>
            </div>
          </div>

          <div v-if="(pubStatus.host_history?.[h.hostname]?.length || 0) >= 2" style="margin-top: 14px">
            <div class="sub" style="margin-bottom: 4px">近期资源水位趋势（最近 6 小时内存环缓冲，30s 粒度）</div>
            <EChart :option="hostHistoryOptions[h.hostname]" height="195px" />
          </div>
        </div>
      </div>
    </div>

    <div class="card mt">
      <div class="row-between" style="margin-bottom: 10px">
        <h3 style="margin: 0"><HardDrive :size="15" />本机存储水平线（整盘 / 分层缓存 / 并发工作区）</h3>
        <span class="sub" style="margin: 0">每 60s 采样宿主机磁盘与共享缓存池（已排除 work/ 硬链接重复计数），实时对照高/低水位与保底红线</span>
      </div>
      <div v-if="!pubStatus.hosts.length" class="empty-hint">暂无在线宿主机上报存储遥测</div>
      <div v-else class="host-grid">
        <div v-for="h in pubStatus.hosts" :key="`storage-${h.hostname}`" class="host-card">
          <template v-for="st in [storageSummary(h)]" :key="`st-${h.hostname}`">
            <div class="row-between" style="margin-bottom: 12px">
              <div class="mono" style="font-weight: 600">
                {{ h.hostname }}
                <span class="badge" :class="st.badgeClass" style="margin-left: 8px">{{ st.badgeText }}</span>
              </div>
              <div class="sub mono" style="margin: 0">
                <template v-if="st.total > 0">
                  已用 {{ st.used.toFixed(1) }} / {{ st.total.toFixed(1) }} GiB ({{ st.usedPct.toFixed(1) }}%) · 剩余 {{ st.free.toFixed(1) }} GiB
                </template>
                <template v-else>
                  可用 {{ st.free.toFixed(1) }} GiB（等待 Worker 上报整盘明细）
                </template>
              </div>
            </div>

            <div v-if="st.total > 0" class="storage-section">
              <div class="storage-bar-wrap">
                <div class="host-metric-label">
                  <span>整盘空间水平线</span>
                  <span class="mono">
                    警戒线 85%
                    <template v-if="st.minFreeCeilingPct != null">
                      · 保底红线 {{ st.minFreeCeilingPct.toFixed(0) }}%（留足 {{ st.minFree.toFixed(0) }} GiB）
                    </template>
                  </span>
                </div>
                <div class="storage-bar-track">
                  <div
                    class="storage-seg storage-seg-large"
                    :style="{ width: st.diskSegLargePct + '%' }"
                    :title="`>=50MB 大模块池: ${st.largeGb.toFixed(1)} GiB`"
                  ></div>
                  <div
                    class="storage-seg storage-seg-small"
                    :style="{ width: st.diskSegSmallPct + '%' }"
                    :title="`<50MB 常规小池: ${st.smallGb.toFixed(1)} GiB`"
                  ></div>
                  <div
                    class="storage-seg storage-seg-work"
                    :style="{ width: st.diskSegWorkPct + '%' }"
                    :title="`并发 work/ + 临时 Leck: ${st.workAndEph.toFixed(1)} GiB`"
                  ></div>
                  <div
                    class="storage-seg storage-seg-sys"
                    :style="{ width: st.diskSegSysPct + '%' }"
                    :title="`系统 / DB / 底座: ${st.sysGb.toFixed(1)} GiB`"
                  ></div>
                  <div class="storage-marker warn" style="left: 85%" title="85% 整盘警戒线"></div>
                  <div
                    v-if="st.minFreeCeilingPct != null"
                    class="storage-marker danger"
                    :style="{ left: st.minFreeCeilingPct + '%' }"
                    :title="`保底红线（预留 ${st.minFree.toFixed(0)} GiB）`"
                  ></div>
                </div>
                <div class="storage-legend">
                  <span class="storage-legend-item">
                    <span class="storage-dot storage-seg-large"></span>
                    ≥50MB大池 {{ st.largeGb.toFixed(1) }}G ({{ ((st.largeGb / st.total) * 100).toFixed(1) }}%)
                  </span>
                  <span class="storage-legend-item">
                    <span class="storage-dot storage-seg-small"></span>
                    &lt;50MB小池 {{ st.smallGb.toFixed(1) }}G ({{ ((st.smallGb / st.total) * 100).toFixed(1) }}%)
                  </span>
                  <span class="storage-legend-item">
                    <span class="storage-dot storage-seg-work"></span>
                    work/与临时 {{ st.workAndEph.toFixed(1) }}G ({{ ((st.workAndEph / st.total) * 100).toFixed(1) }}%)
                  </span>
                  <span class="storage-legend-item">
                    <span class="storage-dot storage-seg-sys"></span>
                    系统/DB/底座 {{ st.sysGb.toFixed(1) }}G ({{ ((st.sysGb / st.total) * 100).toFixed(1) }}%)
                  </span>
                  <span class="storage-legend-item" style="color: var(--ok)">
                    剩余可用 {{ st.free.toFixed(1) }}G ({{ ((st.free / st.total) * 100).toFixed(1) }}%)
                  </span>
                </div>
              </div>

              <div v-if="st.cacheMax > 0" class="storage-bar-wrap">
                <div class="host-metric-label">
                  <span>共享本地缓存池水位（LRU 触发区间）</span>
                  <span class="mono">
                    {{ st.cacheTotal.toFixed(1) }} / {{ st.cacheMax.toFixed(0) }} GiB ({{ st.cachePct.toFixed(1) }}%)
                    <template v-if="st.cacheLow > 0"> · 低水位回落线 {{ st.cacheLow.toFixed(0) }} GiB</template>
                  </span>
                </div>
                <div class="storage-bar-track sm">
                  <div
                    class="storage-seg storage-seg-large"
                    :style="{ width: st.cacheLargePct + '%' }"
                    :title="`>=50MB 大模块池: ${st.largeGb.toFixed(1)} GiB`"
                  ></div>
                  <div
                    class="storage-seg storage-seg-small"
                    :style="{ width: st.cacheSmallPct + '%' }"
                    :title="`<50MB 常规小池: ${st.smallGb.toFixed(1)} GiB`"
                  ></div>
                  <div
                    class="storage-seg storage-seg-eph"
                    :style="{ width: st.cacheEphPct + '%' }"
                    :title="`Leck 临时态: ${st.ephGb.toFixed(2)} GiB`"
                  ></div>
                  <div
                    v-if="st.cacheLowMarkerPct != null"
                    class="storage-marker low"
                    :style="{ left: st.cacheLowMarkerPct + '%' }"
                    :title="`低水位回落目标: ${st.cacheLow.toFixed(0)} GiB`"
                  ></div>
                  <div
                    v-if="st.cacheMaxMarkerPct != null"
                    class="storage-marker danger"
                    :style="{ left: st.cacheMaxMarkerPct + '%' }"
                    :title="`缓存上限: ${st.cacheMax.toFixed(0)} GiB`"
                  ></div>
                </div>
              </div>

              <div class="stage-grid">
                <div class="stage-cell">
                  <div class="stage-title">&lt;50MB 常规小模块池</div>
                  <div class="stage-val" style="color: #38bdf8">{{ st.smallGb.toFixed(1) }} GiB</div>
                  <div class="sub mono">
                    {{ fmtInt(h.cache_small_files) }} 文件 · 占缓存 {{ st.smallSharePct.toFixed(1) }}%
                  </div>
                </div>
                <div class="stage-cell">
                  <div class="stage-title">≥50MB 超大模块池</div>
                  <div class="stage-val" style="color: #c084fc">{{ st.largeGb.toFixed(1) }} GiB</div>
                  <div class="sub mono">
                    {{ fmtInt(h.cache_large_files) }} 文件 · 占缓存 {{ st.largeSharePct.toFixed(1) }}%
                  </div>
                </div>
                <div class="stage-cell">
                  <div class="stage-title">并发 work/ 净占盘</div>
                  <div class="stage-val" style="color: #f59e0b">{{ st.workNet.toFixed(1) }} GiB</div>
                  <div class="sub mono">不含缓存硬链接 · 临时 Leck {{ st.ephGb.toFixed(2) }} GiB</div>
                </div>
                <div class="stage-cell">
                  <div class="stage-title">保底红线安全余量</div>
                  <div class="stage-val" :class="st.marginClass">
                    {{ st.marginGb >= 0 ? "+" : "" }}{{ st.marginGb.toFixed(1) }} GiB
                  </div>
                  <div class="sub mono">
                    当前可用 {{ st.free.toFixed(1) }}G vs 保底 {{ st.minFree > 0 ? `${st.minFree.toFixed(0)}G` : "15%" }}
                  </div>
                </div>
              </div>

              <div v-if="hostStorageHistoryOptions[h.hostname]" style="margin-top: 2px">
                <div class="sub" style="margin-bottom: 4px">近期存储水位趋势（最近 6 小时环缓冲，30s 粒度）</div>
                <EChart :option="hostStorageHistoryOptions[h.hostname]!" height="185px" />
              </div>
            </div>
          </template>
        </div>
      </div>
    </div>

    <div class="grid-2 mt">
      <div class="card">
        <div class="row-between" style="margin-bottom: 6px">
          <h3 style="margin: 0">24h 按小时吞吐趋势</h3>
          <span class="sub mono" style="margin: 0">峰值 {{ hourlyMax }}/h</span>
        </div>
        <div v-if="hourlyMax === 0" class="empty-hint">近 24 小时暂无终态作业，等待任务接入</div>
        <EChart v-else :option="throughputChartOption" height="205px" />
      </div>

      <div class="card">
        <div class="row-between" style="margin-bottom: 10px">
          <h3 style="margin: 0"><AlertTriangle :size="15" />24h 失败归因分布 (Top 6)</h3>
          <span class="sub" style="margin: 0">区分证明错误 vs 资源撞墙</span>
        </div>
        <div v-if="!pubStatus.error_breakdown_24h.length" class="empty-hint">近 24 小时无失败 / 异常记录</div>
        <div v-else class="err-list">
          <div v-for="item in pubStatus.error_breakdown_24h" :key="item.error_code" class="err-row">
            <div class="err-row-top">
              <span>
                <span class="badge" :class="errorMeta(item.error_code).infra ? 'b-err' : 'b-warn'" style="margin-right: 6px">
                  {{ errorMeta(item.error_code).label }}
                </span>
                <span class="mono" style="color: var(--muted)">{{ item.error_code }}</span>
              </span>
              <span class="mono">
                {{ item.count }} ({{ errorTotal24h ? ((item.count / errorTotal24h) * 100).toFixed(0) : 0 }}%)
              </span>
            </div>
            <div class="bar">
              <span
                :style="{
                  width: `${errorTotal24h ? Math.max(4, (item.count / errorTotal24h) * 100) : 0}%`,
                  background: errorMeta(item.error_code).infra ? 'var(--err)' : 'var(--warn)',
                }"
              ></span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="card mt">
      <div class="row-between" style="margin-bottom: 10px">
        <h3 style="margin: 0"><Clock :size="15" />24h 流水线四阶段耗时分布（P50 / P95）</h3>
        <span class="sub" style="margin: 0">快速定位瓶颈位于下载、冷依赖、源码编译还是 Leck 内核重放</span>
      </div>
      <div class="stage-grid">
        <div v-for="sc in stageCards" :key="sc.name" class="stage-cell">
          <div class="stage-title">{{ sc.name }}</div>
          <div class="stage-val">
            {{ fmtMs(sc.p50) }}
            <span style="font-size: 13px; color: var(--muted); font-weight: 500"> / {{ fmtMs(sc.p95) }}</span>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
