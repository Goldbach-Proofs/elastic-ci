<script setup lang="ts">
import { computed, ref } from "vue";
import type { EChartsCoreOption } from "echarts/core";
import { BarChart3, Cloud, Database, HardDrive, Lock, RefreshCw } from "lucide-vue-next";
import EChart from "./EChart.vue";
import WorkloadSection from "./WorkloadSection.vue";
import type { AdminStorageTelemetry, AdminWorkloadAnalytics, HostTelemetryView } from "../api";
import { dayjs, fmtBytes, fmtHourShort, fmtPct, fmtTime } from "../utils/format";

const props = defineProps<{
  authed: boolean;
  telemetry: AdminStorageTelemetry | null;
  workload: AdminWorkloadAnalytics | null;
  refreshing: boolean;
}>();

const emit = defineEmits<{
  (e: "open-login"): void;
  (e: "refresh"): void;
  (e: "open-job", jobId: string): void;
}>();

const subView = ref<"workload" | "storage">("workload");

function fmtInt(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

function kindLabel(kind: string): string {
  if (kind === "olean") return ".olean 编译产物";
  if (kind === "leck_record") return "Leck 内核记录包";
  if (kind === "bundle") return "用户提交源码包";
  if (kind === "snapshot") return "Mathlib 底座快照";
  return kind || "其他";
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
  const hosts = props.telemetry?.hosts || [];
  const histMap = props.telemetry?.host_history || {};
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

const hasHourlyTraffic = computed(() => {
  const pts = props.telemetry?.hourly_24h || [];
  return pts.some((p) => p.get_bytes > 0 || p.put_bytes > 0 || p.local_saved_bytes > 0);
});

const hourlyTrafficOption = computed<EChartsCoreOption>(() => {
  const pts = props.telemetry?.hourly_24h || [];
  const maxBytes = pts.reduce(
    (m, p) => Math.max(m, p.get_bytes, p.put_bytes, p.local_saved_bytes),
    0,
  );
  const useGiB = maxBytes >= 1024 * 1024 * 1024;
  const divisor = useGiB ? 1024 * 1024 * 1024 : 1024 * 1024;
  const unit = useGiB ? "GiB" : "MiB";
  const labels = pts.map((p) => fmtHourShort(p.hour_utc));
  const getSeries = pts.map((p) => Number((p.get_bytes / divisor).toFixed(2)));
  const putSeries = pts.map((p) => Number((p.put_bytes / divisor).toFixed(2)));
  const savedSeries = pts.map((p) => Number((p.local_saved_bytes / divisor).toFixed(2)));

  return {
    backgroundColor: "transparent",
    animationDuration: 240,
    grid: { top: 34, left: 54, right: 16, bottom: 26 },
    tooltip: {
      trigger: "axis",
      backgroundColor: "#0e1722",
      borderColor: "#2f435c",
      textStyle: { color: "#e6edf3", fontSize: 12 },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [];
        if (!list.length) return "";
        const idx = Number((list[0] as { dataIndex?: number }).dataIndex ?? 0);
        const p = pts[idx];
        if (!p) return "";
        return [
          `<div style="font-family:var(--mono);margin-bottom:4px;color:#94a3b8">${dayjs(p.hour_utc).format("MM/DD HH:00")} – ${dayjs(p.hour_utc).add(1, "hour").format("HH:00")}</div>`,
          `<div style="color:#f87171">● OSS 下行 (GET)：<b>${fmtBytes(p.get_bytes)}</b> (${fmtInt(p.get_ops)} 次)</div>`,
          `<div style="color:#38bdf8">● OSS 上行 (PUT)：<b>${fmtBytes(p.put_bytes)}</b> (${fmtInt(p.put_ops)} 次)</div>`,
          `<div style="color:#4ade80">● 本机缓存省流：<b>${fmtBytes(p.local_saved_bytes)}</b> (${fmtInt(p.local_saved_ops)} 次命中)</div>`,
          `<div style="color:#94a3b8;margin-top:2px">HEAD ${fmtInt(p.head_ops)} · DEL ${fmtInt(p.delete_ops)}</div>`,
        ].join("");
      },
    },
    legend: {
      top: 0,
      right: 6,
      itemWidth: 11,
      itemHeight: 8,
      textStyle: { color: "#8b9bb0", fontSize: 11 },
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
      name: unit,
      nameGap: 10,
      nameTextStyle: { color: "#8b9bb0", fontSize: 11, padding: [0, 12, 0, 0] },
      axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
      splitLine: { lineStyle: { color: "#1d2b3b", type: "dashed" } },
    },
    series: [
      {
        name: `OSS 下行 (${unit})`,
        type: "bar",
        barMaxWidth: 12,
        itemStyle: { color: "#f87171", borderRadius: [2, 2, 0, 0] },
        data: getSeries,
      },
      {
        name: `OSS 上行 (${unit})`,
        type: "bar",
        barMaxWidth: 12,
        itemStyle: { color: "#38bdf8", borderRadius: [2, 2, 0, 0] },
        data: putSeries,
      },
      {
        name: `本机省流 (${unit})`,
        type: "line",
        smooth: true,
        showSymbol: false,
        itemStyle: { color: "#4ade80" },
        lineStyle: { width: 2, color: "#4ade80" },
        areaStyle: { color: "rgba(74, 222, 128, 0.08)" },
        data: savedSeries,
      },
    ],
  };
});

const hasCacheUploads = computed(() =>
  (props.telemetry?.cache_daily_uploads_14d || []).some((d) => d.total_bytes > 0),
);

const cacheDailyUploadsOption = computed<EChartsCoreOption>(() => {
  const days = props.telemetry?.cache_daily_uploads_14d || [];
  const GiB = 1024 * 1024 * 1024;
  const labels = days.map((d) => d.day_utc.slice(5));
  const oleanGb = days.map((d) => Number((d.olean_bytes / GiB).toFixed(2)));
  const leckGb = days.map((d) => Number((d.leck_bytes / GiB).toFixed(2)));

  return {
    backgroundColor: "transparent",
    animationDuration: 240,
    grid: { top: 34, left: 50, right: 16, bottom: 26 },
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
        const d = days[idx];
        if (!d) return "";
        return [
          `<div style="font-family:var(--mono);margin-bottom:4px;color:#94a3b8">${d.day_utc} (UTC)</div>`,
          `<div>合计新增：<b>${fmtBytes(d.total_bytes)}</b> (${fmtInt(d.total_count)} 对象)</div>`,
          `<div style="color:#38bdf8">● .olean：${fmtBytes(d.olean_bytes)} (${fmtInt(d.olean_count)})</div>`,
          `<div style="color:#c084fc">● Leck 记录：${fmtBytes(d.leck_bytes)} (${fmtInt(d.leck_count)})</div>`,
        ].join("");
      },
    },
    legend: {
      top: 0,
      right: 6,
      itemWidth: 11,
      itemHeight: 8,
      textStyle: { color: "#8b9bb0", fontSize: 11 },
    },
    xAxis: {
      type: "category",
      data: labels,
      axisLine: { lineStyle: { color: "#253445" } },
      axisTick: { show: false },
      axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
    },
    yAxis: {
      type: "value",
      name: "GiB",
      nameGap: 10,
      nameTextStyle: { color: "#8b9bb0", fontSize: 11, padding: [0, 12, 0, 0] },
      axisLabel: { color: "#8b9bb0", fontSize: 11, fontFamily: "ui-monospace, monospace" },
      splitLine: { lineStyle: { color: "#1d2b3b", type: "dashed" } },
    },
    series: [
      {
        name: ".olean (GiB)",
        type: "bar",
        stack: "upload",
        barMaxWidth: 20,
        itemStyle: { color: "#38bdf8", borderRadius: [0, 0, 2, 2] },
        data: oleanGb,
      },
      {
        name: "Leck 记录 (GiB)",
        type: "bar",
        stack: "upload",
        barMaxWidth: 20,
        itemStyle: { color: "#c084fc", borderRadius: [2, 2, 0, 0] },
        data: leckGb,
      },
    ],
  };
});

