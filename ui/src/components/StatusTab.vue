<script setup lang="ts">
import { computed } from "vue";
import type { EChartsCoreOption } from "echarts/core";
import { AlertTriangle, Clock, Layers, Server } from "lucide-vue-next";
import EChart from "./EChart.vue";
import type { PublicStatus } from "../api";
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
            <div>
              <div class="host-metric-label">
                <span>工作盘可用空间</span>
                <span class="mono">{{ h.disk_free_gb.toFixed(1) }} GiB</span>
              </div>
              <div class="sub" style="margin-top: 4px">共享 .olean 缓存与临时作业目录</div>
            </div>
          </div>

          <div v-if="(pubStatus.host_history?.[h.hostname]?.length || 0) >= 2" style="margin-top: 14px">
            <div class="sub" style="margin-bottom: 4px">近期资源水位趋势（最近 6 小时内存环缓冲，30s 粒度）</div>
            <EChart :option="hostHistoryOptions[h.hostname]" height="195px" />
          </div>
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