const oleanInv = computed(() =>
  props.telemetry?.inventory_by_kind.find((k) => k.kind === "olean") || null,
);
const leckInv = computed(() =>
  props.telemetry?.inventory_by_kind.find((k) => k.kind === "leck_record") || null,
);
</script>

<template>
  <section>
    <div v-if="!authed" class="card">
      <h3><Lock :size="15" />需要管理员权限</h3>
      <p class="sub">24h 算力耗时剖析、本机存储水平线与 OSS 对象/流量遥测仅限管理员登录后查看。</p>
      <button class="btn" @click="emit('open-login')">管理员登录</button>
    </div>

    <template v-else>
      <div class="row-between" style="margin-bottom: 12px; flex-wrap: wrap; gap: 8px">
        <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
          <button
            class="tab"
            :class="{ active: subView === 'workload' }"
            @click="subView = 'workload'"
          >
            <BarChart3 :size="14" />算力与耗时剖析
          </button>
          <button
            class="tab"
            :class="{ active: subView === 'storage' }"
            @click="subView = 'storage'"
          >
            <HardDrive :size="14" />存储与 OSS
          </button>
          <template v-if="subView === 'storage' && telemetry">
            <span class="badge" :class="telemetry.storage_backend === 'oss' ? 'b-info' : 'b-muted'">
              后端: {{ telemetry.storage_backend.toUpperCase() }}
            </span>
            <span v-if="telemetry.oss_bucket" class="sub mono" style="margin: 0">
              Bucket: {{ telemetry.oss_bucket }}
              <template v-if="telemetry.oss_prefix"> / {{ telemetry.oss_prefix }}</template>
            </span>
            <span v-if="telemetry.telemetry_started_at" class="sub mono" style="margin: 0">
              · 埋点起始 {{ fmtTime(telemetry.telemetry_started_at) }}
            </span>
          </template>
        </div>
        <button class="btn secondary sm" :disabled="refreshing" @click="emit('refresh')">
          <RefreshCw :size="13" />刷新遥测
        </button>
      </div>

      <WorkloadSection
        v-if="subView === 'workload'"
        :analytics="workload"
        @open-job="(id) => emit('open-job', id)"
      />

      <div v-else-if="!telemetry" class="card">
        <div class="empty-hint">正在加载存储与 OSS 遥测数据...</div>
      </div>

      <template v-else>
        <!-- Top OSS Telemetry KPIs -->
      <div class="grid-4">
        <div class="card">
          <h3><Database :size="14" />OSS 有效对象存量</h3>
          <div class="kpi">{{ fmtBytes(telemetry.inventory_total_available_bytes) }}</div>
          <div class="sub mono">
            {{ fmtInt(telemetry.inventory_total_available_count) }} 有效对象 ·
            <template v-if="oleanInv">.olean {{ fmtBytes(oleanInv.available_bytes) }}</template>
            <template v-if="leckInv"> / Leck {{ fmtBytes(leckInv.available_bytes) }}</template>
          </div>
          <div v-if="telemetry.inventory_total_evicted_count > 0" class="sub mono" style="margin-top: 2px">
            已回收 {{ fmtInt(telemetry.inventory_total_evicted_count) }} 对象 ({{ fmtBytes(telemetry.inventory_total_evicted_bytes) }})
          </div>
        </div>

        <div class="card">
          <h3><Cloud :size="14" />24h OSS 下行（GET 计费）</h3>
          <div class="kpi" style="color: #f87171">{{ fmtBytes(telemetry.summary_24h.get_bytes) }}</div>
          <div class="sub mono">
            {{ fmtInt(telemetry.summary_24h.get_ops) }} 次 GET · 7d {{ fmtBytes(telemetry.summary_7d.get_bytes) }}
          </div>
          <div class="sub mono" style="margin-top: 2px">
            累计下行 {{ fmtBytes(telemetry.summary_total.get_bytes) }}
          </div>
        </div>

        <div class="card">
          <h3><Cloud :size="14" />24h OSS 上行（PUT 写入）</h3>
          <div class="kpi" style="color: #38bdf8">{{ fmtBytes(telemetry.summary_24h.put_bytes) }}</div>
          <div class="sub mono">
            {{ fmtInt(telemetry.summary_24h.put_ops) }} 次 PUT · 7d {{ fmtBytes(telemetry.summary_7d.put_bytes) }}
          </div>
          <div class="sub mono" style="margin-top: 2px">
            24h HEAD {{ fmtInt(telemetry.summary_24h.head_ops) }} · DEL {{ fmtInt(telemetry.summary_24h.delete_ops) }}
          </div>
        </div>

        <div class="card">
          <h3>24h 本机热缓存省流</h3>
          <div class="kpi" style="color: #4ade80">
            {{ fmtBytes(telemetry.summary_24h.local_saved_bytes) }}
            <span
              v-if="telemetry.summary_24h.local_offload_ratio != null"
              class="badge b-ok"
              style="vertical-align: middle; margin-left: 6px"
            >
              省流 {{ fmtPct(telemetry.summary_24h.local_offload_ratio) }}
            </span>
          </div>
          <div class="sub mono">
            {{ fmtInt(telemetry.summary_24h.local_saved_ops) }} 次本地命中免走 OSS 下行
          </div>
          <div class="sub mono" style="margin-top: 2px">
            7d 省流 {{ fmtBytes(telemetry.summary_7d.local_saved_bytes) }}
          </div>
        </div>
      </div>

      <!-- OSS Traffic & Cache Upload Charts -->
      <div class="grid-2 mt">
        <div class="card">
          <div class="row-between" style="margin-bottom: 6px">
            <h3 style="margin: 0"><Cloud :size="15" />24h OSS 实时流量与本机省流趋势</h3>
            <span class="sub mono" style="margin: 0">Master + Worker 真实字节埋点</span>
          </div>
          <div v-if="!hasHourlyTraffic" class="empty-hint">
            埋点已就绪，等待 Master / 新版 Worker 上报下一笔 OSS 读写流量
          </div>
          <EChart v-else :option="hourlyTrafficOption" height="220px" />
        </div>

        <div class="card">
          <div class="row-between" style="margin-bottom: 6px">
            <h3 style="margin: 0"><Database :size="15" />近 14 天 OSS 每日新增缓存上传量</h3>
            <span class="sub mono" style="margin: 0">基于 cache_objects 登记口径</span>
          </div>
          <div v-if="!hasCacheUploads" class="empty-hint">近 14 天暂无新增缓存对象记录</div>
          <EChart v-else :option="cacheDailyUploadsOption" height="220px" />
        </div>
      </div>

      <!-- 24h Breakdown Tables -->
      <div class="grid-2 mt">
        <div class="card">
          <div class="row-between" style="margin-bottom: 8px">
            <h3 style="margin: 0">24h 按资源类别流量拆账</h3>
            <span class="sub" style="margin: 0">定位计费下行与写入大户</span>
          </div>
          <div v-if="!telemetry.by_category_24h.length" class="empty-hint">近 24 小时暂无类别埋点数据</div>
          <table v-else class="tbl">
            <thead>
              <tr>
                <th>类别</th>
                <th>OSS 下行 (GET)</th>
                <th>OSS 上行 (PUT)</th>
                <th>本机省流</th>
                <th>HEAD / DEL</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in telemetry.by_category_24h" :key="c.category">
                <td>
                  <span class="mono">{{ c.category }}</span>
                  <div class="sub" style="margin: 0; font-size: 11px">{{ kindLabel(c.category) }}</div>
                </td>
                <td class="mono" style="color: #f87171">
                  {{ fmtBytes(c.get_bytes) }}
                  <span class="sub">({{ fmtInt(c.get_ops) }})</span>
                </td>
                <td class="mono" style="color: #38bdf8">
                  {{ fmtBytes(c.put_bytes) }}
                  <span class="sub">({{ fmtInt(c.put_ops) }})</span>
                </td>
                <td class="mono" style="color: #4ade80">
                  {{ fmtBytes(c.local_saved_bytes) }}
                  <span class="sub">({{ fmtInt(c.local_saved_ops) }})</span>
                </td>
                <td class="mono">{{ fmtInt(c.head_ops) }} / {{ fmtInt(c.delete_ops) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="card">
          <div class="row-between" style="margin-bottom: 8px">
            <h3 style="margin: 0">24h 按节点来源流量拆账</h3>
            <span class="sub" style="margin: 0">区分 Master 与各 Worker 节点</span>
          </div>
          <div v-if="!telemetry.by_source_24h.length" class="empty-hint">近 24 小时暂无节点埋点数据</div>
          <table v-else class="tbl">
            <thead>
              <tr>
                <th>节点</th>
                <th>OSS 下行 (GET)</th>
                <th>OSS 上行 (PUT)</th>
                <th>本机省流</th>
                <th>HEAD / DEL</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in telemetry.by_source_24h" :key="`${s.source_role}:${s.source_id}`">
                <td class="mono">
                  <span class="badge" :class="s.source_role === 'master' ? 'b-info' : 'b-muted'" style="margin-right: 6px">
                    {{ s.source_role }}
                  </span>
                  {{ s.source_id }}
                </td>
                <td class="mono" style="color: #f87171">
                  {{ fmtBytes(s.get_bytes) }}
                  <span class="sub">({{ fmtInt(s.get_ops) }})</span>
                </td>
                <td class="mono" style="color: #38bdf8">
                  {{ fmtBytes(s.put_bytes) }}
                  <span class="sub">({{ fmtInt(s.put_ops) }})</span>
                </td>
                <td class="mono" style="color: #4ade80">
                  {{ fmtBytes(s.local_saved_bytes) }}
                  <span class="sub">({{ fmtInt(s.local_saved_ops) }})</span>
                </td>
                <td class="mono">{{ fmtInt(s.head_ops) }} / {{ fmtInt(s.delete_ops) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Local Host Storage Waterline (moved from public StatusTab into admin-only StorageTab) -->
      <div class="card mt">
        <div class="row-between" style="margin-bottom: 10px">
          <h3 style="margin: 0"><HardDrive :size="15" />本机存储水平线（整盘 / 分层缓存 / 并发工作区）</h3>
          <span class="sub" style="margin: 0">每 60s 采样宿主机磁盘与共享缓存池（已排除 work/ 硬链接重复计数），实时对照高/低水位与保底红线</span>
        </div>
        <div v-if="!telemetry.hosts.length" class="empty-hint">暂无在线宿主机上报存储遥测</div>
        <div v-else class="host-grid">
          <div v-for="h in telemetry.hosts" :key="`storage-${h.hostname}`" class="host-card">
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
      </template>
    </template>
  </section>
</template>
