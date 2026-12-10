<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import dayjs from "dayjs";
import relativeTime from "dayjs/plugin/relativeTime";
import "dayjs/locale/zh-cn";
import type { EChartsCoreOption } from "echarts/core";
import {
  Activity,
  AlertTriangle,
  ArrowDownToLine,
  Check,
  Clock,
  Copy,
  Download,
  ExternalLink,
  KeyRound,
  Layers,
  ListChecks,
  Lock,
  LogOut,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  Search,
  Server,
  ShieldCheck,
  Sliders,
  Trash2,
  X,
  Zap,
} from "lucide-vue-next";
import EChart from "./components/EChart.vue";
import {
  BASE_PREFIX,
  apiFetch,
  type AdminOverview,
  type IssueTokenResp,
  type JobDetail,
  type JobListResp,
  type JobSummary,
  type JobTimeoutBoostResp,
  type PublicStatus,
  type TimeoutBoostPolicy,
  type WorkerView,
} from "./api";

dayjs.extend(relativeTime);
dayjs.locale("zh-cn");

type Tab = "status" | "workers" | "jobs" | "policy" | "tokens";
const VALID_TABS: Tab[] = ["status", "workers", "jobs", "policy", "tokens"];

function parseInitialParams() {
  const qs = new URLSearchParams(window.location.search);
  const qTab = qs.get("tab") as Tab | null;
  const initTab: Tab =
    qTab && VALID_TABS.includes(qTab)
      ? qTab
      : window.location.pathname.startsWith("/admin")
        ? "workers"
        : "status";
  return {
    tab: initTab,
    status: qs.get("status") || "",
    kind: qs.get("kind") || "",
    tier: qs.get("tier") || "",
    worker: qs.get("worker") || "",
    window: qs.get("window") || "",
    after: qs.get("after") || "",
    before: qs.get("before") || "",
    sort: qs.get("sort") || "created_desc",
    q: qs.get("q") || "",
    page: Math.max(1, Number(qs.get("page") || 1) || 1),
  };
}

const init = parseInitialParams();
const tab = ref<Tab>(init.tab);
const adminToken = ref<string>(sessionStorage.getItem("gb_ci_admin_token") || "");
const tokenInput = ref("");
const authed = computed(() => adminToken.value.length > 0);
const showLoginModal = ref(false);
const loginError = ref("");
const loggingIn = ref(false);
const errorMsg = ref("");
const refreshing = ref(false);
const copiedKey = ref("");
const nowMs = ref(Date.now());

const pubStatus = ref<PublicStatus | null>(null);
const overview = ref<AdminOverview | null>(null);
const workers = ref<WorkerView[]>([]);
const jobs = ref<JobSummary[]>([]);
const jobsTotal = ref(0);
const jobPage = ref(init.page);
const jobPageSize = ref(15);
const jobTotalPages = ref(1);
const jobSearch = ref(init.q);
const jobFilterStatus = ref(init.status);
const jobFilterKind = ref(init.kind);
const jobFilterTier = ref(init.tier);
const jobFilterWorker = ref(init.worker);
const jobFilterWindow = ref(init.window);
const jobFilterAfter = ref(init.after);
const jobFilterBefore = ref(init.before);
const jobSort = ref(init.sort);
const tiers = ref<Record<string, { cpus: number; memory_mb: number }>>({});

const workerFilterOptions = computed(() => {
  const ids = new Set<string>();
  for (const w of workers.value) {
    if (w.worker_id) ids.add(w.worker_id);
  }
  if (jobFilterWorker.value) ids.add(jobFilterWorker.value);
  return Array.from(ids).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
});

const selectedJob = ref<JobDetail | null>(null);
const logContent = ref("");
const logOffset = ref(0);
const logFinished = ref(false);
const logSearch = ref("");
const logErrorsOnly = ref(false);
const logAutoScroll = ref(true);
const logBoxEl = ref<HTMLDivElement | null>(null);

const issueForm = ref({ worker_id: "std-1", tier: "standard", trust: "trusted", days: 365 });
const issuedToken = ref<IssueTokenResp | null>(null);

const timeoutBoostPolicy = ref<TimeoutBoostPolicy | null>(null);
const policyFormDirty = ref(false);
const policySaving = ref(false);
const policyMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);
const policyForm = ref({
  enabled: true,
  max_compile_hours: 8,
  max_replay_hours: 8,
  max_concurrent_boosted_global: 0,
  max_concurrent_boosted_per_submitter: 0,
});

interface TierTimeoutDraft {
  compile_min: number;
  replay_min: number;
  dep_compile_min: number;
  cache_fetch_min: number;
  job_min: number;
  dirty: boolean;
}
const tierTimeoutForms = ref<Record<string, TierTimeoutDraft>>({});
const tierSaving = ref<Record<string, boolean>>({});
const tierMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);

const jobBoostForm = ref({
  add_compile_hours: 0,
  add_replay_hours: 1,
  reason: "admin manual boost",
});
const jobBoostBusy = ref(false);
const jobBoostMsg = ref<{ kind: "ok" | "err"; text: string } | null>(null);

function syncTierFormsFromServer(pol: TimeoutBoostPolicy, forceTier?: string) {
  const next = { ...tierTimeoutForms.value };
  for (const [name, tv] of Object.entries(pol.tiers || {})) {
    const existing = next[name];
    if (existing && existing.dirty && forceTier !== name) continue;
    next[name] = {
      compile_min: Math.round((tv.base_compile_timeout_s || 0) / 60),
      replay_min: Math.round((tv.base_replay_timeout_s || 0) / 60),
      dep_compile_min: Math.round((tv.base_dep_compile_timeout_s ?? 3600) / 60),
      cache_fetch_min: Math.round((tv.base_cache_fetch_timeout_s ?? 900) / 60),
      job_min: Math.round((tv.raw_job_timeout_s ?? tv.base_job_timeout_s ?? 0) / 60),
      dirty: false,
    };
  }
  tierTimeoutForms.value = next;
}

function syncPolicyFormFromServer(pol: TimeoutBoostPolicy) {
  policyForm.value = {
    enabled: pol.enabled,
    max_compile_hours: Math.round((pol.max_compile_timeout_s / 3600) * 100) / 100,
    max_replay_hours: Math.round((pol.max_replay_timeout_s / 3600) * 100) / 100,
    max_concurrent_boosted_global: pol.max_concurrent_boosted_global,
    max_concurrent_boosted_per_submitter: pol.max_concurrent_boosted_per_submitter,
  };
  policyFormDirty.value = false;
  syncTierFormsFromServer(pol);
}

function fmtDurationSec(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec)) return "-";
  if (sec === 0) return "0s";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  if (h > 0 && m === 0 && s === 0) return `${h}h`;
  if (h > 0 && s === 0) return `${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m ${s}s`;
  if (m > 0 && s === 0) return `${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

function fmtBoostBadge(extraCompile?: number, extraReplay?: number): string {
  const c = extraCompile || 0;
  const r = extraReplay || 0;
  const parts: string[] = [];
  if (c > 0) parts.push(`+${fmtDurationSec(c)}编`);
  if (r > 0) parts.push(`+${fmtDurationSec(r)}放`);
  return parts.join(" / ");
}

let pollTimer: number | null = null;
let logTimer: number | null = null;
let clockTimer: number | null = null;

function syncUrlState() {
  const qs = new URLSearchParams();
  if (tab.value !== "status") qs.set("tab", tab.value);
  if (tab.value === "jobs") {
    if (jobFilterStatus.value) qs.set("status", jobFilterStatus.value);
    if (jobFilterKind.value) qs.set("kind", jobFilterKind.value);
    if (jobFilterTier.value) qs.set("tier", jobFilterTier.value);
    if (jobFilterWorker.value) qs.set("worker", jobFilterWorker.value);
    if (jobFilterWindow.value) qs.set("window", jobFilterWindow.value);
    if (jobFilterWindow.value === "custom") {
      if (jobFilterAfter.value) qs.set("after", jobFilterAfter.value);
      if (jobFilterBefore.value) qs.set("before", jobFilterBefore.value);
    }
    if (jobSort.value && jobSort.value !== "created_desc") qs.set("sort", jobSort.value);
    if (jobSearch.value.trim()) qs.set("q", jobSearch.value.trim());
    if (jobPage.value > 1) qs.set("page", String(jobPage.value));
  }
  const query = qs.toString();
  const basePath = BASE_PREFIX ? `${BASE_PREFIX}/` : "/";
  const nextUrl = query ? `${basePath}?${query}` : basePath;
  if (window.location.pathname + window.location.search !== nextUrl) {
    window.history.replaceState(null, "", nextUrl);
  }
}

function badgeClass(status: string | null): string {
  if (!status) return "b-muted";
  if (["online", "accepted", "archived"].includes(status)) return "b-ok";
  if (["running", "queued", "draining", "pending"].includes(status)) return "b-warn";
  if (["rejected", "error", "offline", "conflict"].includes(status)) return "b-err";
  return "b-info";
}

function fmtMs(ms: number | null | undefined): string {
  if (ms == null) return "-";
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60_000).toFixed(1)}m`;
}

function fmtPoints(pts: number | null | undefined): string {
  if (pts == null || pts <= 0) return "";
  return `${pts.toLocaleString("en-US")} 分`;
}

function pointsBadgeClass(pts: number | null | undefined): string {
  if (pts == null) return "b-muted";
  if (pts >= 1000) return "b-gold";
  if (pts >= 100) return "b-warn";
  return "b-muted";
}

const PROBLEM_DESK_SLUGS = [
  "no-three-in-line",
  "twin-primes",
  "square-packing",
  "quadratic-primes",
  "hash-collision-lab",
  "log-rank",
  "joshi-abc",
  "erdos",
  "odd-perfect",
  "legendre",
  "sieve-parity",
  "neg-moments",
];

function taskWebUrl(taskId: string | null | undefined): string | null {
  if (!taskId || taskId.startsWith("internal:")) return null;
  const q = encodeURIComponent(taskId);
  if (taskId.startsWith("L-goldbach-")) {
    return `https://www.goldbach.tech/?lang=zh&lemma=${q}`;
  }
  for (const slug of PROBLEM_DESK_SLUGS) {
    if (taskId.startsWith(`L-${slug}-`)) {
      return `https://www.goldbach.tech/problems/${slug}/?lang=zh&lemma=${q}`;
    }
  }
  if (taskId.startsWith("L-")) {
    return `https://www.goldbach.tech/?lang=zh&lemma=${q}`;
  }
  return null;
}

function fmtPct(rate: number | null | undefined): string {
  if (rate == null) return "-";
  return `${(rate * 100).toFixed(1)}%`;
}

function fmtMemMb(mb: number | null | undefined): string {
  if (mb == null || mb <= 0) return "0M";
  if (mb < 1024) return `${Math.round(mb)}M`;
  return `${(mb / 1024).toFixed(2)}G`;
}

function fmtQuotaG(mb: number | null | undefined): string {
  if (!mb || mb <= 0) return "-";
  const g = mb / 1024;
  return Number.isInteger(g) ? `${g}G` : `${g.toFixed(1)}G`;
}

function fmtHourShort(iso: string): string {
  return dayjs(iso).format("HH:mm");
}

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return dayjs(iso).format("YYYY/MM/DD HH:mm:ss");
}

function fmtRelative(iso: string | null | undefined): string {
  if (!iso) return "-";
  void nowMs.value;
  return dayjs(iso).fromNow();
}

function fmtElapsed(startedAt: string | null | undefined, finishedAt?: string | null): string {
  if (!startedAt) return "";
  const start = Date.parse(startedAt);
  if (Number.isNaN(start)) return "";
  const end = finishedAt ? Date.parse(finishedAt) : nowMs.value;
  const sec = Math.max(0, Math.floor((end - start) / 1000));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

const ERROR_LABELS: Record<string, { label: string; infra: boolean }> = {
  compile_error: { label: "Lean 编译错误", infra: false },
  statement_mismatch: { label: "定理命题不匹配", infra: false },
  statement_type_error: { label: "命题类型检查失败", infra: false },
  goal_mismatch: { label: "目标命题不一致", infra: false },
  axiom_violation: { label: "非法公理 / sorryAx", infra: false },
  static_guard_failed: { label: "静态守卫拦截", infra: false },
  oom_killed: { label: "提交编译 OOM", infra: true },
  dep_compile_oom: { label: "冷依赖编译 OOM", infra: true },
  dep_compile_error: { label: "官方依赖编译失败", infra: true },
  compile_timeout: { label: "提交编译超时", infra: true },
  dep_compile_timeout: { label: "冷依赖编译超时", infra: true },
  replay_timeout: { label: "Leck 内核重放超时", infra: true },
  statement_timeout: { label: "题面核验超时", infra: true },
  statement_oom: { label: "题面核验 OOM", infra: true },
  statement_resource_exhausted: { label: "题面展开资源耗尽", infra: true },
  statement_import_error: { label: "题面导入解析异常", infra: true },
  statement_setup_error: { label: "题面核验环境异常", infra: true },
  statement_worker_error: { label: "Leck 题面 Worker 异常", infra: true },
  source_revision_unavailable: { label: "锁定提交源码不可用", infra: true },
  cache_fetch_timeout: { label: "缓存/源码下载超时", infra: true },
  job_timeout: { label: "整单硬超时", infra: true },
  worker_exception: { label: "Worker 内部异常", infra: true },
};

function errorMeta(code: string): { label: string; infra: boolean } {
  return (
    ERROR_LABELS[code] || {
      label: code,
      infra: code.includes("timeout") || code.includes("oom") || code.includes("worker"),
    }
  );
}

const passRate24h = computed(() => {
  const ps = pubStatus.value;
  if (!ps || ps.jobs_24h_total === 0) return null;
  return ps.jobs_24h_accepted / ps.jobs_24h_total;
});

const hourlyMax = computed(() => {
  const buckets = pubStatus.value?.hourly_24h || [];
  let max = 0;
  for (const b of buckets) {
    const tot = b.accepted + b.rejected + b.error;
    if (tot > max) max = tot;
  }
  return max;
});

const throughputChartOption = computed<EChartsCoreOption>(() => {
  const buckets = pubStatus.value?.hourly_24h || [];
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
  const hosts = pubStatus.value?.hosts || [];
  const histMap = pubStatus.value?.host_history || {};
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
  (pubStatus.value?.error_breakdown_24h || []).reduce((acc, item) => acc + item.count, 0),
);

const stageCards = computed(() => {
  const st = pubStatus.value?.stage_latency_24h;
  return [
    { name: "1. 缓存 / 源码拉取", p50: st?.cache_fetch_p50_ms, p95: st?.cache_fetch_p95_ms },
    { name: "2. 冷依赖补编", p50: st?.dep_compile_p50_ms, p95: st?.dep_compile_p95_ms },
    { name: "3. 用户提交编译", p50: st?.compile_p50_ms, p95: st?.compile_p95_ms },
    { name: "4. Leck 内核重放", p50: st?.leck_replay_p50_ms, p95: st?.leck_replay_p95_ms },
  ];
});

interface ParsedLogLine {
  no: number;
  text: string;
  cls: string;
  isHighlight: boolean;
}

const parsedLogLines = computed<ParsedLogLine[]>(() => {
  if (!logContent.value) return [];
  const raw = logContent.value.split("\n");
  const out: ParsedLogLine[] = [];
  const q = logSearch.value.trim().toLowerCase();
  for (let i = 0; i < raw.length; i++) {
    const line = raw[i];
    const low = line.toLowerCase();
    let cls = "";
    let isErrOrWarn = false;
    const isInfoPrefix =
      line.startsWith("[LECK] Freezing expected goal") ||
      line.startsWith("[LECK] Running:") ||
      line.startsWith("[STMT] Running:") ||
      line.startsWith("[PHASE]") ||
      line.startsWith("[BOOST]");
    if (line.includes("[OOM-BACKOFF]") || (!isInfoPrefix && low.includes("oom"))) {
      cls = "log-oom";
      isErrOrWarn = true;
    } else if (
      line.includes("[FAIL]") ||
      (!isInfoPrefix &&
        (low.includes("error:") ||
          /\b(?:traceback|worker_exception|unhandled exception|exception:)\b/i.test(line) ||
          low.includes("aborting") ||
          low.includes("terminating") ||
          low.includes("failed")))
    ) {
      cls = "log-err";
      isErrOrWarn = true;
    } else if (low.includes("warning:") || line.includes("[WARN]")) {
      cls = "log-warn";
      isErrOrWarn = true;
    } else if (line.includes("[PASS]") || line.includes("[OK]") || line.includes("ACCEPTED") || line.startsWith("[BOOST]")) {
      cls = "log-ok";
    } else if (line.startsWith("===")) {
      cls = "log-meta";
    }
    if (logErrorsOnly.value && !isErrOrWarn) continue;
    if (q && !low.includes(q)) continue;
    out.push({ no: i + 1, text: line, cls, isHighlight: isErrOrWarn });
  }
  return out;
});

function localDateTimeToUtcIso(val: string): string | null {
  if (!val || !val.trim()) return null;
  const d = new Date(val);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

function buildJobsUrl(): string {
  const qs = new URLSearchParams();
  qs.set("page", String(jobPage.value));
  qs.set("page_size", String(jobPageSize.value));
  if (jobFilterStatus.value) qs.set("status", jobFilterStatus.value);
  if (jobFilterKind.value) qs.set("kind", jobFilterKind.value);
  if (jobFilterTier.value) qs.set("tier", jobFilterTier.value);
  if (jobFilterWorker.value) qs.set("worker_id", jobFilterWorker.value);
  if (jobFilterWindow.value === "custom") {
    const afterIso = localDateTimeToUtcIso(jobFilterAfter.value);
    const beforeIso = localDateTimeToUtcIso(jobFilterBefore.value);
    if (afterIso) qs.set("created_after", afterIso);
    if (beforeIso) qs.set("created_before", beforeIso);
  } else if (jobFilterWindow.value) {
    qs.set("since_hours", jobFilterWindow.value);
  }
  if (jobSort.value && jobSort.value !== "created_desc") {
    qs.set("sort", jobSort.value);
  }
  if (jobSearch.value.trim()) qs.set("q", jobSearch.value.trim());
  const prefix = authed.value ? "/api/admin/v1/jobs" : "/api/public/v1/jobs";
  return `${prefix}?${qs.toString()}`;
}

async function refreshJobsOnly() {
  refreshing.value = true;
  try {
    syncUrlState();
    const jl = await apiFetch<JobListResp>(buildJobsUrl(), authed.value ? adminToken.value : undefined);
    jobs.value = jl.items;
    jobsTotal.value = jl.total;
    jobTotalPages.value = jl.total_pages;
    if (jobPage.value > jl.total_pages) {
      jobPage.value = jl.total_pages;
    }
  } catch (err: unknown) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    refreshing.value = false;
  }
}

async function refreshAll() {
  refreshing.value = true;
  try {
    errorMsg.value = "";
    const status = await apiFetch<PublicStatus>("/api/public/v1/status");
    pubStatus.value = status;
    if (!authed.value) {
      const [ws, jl] = await Promise.all([
        apiFetch<WorkerView[]>("/api/public/v1/workers"),
        apiFetch<JobListResp>(buildJobsUrl()),
      ]);
      overview.value = null;
      workers.value = ws;
      jobs.value = jl.items;
      jobsTotal.value = jl.total;
      jobTotalPages.value = jl.total_pages;
      const pubTiers: Record<string, { cpus: number; memory_mb: number }> = {};
      for (const t of status.tiers || []) {
        pubTiers[t.tier] = { cpus: 0, memory_mb: 0 };
      }
      tiers.value = pubTiers;
      return;
    }
    const [ov, ws, jl, ts, tbPol] = await Promise.all([
      apiFetch<AdminOverview>("/api/admin/v1/overview", adminToken.value),
      apiFetch<WorkerView[]>("/api/admin/v1/workers", adminToken.value),
      apiFetch<JobListResp>(buildJobsUrl(), adminToken.value),
      apiFetch<Record<string, { cpus: number; memory_mb: number }>>("/api/admin/v1/tiers", adminToken.value),
      apiFetch<TimeoutBoostPolicy>("/api/admin/v1/policy/timeout-boost", adminToken.value).catch(() => null),
    ]);
    overview.value = ov;
    workers.value = ws;
    jobs.value = jl.items;
    jobsTotal.value = jl.total;
    jobTotalPages.value = jl.total_pages;
    tiers.value = ts && typeof ts === "object" ? ts : {};
    if (tbPol) {
      timeoutBoostPolicy.value = tbPol;
      if (!policyFormDirty.value) {
        syncPolicyFormFromServer(tbPol);
      } else {
        syncTierFormsFromServer(tbPol);
      }
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    if (msg.includes("HTTP 401") || msg.includes("HTTP 403")) {
      adminToken.value = "";
      sessionStorage.removeItem("gb_ci_admin_token");
      overview.value = null;
      timeoutBoostPolicy.value = null;
      selectedJob.value = null;
      if (tab.value === "tokens" || tab.value === "policy") tab.value = "status";
      errorMsg.value = "管理员令牌无效或已过期，已切回公开只读看板。";
    } else {
      errorMsg.value = msg;
    }
  } finally {
    refreshing.value = false;
  }
}

function openLoginModal() {
  loginError.value = "";
  tokenInput.value = "";
  showLoginModal.value = true;
}

function closeLoginModal() {
  showLoginModal.value = false;
  loginError.value = "";
  tokenInput.value = "";
}

async function loginAdmin() {
  const t = tokenInput.value.trim();
  if (!t || loggingIn.value) return;
  loggingIn.value = true;
  loginError.value = "";
  try {
    await apiFetch<AdminOverview>("/api/admin/v1/overview", t);
    adminToken.value = t;
    sessionStorage.setItem("gb_ci_admin_token", t);
    showLoginModal.value = false;
    tokenInput.value = "";
    await refreshAll();
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    loginError.value =
      msg.includes("HTTP 401") || msg.includes("HTTP 403") ? "CI_ADMIN_TOKEN 无效，请核对后重试。" : msg;
  } finally {
    loggingIn.value = false;
  }
}

function logoutAdmin() {
  adminToken.value = "";
  sessionStorage.removeItem("gb_ci_admin_token");
  overview.value = null;
  timeoutBoostPolicy.value = null;
  selectedJob.value = null;
  if (tab.value === "tokens" || tab.value === "policy") {
    tab.value = "status";
  }
  void refreshAll();
}

async function saveTimeoutBoostPolicy() {
  if (policySaving.value) return;
  policySaving.value = true;
  policyMsg.value = null;
  try {
    const payload = {
      enabled: policyForm.value.enabled,
      max_compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(policyForm.value.max_compile_hours) || 8) * 3600))),
      max_replay_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(policyForm.value.max_replay_hours) || 8) * 3600))),
      max_concurrent_boosted_global: Math.max(0, Math.round(Number(policyForm.value.max_concurrent_boosted_global) || 0)),
      max_concurrent_boosted_per_submitter: Math.max(
        0,
        Math.round(Number(policyForm.value.max_concurrent_boosted_per_submitter) || 0),
      ),
    };
    const updated = await apiFetch<TimeoutBoostPolicy>("/api/admin/v1/policy/timeout-boost", adminToken.value, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    timeoutBoostPolicy.value = updated;
    syncPolicyFormFromServer(updated);
    policyMsg.value = { kind: "ok", text: "策略已持久化到 Master kv_state 并立即生效（无需重启）。" };
  } catch (err: unknown) {
    policyMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    policySaving.value = false;
  }
}

function applyPolicyPreset(kind: "default_8_8" | "peak_guard" | "unlimited_conc") {
  policyFormDirty.value = true;
  policyMsg.value = null;
  if (kind === "default_8_8") {
    policyForm.value.enabled = true;
    policyForm.value.max_compile_hours = 8;
    policyForm.value.max_replay_hours = 8;
  } else if (kind === "peak_guard") {
    policyForm.value.max_concurrent_boosted_global = 3;
    policyForm.value.max_concurrent_boosted_per_submitter = 1;
  } else if (kind === "unlimited_conc") {
    policyForm.value.max_concurrent_boosted_global = 0;
    policyForm.value.max_concurrent_boosted_per_submitter = 0;
  }
}

async function saveTierTimeouts(tierName: string) {
  const draft = tierTimeoutForms.value[tierName];
  if (!draft || tierSaving.value[tierName]) return;
  tierSaving.value = { ...tierSaving.value, [tierName]: true };
  tierMsg.value = null;
  try {
    const payload = {
      compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.compile_min) || 1) * 60))),
      replay_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.replay_min) || 1) * 60))),
      dep_compile_timeout_s: Math.max(60, Math.min(86400, Math.round((Number(draft.dep_compile_min) || 1) * 60))),
      cache_fetch_timeout_s: Math.max(10, Math.min(86400, Math.round((Number(draft.cache_fetch_min) || 1) * 60))),
      job_timeout_s: Math.max(0, Math.min(172800, Math.round((Number(draft.job_min) || 0) * 60))),
    };
    const updated = await apiFetch<TimeoutBoostPolicy>(
      `/api/admin/v1/tiers/${encodeURIComponent(tierName)}/timeouts`,
      adminToken.value,
      { method: "PATCH", body: JSON.stringify(payload) },
    );
    timeoutBoostPolicy.value = updated;
    syncTierFormsFromServer(updated, tierName);
    tierMsg.value = {
      kind: "ok",
      text: `档位 ${tierName} 默认超时已更新并持久化（新派发任务立即生效，在跑任务不受影响）。`,
    };
  } catch (err: unknown) {
    tierMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    tierSaving.value = { ...tierSaving.value, [tierName]: false };
  }
}

async function resetTierTimeouts(tierName: string) {
  if (tierSaving.value[tierName]) return;
  tierSaving.value = { ...tierSaving.value, [tierName]: true };
  tierMsg.value = null;
  try {
    const updated = await apiFetch<TimeoutBoostPolicy>(
      `/api/admin/v1/tiers/${encodeURIComponent(tierName)}/timeouts`,
      adminToken.value,
      { method: "DELETE" },
    );
    timeoutBoostPolicy.value = updated;
    syncTierFormsFromServer(updated, tierName);
    tierMsg.value = { kind: "ok", text: `档位 ${tierName} 已恢复为 master.toml 默认超时配置。` };
  } catch (err: unknown) {
    tierMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    tierSaving.value = { ...tierSaving.value, [tierName]: false };
  }
}

async function applyJobBoost(jobId: string, addCompileS: number, addReplayS: number, customReason?: string) {
  if (jobBoostBusy.value) return;
  if (addCompileS <= 0 && addReplayS <= 0) {
    jobBoostMsg.value = { kind: "err", text: "请至少增加编译或重放其中一项时长。" };
    return;
  }
  jobBoostBusy.value = true;
  jobBoostMsg.value = null;
  try {
    const res = await apiFetch<JobTimeoutBoostResp>(
      `/api/admin/v1/jobs/${encodeURIComponent(jobId)}/timeout-boost`,
      adminToken.value,
      {
        method: "POST",
        body: JSON.stringify({
          add_compile_timeout_s: addCompileS,
          add_replay_timeout_s: addReplayS,
          reason: (customReason ?? jobBoostForm.value.reason).trim() || "admin manual boost",
        }),
      },
    );
    jobBoostMsg.value = {
      kind: "ok",
      text: `已生效：编译上限 ${fmtDurationSec(res.effective_compile_timeout_s)} · 重放上限 ${fmtDurationSec(res.effective_replay_timeout_s)} · 整单 ${fmtDurationSec(res.effective_job_timeout_s)}（运行中任务将在下次心跳热生效）`,
    };
    await refreshAll();
    if (selectedJob.value?.job_id === jobId) {
      selectedJob.value = await apiFetch<JobDetail>(
        `/api/admin/v1/jobs/${encodeURIComponent(jobId)}`,
        adminToken.value,
      );
    }
  } catch (err: unknown) {
    jobBoostMsg.value = { kind: "err", text: err instanceof Error ? err.message : String(err) };
  } finally {
    jobBoostBusy.value = false;
  }
}

const confirmDeleteWorkerId = ref<string | null>(null);

function formatZramPhys(h: { zram_used_mb: number; zram_phys_mb?: number; zram_compr_ratio: number | null }): string {
  if (h.zram_phys_mb && h.zram_phys_mb > 0) {
    return `实占 ${(h.zram_phys_mb / 1024).toFixed(1)} GiB`;
  }
  if (h.zram_used_mb > 0 && h.zram_compr_ratio && h.zram_compr_ratio > 0) {
    return `实占 ~${(h.zram_used_mb / h.zram_compr_ratio / 1024).toFixed(1)} GiB`;
  }
  return "";
}

async function toggleDrain(w: WorkerView) {
  try {
    errorMsg.value = "";
    await apiFetch(`/api/admin/v1/workers/${encodeURIComponent(w.worker_id)}/drain`, adminToken.value, {
      method: "POST",
      body: JSON.stringify({ drain: !w.drain_requested }),
    });
    await refreshAll();
  } catch (err: unknown) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function deleteWorker(w: WorkerView) {
  if (confirmDeleteWorkerId.value !== w.worker_id) {
    confirmDeleteWorkerId.value = w.worker_id;
    return;
  }
  confirmDeleteWorkerId.value = null;
  try {
    errorMsg.value = "";
    await apiFetch(`/api/admin/v1/workers/${encodeURIComponent(w.worker_id)}`, adminToken.value, {
      method: "DELETE",
    });
    await refreshAll();
  } catch (err: unknown) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function openJob(jobId: string) {
  try {
    const prefix = authed.value ? "/api/admin/v1/jobs" : "/api/public/v1/jobs";
    selectedJob.value = await apiFetch<JobDetail>(
      `${prefix}/${encodeURIComponent(jobId)}`,
      authed.value ? adminToken.value : undefined,
    );
    logContent.value = "";
    logOffset.value = 0;
    logFinished.value = false;
    logSearch.value = "";
    logErrorsOnly.value = false;
    jobBoostMsg.value = null;
    await fetchLogChunk();
  } catch (err: unknown) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function fetchLogChunk() {
  if (!selectedJob.value) return;
  const prefix = authed.value ? "/api/admin/v1/jobs" : "/api/public/v1/jobs";
  const resp = await apiFetch<{
    offset: number;
    next_offset: number;
    total_bytes: number;
    content: string;
    finished: boolean;
  }>(
    `${prefix}/${encodeURIComponent(selectedJob.value.job_id)}/log?offset=${logOffset.value}`,
    authed.value ? adminToken.value : undefined,
  );
  if (resp.content) {
    logContent.value += resp.content;
    if (logAutoScroll.value) {
      await nextTick();
      if (logBoxEl.value) {
        logBoxEl.value.scrollTop = logBoxEl.value.scrollHeight;
      }
    }
  }
  logOffset.value = resp.next_offset;
  logFinished.value = resp.finished;
  if (resp.finished && selectedJob.value && ["queued", "running"].includes(selectedJob.value.status)) {
    selectedJob.value = await apiFetch<JobDetail>(
      `${prefix}/${encodeURIComponent(selectedJob.value.job_id)}`,
      authed.value ? adminToken.value : undefined,
    );
  }
}

async function cancelJob(jobId: string) {
  if (!confirm(`确认取消作业 ${jobId}？`)) return;
  await apiFetch(`/api/admin/v1/jobs/${encodeURIComponent(jobId)}/cancel`, adminToken.value, {
    method: "POST",
    body: JSON.stringify({ reason: "cancelled by admin" }),
  });
  await refreshAll();
  if (selectedJob.value?.job_id === jobId) {
    await openJob(jobId);
  }
}

async function issueToken() {
  issuedToken.value = await apiFetch<IssueTokenResp>("/api/admin/v1/tokens/issue", adminToken.value, {
    method: "POST",
    body: JSON.stringify(issueForm.value),
  });
}

async function refreshBaseSnapshot() {
  const res = await apiFetch<{ job_id: string }>("/api/admin/v1/base-snapshot/refresh", adminToken.value, {
    method: "POST",
    body: JSON.stringify({ reason: "manual admin ui" }),
  });
  alert(`已派发底座刷新作业：${res.job_id}`);
  await refreshAll();
}

async function copyText(text: string, key = "generic") {
  await navigator.clipboard.writeText(text);
  copiedKey.value = key;
  window.setTimeout(() => {
    if (copiedKey.value === key) copiedKey.value = "";
  }, 1600);
}

function downloadLog() {
  if (!selectedJob.value) return;
  const blob = new Blob([logContent.value], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${selectedJob.value.job_id}.log`;
  a.click();
  URL.revokeObjectURL(url);
}

function closeJobModal() {
  selectedJob.value = null;
}

function onKeyDown(ev: KeyboardEvent) {
  if (ev.key === "Escape") {
    if (showLoginModal.value) {
      closeLoginModal();
    } else if (selectedJob.value) {
      closeJobModal();
    }
  }
}

function goPage(next: number) {
  const clamped = Math.max(1, Math.min(jobTotalPages.value, next));
  if (clamped === jobPage.value) return;
  jobPage.value = clamped;
  refreshJobsOnly();
}

watch(tab, () => {
  syncUrlState();
});

watch(
  [
    jobFilterStatus,
    jobFilterKind,
    jobFilterTier,
    jobFilterWorker,
    jobFilterWindow,
    jobFilterAfter,
    jobFilterBefore,
    jobSort,
    jobPageSize,
  ],
  () => {
    jobPage.value = 1;
    syncUrlState();
    refreshJobsOnly();
  },
);

onMounted(() => {
  refreshAll();
  window.addEventListener("keydown", onKeyDown);
  pollTimer = window.setInterval(refreshAll, 5000);
  clockTimer = window.setInterval(() => {
    nowMs.value = Date.now();
  }, 1000);
  logTimer = window.setInterval(() => {
    if (selectedJob.value && !logFinished.value) fetchLogChunk();
  }, 2500);
});

onUnmounted(() => {
  window.removeEventListener("keydown", onKeyDown);
  if (pollTimer) clearInterval(pollTimer);
  if (clockTimer) clearInterval(clockTimer);
  if (logTimer) clearInterval(logTimer);
});
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-dot"></span>
        <span>Goldbach CI v4</span>
        <span class="badge b-info">{{ pubStatus?.service_version || "4.2.15" }}</span>
      </div>
      <nav class="tabs">
        <button class="tab" :class="{ active: tab === 'status' }" @click="tab = 'status'">
          <Activity :size="15" />集群状态
        </button>
        <button class="tab" :class="{ active: tab === 'workers' }" @click="tab = 'workers'">
          <Server :size="15" />{{ authed ? "节点管理" : "节点监控" }}
        </button>
        <button class="tab" :class="{ active: tab === 'jobs' }" @click="tab = 'jobs'">
          <ListChecks :size="15" />{{ authed ? "作业与日志" : "作业队列" }}
        </button>
        <button v-if="authed" class="tab" :class="{ active: tab === 'policy' }" @click="tab = 'policy'">
          <Sliders :size="15" />策略配置
        </button>
        <button v-if="authed" class="tab" :class="{ active: tab === 'tokens' }" @click="tab = 'tokens'">
          <KeyRound :size="15" />JWT 签发
        </button>
        <span v-if="authed" class="badge b-ok" style="margin-left: 6px; display: inline-flex; align-items: center; gap: 4px">
          <ShieldCheck :size="13" />管理模式
        </span>
        <span v-else class="badge b-muted" style="margin-left: 6px">公开只读</span>
        <button v-if="authed" class="tab" @click="logoutAdmin">
          <LogOut :size="14" />退出管理
        </button>
        <button v-else class="tab" @click="openLoginModal">
          <Lock :size="14" />管理员登录
        </button>
      </nav>
    </header>

    <div v-if="errorMsg" class="error-banner">{{ errorMsg }}</div>

    <!-- Public Cluster Status -->
    <section v-if="tab === 'status' && pubStatus">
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
                {{ h.workers_online }} 在线 / {{ h.workers_busy }} 忙碌 · 更新于 {{ fmtRelative(h.sampled_at) }}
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

    <!-- Workers (Public Read-Only / Admin Actionable) -->
    <section v-else-if="tab === 'workers'">
      <div class="grid-4" v-if="authed && overview">
        <div class="card">
          <h3>24h P95 耗时</h3>
          <div class="kpi">{{ fmtMs(overview.p95_total_ms_24h) }}</div>
          <div class="sub">中位 {{ fmtMs(overview.median_total_ms_24h) }}</div>
        </div>
        <div class="card">
          <h3>待归档 PR 队列</h3>
          <div class="kpi">{{ overview.archive_pending }}</div>
          <div class="sub">Merge Train 自动批量合入</div>
        </div>
        <div class="card">
          <h3>Outbox 待投递回调</h3>
          <div class="kpi">{{ overview.outbox_pending }}</div>
          <div class="sub">指数退避保证不丢裁决</div>
        </div>
        <div class="card">
          <h3>底座维护</h3>
          <button class="btn secondary" style="margin-top: 6px" @click="refreshBaseSnapshot">手动触发底座快照刷新</button>
          <div class="sub">派发至 grh 节点重建</div>
        </div>
      </div>

      <div class="card">
        <div class="row-between" style="margin-bottom: 10px">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <h3 style="margin: 0"><Server :size="15" />Worker 节点列表 ({{ workers.length }})</h3>
            <span v-if="!authed" class="sub" style="margin: 0">公开只读视图 · 管理员登录后可执行排空、恢复与删除节点操作</span>
          </div>
          <button class="btn secondary" @click="refreshAll">
            <RefreshCw :size="14" :class="{ spin: refreshing }" />立即刷新
          </button>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Worker ID / 版本</th>
                <th>档位 / 信任</th>
                <th>状态</th>
                <th>当前任务与阶段</th>
                <th>单 Worker 用量 / 配额</th>
                <th>完成 / 失败</th>
                <th>最近心跳</th>
                <th v-if="authed">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="w in workers" :key="w.worker_id">
                <td class="mono">
                  <div style="display: flex; align-items: center; gap: 6px">
                    <span>{{ w.worker_id }}</span>
                    <span
                      v-if="w.worker_version"
                      class="badge"
                      :class="w.worker_version === pubStatus?.service_version ? 'b-ok' : 'b-warn'"
                      :title="w.worker_version === pubStatus?.service_version ? '已对齐最新版本' : '旧版本，待平滑重启'"
                    >
                      v{{ w.worker_version }}
                    </span>
                  </div>
                  <div v-if="w.hostname" class="sub" style="margin-top: 2px">@{{ w.hostname }}</div>
                </td>
                <td>
                  <span class="badge b-info">{{ w.tier }}</span>
                  <span class="badge b-muted" style="margin-left: 4px">{{ w.trust }}</span>
                </td>
                <td><span class="badge" :class="badgeClass(w.status)">{{ w.status }}</span></td>
                <td class="mono">
                  <template v-if="w.active_job_id">
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <button class="link-btn" @click="openJob(w.active_job_id)">{{ w.active_job_id }}</button>
                      <span
                        v-if="w.active_job_points != null && w.active_job_points > 0"
                        class="badge"
                        :class="pointsBadgeClass(w.active_job_points)"
                        :title="`题目当前实时悬赏分数：${w.active_job_points}`"
                      >
                        {{ fmtPoints(w.active_job_points) }}
                      </span>
                      <span
                        v-if="w.active_job_started_at"
                        class="badge"
                        :class="(nowMs - Date.parse(w.active_job_started_at)) >= 3600000 ? 'b-warn' : 'b-muted'"
                        :title="`任务开始于 ${fmtTime(w.active_job_started_at)}`"
                      >
                        已跑 {{ fmtElapsed(w.active_job_started_at) }}
                      </span>
                    </div>
                    <div v-if="w.active_job_submitter || w.active_job_task_id" class="sub" style="margin-top: 2px; color: var(--text)">
                      <span v-if="w.active_job_submitter">@{{ w.active_job_submitter }}</span>
                      <span v-if="w.active_job_submitter && w.active_job_task_id"> · </span>
                      <a
                        v-if="w.active_job_task_id && taskWebUrl(w.active_job_task_id)"
                        :href="taskWebUrl(w.active_job_task_id)!"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="task-link"
                        :title="`在新标签页打开主站题目：${w.active_job_task_id}`"
                      >
                        {{ w.active_job_task_id }}
                      </a>
                      <span v-else-if="w.active_job_task_id" :title="w.active_job_task_id">{{ w.active_job_task_id }}</span>
                      <span v-if="w.active_job_file_count > 0" style="color: var(--muted)"> ({{ w.active_job_file_count }}f)</span>
                    </div>
                    <div class="sub">
                      <span class="badge b-muted" style="margin-right: 4px">{{ w.active_stage }}</span>
                      <span v-if="w.active_progress">{{ w.active_progress }}</span>
                      <span
                        v-if="w.active_stage === 'replaying' && w.active_job_compiled_at"
                        style="margin-left: 4px"
                        :title="`编译完成进入 Leck 重放于 ${fmtTime(w.active_job_compiled_at)}`"
                      >
                        · 重放 {{ fmtElapsed(w.active_job_compiled_at) }}
                      </span>
                    </div>
                  </template>
                  <span v-else class="sub">空闲</span>
                </td>
                <td class="mono" style="min-width: 245px">
                  <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px">
                    <span>CPU {{ w.worker_cpu_cores.toFixed(2) }} / {{ w.worker_cpu_limit ? `${w.worker_cpu_limit}C` : "-" }}</span>
                    <span
                      v-if="w.active_sandboxes > 0"
                      class="badge b-warn"
                      :title="`当前运行中的隔离编译/核验进程数：${w.active_sandboxes}`"
                    >
                      并发 ×{{ w.active_sandboxes }}
                    </span>
                    <span v-else class="badge b-muted">待机</span>
                  </div>
                  <div
                    style="margin-top: 3px; font-size: 12px"
                    :title="`物理 RAM ${fmtMemMb(w.worker_ram_mb)} / ${fmtQuotaG(w.worker_mem_limit_mb)} · ZRAM ${fmtMemMb(w.worker_swap_mb)}${w.worker_swap_limit_mb ? ' / ' + fmtQuotaG(w.worker_swap_limit_mb) : ''} · 合计 ${fmtMemMb(w.worker_mem_mb)} (峰 ${fmtMemMb(w.worker_peak_mem_mb)})`"
                  >
                    <span>物理 {{ fmtMemMb(w.worker_ram_mb) }}/{{ fmtQuotaG(w.worker_mem_limit_mb) }}</span>
                    <template v-if="w.worker_swap_limit_mb > 0 || w.worker_swap_mb >= 16">
                      <span class="sub"> · ZRAM </span>
                      <span :style="{ color: w.worker_swap_mb >= 16 ? 'var(--warn)' : 'var(--muted)' }">
                        {{ fmtMemMb(w.worker_swap_mb) }}<template v-if="w.worker_swap_limit_mb > 0">/{{ fmtQuotaG(w.worker_swap_limit_mb) }}</template>
                      </span>
                    </template>
                  </div>
                  <div
                    v-if="w.worker_swap_mb >= 16 || w.worker_peak_mem_mb > w.worker_mem_mb + 64"
                    class="sub"
                    style="margin-top: 1px; font-size: 11px"
                  >
                    合计 {{ fmtMemMb(w.worker_mem_mb) }}/{{ fmtQuotaG(w.worker_mem_limit_mb + w.worker_swap_limit_mb) }}
                    <span v-if="w.worker_peak_mem_mb > w.worker_mem_mb + 64">
                      · 峰 {{ fmtMemMb(w.worker_peak_mem_mb) }}
                    </span>
                  </div>
                  <div
                    class="bar bar-stacked"
                    :title="`蓝=物理 RAM (${fmtMemMb(w.worker_ram_mb)}) · 橙=ZRAM (${fmtMemMb(w.worker_swap_mb)}) · 总池 ${fmtQuotaG(w.worker_mem_limit_mb + w.worker_swap_limit_mb)}`"
                  >
                    <span
                      class="bar-seg-ram"
                      :style="{
                        width: Math.min(100, (w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_ram_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0) + '%',
                      }"
                    ></span>
                    <span
                      v-if="w.worker_swap_mb > 0"
                      class="bar-seg-zram"
                      :style="{
                        width: Math.min(
                          Math.max(0, 100 - ((w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_ram_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0)),
                          (w.worker_mem_limit_mb + w.worker_swap_limit_mb) > 0 ? (w.worker_swap_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 : 0,
                        ) + '%',
                      }"
                    ></span>
                    <span
                      v-if="w.worker_mem_limit_mb > 0 && w.worker_swap_limit_mb > 0"
                      class="bar-divider"
                      :style="{ left: (w.worker_mem_limit_mb / (w.worker_mem_limit_mb + w.worker_swap_limit_mb)) * 100 + '%' }"
                    ></span>
                  </div>
                </td>
                <td class="mono">{{ w.jobs_completed }} / {{ w.jobs_failed }}</td>
                <td class="sub mono" :title="fmtTime(w.last_heartbeat_at)">{{ fmtRelative(w.last_heartbeat_at) }}</td>
                <td v-if="authed">
                  <button
                    v-if="w.status === 'offline'"
                    class="btn danger sm"
                    @click="deleteWorker(w)"
                    @blur="confirmDeleteWorkerId === w.worker_id && (confirmDeleteWorkerId = null)"
                  >
                    <Trash2 :size="14" />
                    {{ confirmDeleteWorkerId === w.worker_id ? "确认删除?" : "删除节点" }}
                  </button>
                  <button v-else class="btn secondary sm" @click="toggleDrain(w)">
                    <PlayCircle v-if="w.drain_requested" :size="14" />
                    <PauseCircle v-else :size="14" />
                    {{ w.drain_requested ? "恢复接客" : "排空维护" }}
                  </button>
                </td>
              </tr>
              <tr v-if="!workers.length">
                <td :colspan="authed ? 8 : 7" class="sub" style="text-align: center; padding: 24px">暂无 Worker 上报心跳</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Jobs & Live Logs (Public Read-Only / Admin Actionable) -->
    <section v-else-if="tab === 'jobs'">
      <div class="card" style="margin-bottom: 16px">
        <div class="row-between" style="margin-bottom: 12px">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <h3 style="margin: 0"><ListChecks :size="15" />作业队列与历史 ({{ jobsTotal }})</h3>
            <span v-if="!authed" class="sub" style="margin: 0">
              公开只读视图 · 点击任意作业可查看提交人、题目与实时编译进度日志（取消任务等写操作需管理员登录）
            </span>
          </div>
          <div class="form-row" style="margin: 0">
            <input
              v-model="jobSearch"
              class="input mono"
              style="width: 240px"
              placeholder="搜索 Job / 题目 / 模块 / 提交人 / Worker"
              @keyup.enter="jobPage = 1; refreshJobsOnly()"
            />
            <select v-model="jobFilterStatus" class="input">
              <option value="">全部状态</option>
              <option value="queued">queued</option>
              <option value="running">running</option>
              <option value="accepted">accepted</option>
              <option value="rejected">rejected</option>
              <option value="error">error</option>
              <option value="cancelled">cancelled</option>
            </select>
            <select v-model="jobFilterKind" class="input">
              <option value="">全部类型</option>
              <option value="verify_proof">verify_proof</option>
              <option value="check_statement">check_statement</option>
              <option value="refute">refute</option>
              <option value="build_base_snapshot">build_base_snapshot</option>
            </select>
            <select v-model="jobFilterTier" class="input">
              <option value="">全部档位</option>
              <option v-for="t in Object.keys(tiers)" :key="t" :value="t">{{ t }}</option>
            </select>
            <select v-model="jobFilterWorker" class="input mono">
              <option value="">全部 Worker</option>
              <option v-for="wid in workerFilterOptions" :key="wid" :value="wid">{{ wid }}</option>
            </select>
            <select v-model="jobFilterWindow" class="input" title="按创建时间筛选">
              <option value="">全部时间</option>
              <option value="1">近 1 小时</option>
              <option value="6">近 6 小时</option>
              <option value="24">近 24 小时</option>
              <option value="72">近 3 天</option>
              <option value="168">近 7 天</option>
              <option value="custom">自定义时段</option>
            </select>
            <select v-model="jobSort" class="input" title="排序方式">
              <option value="created_desc">按时间（最新）</option>
              <option value="points_desc">按积分（高→低）</option>
              <option value="points_asc">按积分（低→高）</option>
              <option value="created_asc">按时间（最早）</option>
            </select>
            <button class="btn secondary" @click="jobPage = 1; refreshJobsOnly()">
              <Search :size="14" />查询
            </button>
            <button class="btn secondary" @click="refreshJobsOnly">
              <RefreshCw :size="14" :class="{ spin: refreshing }" />立即刷新
            </button>
          </div>
        </div>
        <div
          v-if="jobFilterWindow === 'custom'"
          class="form-row"
          style="margin: 0 0 12px 0; justify-content: flex-end; align-items: center"
        >
          <span class="sub" style="margin: 0">创建时间范围：</span>
          <input v-model="jobFilterAfter" type="datetime-local" class="input mono" title="起始时间" />
          <span class="sub" style="margin: 0">至</span>
          <input v-model="jobFilterBefore" type="datetime-local" class="input mono" title="结束时间" />
          <button
            v-if="jobFilterAfter || jobFilterBefore"
            class="btn secondary sm"
            @click="jobFilterAfter = ''; jobFilterBefore = ''"
          >
            清空时段
          </button>
        </div>
        <div class="table-wrap">
          <table class="jobs-table">
            <colgroup>
              <col style="width: 16%" />
              <col style="width: 28%" />
              <col style="width: 11%" />
              <col style="width: 10%" />
              <col style="width: 12%" />
              <col style="width: 9%" />
              <col style="width: 6%" />
              <col style="width: 8%" />
            </colgroup>
            <thead>
              <tr>
                <th>Job ID</th>
                <th>题目 / 模块</th>
                <th>类型</th>
                <th>提交人</th>
                <th>状态 / 裁决</th>
                <th>Worker / 档位</th>
                <th>归档</th>
                <th>创建时间</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="j in jobs"
                :key="j.job_id"
                class="clickable"
                @click="openJob(j.job_id)"
              >
                <td class="mono">
                  <div style="display: flex; align-items: center; gap: 4px">
                    <span class="ellipsis" :title="j.job_id">{{ j.job_id }}</span>
                    <button
                      class="icon-btn"
                      :title="copiedKey === j.job_id ? '已复制' : '复制 Job ID'"
                      @click.stop="copyText(j.job_id, j.job_id)"
                    >
                      <Check v-if="copiedKey === j.job_id" :size="13" style="color: var(--ok)" />
                      <Copy v-else :size="13" />
                    </button>
                  </div>
                </td>
                <td>
                  <div style="display: flex; align-items: center; gap: 6px; min-width: 0">
                    <a
                      v-if="taskWebUrl(j.task_id)"
                      :href="taskWebUrl(j.task_id)!"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="mono ellipsis task-link"
                      :title="`在新标签页打开主站题目：${j.task_id}`"
                      @click.stop
                    >
                      {{ j.task_id }}
                    </a>
                    <span v-else class="mono ellipsis" :title="j.task_id">{{ j.task_id }}</span>
                    <span
                      v-if="j.task_points != null && j.task_points > 0"
                      class="badge"
                      :class="pointsBadgeClass(j.task_points)"
                      style="flex-shrink: 0"
                      :title="`题目当前实时悬赏分数：${j.task_points}`"
                    >
                      {{ fmtPoints(j.task_points) }}
                    </span>
                  </div>
                  <div class="sub mono ellipsis" :title="`${j.module} (${j.file_count} files)`">
                    {{ j.module }} ({{ j.file_count }} files)
                  </div>
                </td>
                <td>
                  <span class="badge b-info">{{ j.kind }}</span>
                </td>
                <td class="mono">
                  <span class="ellipsis" :title="`@${j.submitter}`">@{{ j.submitter }}</span>
                </td>
                <td>
                  <span class="badge" :class="badgeClass(j.status)">
                    <span v-if="j.status === 'running'" class="pulse-mini"></span>{{ j.status }}
                  </span>
                  <div class="sub mono ellipsis" style="margin-top: 2px" :title="`${j.phase}${j.phase_detail ? ' · ' + j.phase_detail : ''}`">
                    {{ j.phase }}<span v-if="j.phase_detail"> · {{ j.phase_detail }}</span>
                  </div>
                </td>
                <td class="mono">
                  <div class="ellipsis">{{ j.worker_id || "-" }}</div>
                  <div style="margin-top: 2px; display: flex; gap: 4px; flex-wrap: wrap">
                    <span class="badge b-muted">{{ j.tier }}</span>
                    <span
                      v-if="(j.extra_compile_timeout_s || 0) > 0 || (j.extra_replay_timeout_s || 0) > 0"
                      class="badge b-info"
                      :title="`超时延长：编译 +${j.extra_compile_timeout_s || 0}s / 重放 +${j.extra_replay_timeout_s || 0}s`"
                    >
                      <Zap :size="10" style="vertical-align: -1px" /> {{ fmtBoostBadge(j.extra_compile_timeout_s, j.extra_replay_timeout_s) }}
                    </span>
                  </div>
                </td>
                <td>
                  <a v-if="j.archive_pr_url" :href="j.archive_pr_url" target="_blank" class="badge b-ok" @click.stop>
                    PR <ExternalLink :size="10" />
                  </a>
                  <span v-else class="badge" :class="badgeClass(j.archive_status)">{{ j.archive_status }}</span>
                </td>
                <td class="sub mono" :title="fmtTime(j.created_at)">
                  <div>{{ fmtRelative(j.created_at) }}</div>
                  <div v-if="j.status === 'running' && j.started_at" style="color: var(--warn); margin-top: 2px">
                    已跑 {{ fmtElapsed(j.started_at) }}
                  </div>
                  <div v-else-if="j.started_at && j.finished_at" style="margin-top: 2px">
                    耗时 {{ fmtElapsed(j.started_at, j.finished_at) }}
                  </div>
                </td>
              </tr>
              <tr v-if="!jobs.length">
                <td colspan="8" class="sub" style="text-align: center; padding: 24px">暂无作业记录</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="pager">
          <div>共 <span class="mono">{{ jobsTotal }}</span> 条记录 · 第 <span class="mono">{{ jobPage }} / {{ jobTotalPages }}</span> 页</div>
          <div class="pager-controls">
            <label class="sub" style="margin: 0">每页</label>
            <select v-model.number="jobPageSize" class="input mono" style="padding: 5px 8px">
              <option :value="10">10</option>
              <option :value="15">15</option>
              <option :value="25">25</option>
              <option :value="50">50</option>
            </select>
            <button class="btn secondary sm" :disabled="jobPage <= 1" @click="goPage(1)">首页</button>
            <button class="btn secondary sm" :disabled="jobPage <= 1" @click="goPage(jobPage - 1)">上一页</button>
            <button class="btn secondary sm" :disabled="jobPage >= jobTotalPages" @click="goPage(jobPage + 1)">下一页</button>
            <button class="btn secondary sm" :disabled="jobPage >= jobTotalPages" @click="goPage(jobTotalPages)">末页</button>
          </div>
        </div>
      </div>
    </section>

    <!-- Admin: Timeout Boost Policy Control Plane -->
    <section v-else-if="tab === 'policy' && authed">
      <div class="grid-4" v-if="timeoutBoostPolicy">
        <div class="card">
          <h3>超时延长总开关</h3>
          <div class="kpi" style="font-size: 20px">
            <span class="badge" :class="timeoutBoostPolicy.enabled ? 'b-ok' : 'b-err'" style="font-size: 14px; padding: 4px 10px">
              {{ timeoutBoostPolicy.enabled ? "已开启" : "已暂停" }}
            </span>
          </div>
          <div class="sub">仅校验秒数与硬顶上限（计费与积分策略由主站控制）</div>
        </div>
        <div class="card">
          <h3>单单硬顶上限</h3>
          <div class="kpi mono" style="font-size: 22px">
            {{ fmtDurationSec(timeoutBoostPolicy.max_compile_timeout_s) }} + {{ fmtDurationSec(timeoutBoostPolicy.max_replay_timeout_s) }}
          </div>
          <div class="sub">编译总上限 + 重放总上限（含基础预算）</div>
        </div>
        <div class="card">
          <h3>全站加时并发</h3>
          <div class="kpi mono" style="font-size: 22px">
            {{ timeoutBoostPolicy.active_boosted_running }}
            <span style="font-size: 14px; color: var(--muted)">
              / {{ timeoutBoostPolicy.max_concurrent_boosted_global > 0 ? timeoutBoostPolicy.max_concurrent_boosted_global : "不限" }}
            </span>
          </div>
          <div class="sub">当前运行中加时单 / 全站上限（排队中 {{ timeoutBoostPolicy.active_boosted_queued }}）</div>
        </div>
        <div class="card">
          <h3>单用户加时并发</h3>
          <div class="kpi mono" style="font-size: 22px">
            {{ timeoutBoostPolicy.max_concurrent_boosted_per_submitter > 0 ? timeoutBoostPolicy.max_concurrent_boosted_per_submitter : "不限" }}
          </div>
          <div class="sub">超限时自动跳过受限单，不阻塞后续普通任务</div>
        </div>
      </div>

      <div class="card mt">
        <div class="row-between" style="margin-bottom: 12px; flex-wrap: wrap; gap: 8px">
          <div>
            <h3 style="margin: 0"><Sliders :size="15" />超时延长控制面护栏（热生效 · 持久化）</h3>
            <p class="sub" style="margin: 4px 0 0">
              CI 仅接收 <span class="mono">extra_compile_timeout_s / extra_replay_timeout_s</span> 秒数并执行硬顶与并发护栏；修改立即写入 Master <span class="mono">kv_state</span>，无需重启。
            </p>
          </div>
          <div style="display: flex; gap: 6px; flex-wrap: wrap">
            <button class="btn secondary sm" @click="applyPolicyPreset('default_8_8')">预设：8h + 8h 硬顶</button>
            <button class="btn secondary sm" @click="applyPolicyPreset('peak_guard')">预设：高峰护栏 (全局≤3/单人≤1)</button>
            <button class="btn secondary sm" @click="applyPolicyPreset('unlimited_conc')">预设：不限并发</button>
          </div>
        </div>

        <div
          v-if="policyMsg"
          :class="policyMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
          style="margin-bottom: 12px; display: block; padding: 8px 12px; font-size: 13px"
        >
          {{ policyMsg.text }}
        </div>

        <div class="form-row" style="gap: 14px; align-items: flex-end">
          <div class="field">
            <label>总开关 (enabled)</label>
            <select v-model="policyForm.enabled" class="input mono" @change="policyFormDirty = true">
              <option :value="true">开启（允许上游/提交传入加时）</option>
              <option :value="false">暂停（仅允许管理员手动加时）</option>
            </select>
          </div>
          <div class="field">
            <label>编译总上限 (小时, 1–24)</label>
            <input
              v-model.number="policyForm.max_compile_hours"
              type="number"
              min="1"
              max="24"
              step="0.5"
              class="input mono"
              style="width: 140px"
              @input="policyFormDirty = true"
            />
          </div>
          <div class="field">
            <label>重放总上限 (小时, 1–24)</label>
            <input
              v-model.number="policyForm.max_replay_hours"
              type="number"
              min="1"
              max="24"
              step="0.5"
              class="input mono"
              style="width: 140px"
              @input="policyFormDirty = true"
            />
          </div>
          <div class="field">
            <label>全站并发加时上限 (0=不限)</label>
            <input
              v-model.number="policyForm.max_concurrent_boosted_global"
              type="number"
              min="0"
              max="64"
              class="input mono"
              style="width: 160px"
              @input="policyFormDirty = true"
            />
          </div>
          <div class="field">
            <label>单用户并发加时上限 (0=不限)</label>
            <input
              v-model.number="policyForm.max_concurrent_boosted_per_submitter"
              type="number"
              min="0"
              max="16"
              class="input mono"
              style="width: 170px"
              @input="policyFormDirty = true"
            />
          </div>
          <div style="display: flex; gap: 8px; margin-left: auto">
            <button
              class="btn secondary"
              :disabled="!timeoutBoostPolicy || !policyFormDirty"
              @click="timeoutBoostPolicy && syncPolicyFormFromServer(timeoutBoostPolicy)"
            >
              重置修改
            </button>
            <button class="btn" :disabled="policySaving" @click="saveTimeoutBoostPolicy">
              {{ policySaving ? "保存中..." : "保存并热生效" }}
            </button>
          </div>
        </div>
      </div>

      <div class="card mt" v-if="timeoutBoostPolicy">
        <div class="row-between" style="margin-bottom: 10px; flex-wrap: wrap; gap: 8px">
          <div>
            <h3 style="margin: 0"><Layers :size="15" />各档位默认超时配置（分钟 · 热生效）与延长硬顶</h3>
            <p class="sub" style="margin: 4px 0 0">
              直接调整各档位容器的默认编译/重放/冷依赖/拉缓存/整单超时（单位：分钟，整单填 <span class="mono">0</span> 表示按阶段自动求和），持久化到 Master <span class="mono">kv_state</span>，新派发任务立即生效。
            </p>
          </div>
        </div>
        <div
          v-if="tierMsg"
          :class="tierMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
          style="margin-bottom: 10px; display: block; padding: 8px 12px; font-size: 13px"
        >
          {{ tierMsg.text }}
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>档位 (Tier)</th>
                <th>默认编译 (分)</th>
                <th>默认重放 (分)</th>
                <th>冷依赖 (分)</th>
                <th>拉缓存 (分)</th>
                <th>整单上限 (分)</th>
                <th>延长硬顶 (编 / 放)</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(tv, name) in timeoutBoostPolicy.tiers" :key="name">
                <td class="mono">
                  <div>{{ name }}</div>
                  <span v-if="tv.has_override" class="badge b-warn" style="margin-top: 3px">已覆盖</span>
                </td>
                <td class="mono" v-if="tierTimeoutForms[name]">
                  <input
                    v-model.number="tierTimeoutForms[name].compile_min"
                    type="number"
                    min="1"
                    max="1440"
                    class="input mono"
                    style="width: 78px; padding: 4px 6px"
                    @input="tierTimeoutForms[name].dirty = true"
                  />
                  <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].compile_min || 0) * 60) }}</div>
                </td>
                <td class="mono" v-if="tierTimeoutForms[name]">
                  <input
                    v-model.number="tierTimeoutForms[name].replay_min"
                    type="number"
                    min="1"
                    max="1440"
                    class="input mono"
                    style="width: 78px; padding: 4px 6px"
                    @input="tierTimeoutForms[name].dirty = true"
                  />
                  <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].replay_min || 0) * 60) }}</div>
                </td>
                <td class="mono" v-if="tierTimeoutForms[name]">
                  <input
                    v-model.number="tierTimeoutForms[name].dep_compile_min"
                    type="number"
                    min="1"
                    max="1440"
                    class="input mono"
                    style="width: 72px; padding: 4px 6px"
                    @input="tierTimeoutForms[name].dirty = true"
                  />
                  <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].dep_compile_min || 0) * 60) }}</div>
                </td>
                <td class="mono" v-if="tierTimeoutForms[name]">
                  <input
                    v-model.number="tierTimeoutForms[name].cache_fetch_min"
                    type="number"
                    min="1"
                    max="1440"
                    class="input mono"
                    style="width: 68px; padding: 4px 6px"
                    @input="tierTimeoutForms[name].dirty = true"
                  />
                  <div class="sub" style="margin-top: 2px">{{ fmtDurationSec((tierTimeoutForms[name].cache_fetch_min || 0) * 60) }}</div>
                </td>
                <td class="mono" v-if="tierTimeoutForms[name]">
                  <input
                    v-model.number="tierTimeoutForms[name].job_min"
                    type="number"
                    min="0"
                    max="2880"
                    class="input mono"
                    style="width: 78px; padding: 4px 6px"
                    @input="tierTimeoutForms[name].dirty = true"
                  />
                  <div class="sub" style="margin-top: 2px">
                    {{ tierTimeoutForms[name].job_min > 0 ? fmtDurationSec(tierTimeoutForms[name].job_min * 60) : `自动 (${fmtDurationSec(tv.base_job_timeout_s)})` }}
                  </div>
                </td>
                <td class="mono">
                  <template v-if="name === 'statement'">
                    <span class="sub">仅校验题面（不支持加时）</span>
                  </template>
                  <template v-else>
                    <div>
                      编 {{ fmtDurationSec(tv.max_compile_timeout_s) }}
                      <span class="badge b-info" style="margin-left: 4px">+{{ tv.max_extra_compile_hours }}h</span>
                    </div>
                    <div style="margin-top: 4px">
                      放 {{ fmtDurationSec(tv.max_replay_timeout_s) }}
                      <span class="badge b-info" style="margin-left: 4px">+{{ tv.max_extra_replay_hours }}h</span>
                    </div>
                  </template>
                </td>
                <td>
                  <div style="display: flex; gap: 6px; flex-wrap: wrap">
                    <button
                      class="btn sm"
                      :disabled="tierSaving[name] || !tierTimeoutForms[name]?.dirty"
                      @click="saveTierTimeouts(String(name))"
                    >
                      {{ tierSaving[name] ? "保存中..." : "保存" }}
                    </button>
                    <button
                      v-if="tv.has_override"
                      class="btn secondary sm"
                      :disabled="tierSaving[name]"
                      @click="resetTierTimeouts(String(name))"
                    >
                      恢复默认
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section v-else-if="tab === 'policy' && !authed" class="card" style="max-width: 460px; margin: 48px auto; text-align: center">
      <h3>仅管理员可调整控制面策略</h3>
      <p class="sub" style="margin: 10px 0 16px">请先登录管理员模式以查看并修改超时延长策略与并发配额。</p>
      <button class="btn" @click="openLoginModal"><Lock :size="14" />管理员登录</button>
    </section>

    <!-- Admin: Stateless JWT Issuer -->
    <section v-else-if="tab === 'tokens' && authed" class="card" style="max-width: 760px">
      <h3><KeyRound :size="15" />签发无状态 Worker JWT</h3>
      <p class="sub" style="margin-bottom: 14px">
        v1 鉴权 100% 无状态（零查库），JWT 内置 worker_id / tier / trust / jti。将生成的片段写入节点
        <span class="mono">/etc/goldbach-ci-v4/workers/&lt;id&gt;.env</span>（chmod 600）或使用黄金镜像一键入网脚本即可启动。
      </p>
      <div class="form-row">
        <div class="field">
          <label>Worker ID</label>
          <input v-model="issueForm.worker_id" class="input mono" placeholder="grh-t5" />
        </div>
        <div class="field">
          <label>逻辑档位 (Tier)</label>
          <select v-model="issueForm.tier" class="input mono">
            <option v-for="(lim, name) in tiers" :key="name" :value="name">
              {{ name }} ({{ lim.cpus }}C / {{ (lim.memory_mb / 1024).toFixed(0) }}G)
            </option>
          </select>
        </div>
        <div class="field">
          <label>信任等级</label>
          <select v-model="issueForm.trust" class="input mono">
            <option value="trusted">trusted</option>
            <option value="untrusted">untrusted</option>
          </select>
        </div>
        <div class="field">
          <label>有效期 (天)</label>
          <input v-model.number="issueForm.days" type="number" min="1" max="3650" class="input mono" style="width: 90px" />
        </div>
        <button class="btn" @click="issueToken">签发 JWT</button>
      </div>

      <div v-if="issuedToken" style="margin-top: 16px">
        <div class="row-between" style="margin-bottom: 6px">
          <span class="badge b-ok">签发成功 · 到期 {{ fmtTime(issuedToken.expires_at) }}</span>
          <div style="display: flex; gap: 6px; flex-wrap: wrap">
            <button
              class="btn secondary sm"
              @click="copyText(`/usr/local/sbin/goldbach-worker-enroll.sh ${issuedToken.worker_id} '${issuedToken.jwt}'`, 'enroll')"
            >
              <Check v-if="copiedKey === 'enroll'" :size="14" style="color: var(--ok)" />
              <Copy v-else :size="14" />
              {{ copiedKey === 'enroll' ? '已复制' : '复制一键入网命令' }}
            </button>
            <button class="btn secondary sm" @click="copyText(issuedToken.env_snippet, 'jwt')">
              <Check v-if="copiedKey === 'jwt'" :size="14" style="color: var(--ok)" />
              <Copy v-else :size="14" />
              {{ copiedKey === 'jwt' ? '已复制' : '复制 .env 片段' }}
            </button>
          </div>
        </div>
        <pre class="logbox">{{ issuedToken.env_snippet }}</pre>
      </div>
    </section>

    <section v-else-if="tab === 'tokens' && !authed" class="card" style="max-width: 460px; margin: 48px auto; text-align: center">
      <h3>仅管理员可签发 Worker JWT</h3>
      <p class="sub" style="margin: 10px 0 16px">请先登录管理员模式以签发新节点令牌。</p>
      <button class="btn" @click="openLoginModal"><Lock :size="14" />管理员登录</button>
    </section>

    <!-- Job Detail Modal -->
    <div v-if="selectedJob" class="modal-backdrop" @click.self="closeJobModal">
      <div class="modal-dialog" role="dialog" aria-modal="true">
        <div class="modal-header">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 style="margin: 0; font-size: 16px; color: var(--text)">
                作业详情：<span class="mono">{{ selectedJob.job_id }}</span>
              </h3>
              <span class="badge" :class="badgeClass(selectedJob.status)">{{ selectedJob.status }}</span>
              <span
                v-if="selectedJob.task_points != null && selectedJob.task_points > 0"
                class="badge"
                :class="pointsBadgeClass(selectedJob.task_points)"
              >
                {{ fmtPoints(selectedJob.task_points) }}
              </span>
              <span class="badge b-info">{{ selectedJob.kind }}</span>
              <span class="badge b-muted">{{ selectedJob.tier }}</span>
              <a v-if="selectedJob.archive_pr_url" :href="selectedJob.archive_pr_url" target="_blank" class="badge b-ok">
                查看归档 PR <ExternalLink :size="11" />
              </a>
            </div>
            <div class="sub mono" style="margin-top: 6px">
              <a
                v-if="taskWebUrl(selectedJob.task_id)"
                :href="taskWebUrl(selectedJob.task_id)!"
                target="_blank"
                rel="noopener noreferrer"
                class="task-link"
                :title="`在新标签页打开主站题目：${selectedJob.task_id}`"
              >
                {{ selectedJob.task_id }} <ExternalLink :size="11" style="vertical-align: -1px" />
              </a>
              <span v-else>{{ selectedJob.task_id }}</span>
              · {{ selectedJob.module }} · @{{ selectedJob.submitter }}
              <span v-if="selectedJob.worker_id"> · worker={{ selectedJob.worker_id }}</span>
              <span v-if="selectedJob.model"> · model={{ selectedJob.model }}</span>
              <span v-if="selectedJob.harness"> · harness={{ selectedJob.harness }}</span>
            </div>
            <div class="sub" style="margin-top: 4px">
              创建 {{ fmtTime(selectedJob.created_at) }}
              <span v-if="selectedJob.started_at"> · 开始 {{ fmtTime(selectedJob.started_at) }}</span>
              <span v-if="selectedJob.finished_at"> · 完成 {{ fmtTime(selectedJob.finished_at) }}</span>
              <span v-else-if="selectedJob.status === 'running' && selectedJob.started_at" style="color: var(--warn)">
                · 已运行 {{ fmtElapsed(selectedJob.started_at) }}
              </span>
            </div>
          </div>
          <div style="display: flex; gap: 8px; align-items: center">
            <button
              v-if="authed && ['queued', 'running'].includes(selectedJob.status)"
              class="btn danger sm"
              @click="cancelJob(selectedJob.job_id)"
            >
              取消作业
            </button>
            <button class="btn secondary sm" @click="fetchLogChunk"><RefreshCw :size="13" />刷新日志</button>
            <button class="btn secondary sm" @click="closeJobModal"><X :size="14" />关闭 (Esc)</button>
          </div>
        </div>

        <div class="modal-body">
          <div class="grid-4" v-if="selectedJob.metrics" style="margin-bottom: 14px">
            <div class="card">
              <h3>下载 / 补编 / 编译 / Leck</h3>
              <div class="mono">
                {{ fmtMs(selectedJob.metrics.cache_fetch_ms) }} / {{ fmtMs(selectedJob.metrics.dep_compile_ms) }} /
                {{ fmtMs(selectedJob.metrics.compile_ms) }} / {{ fmtMs(selectedJob.metrics.leck_replay_ms) }}
              </div>
              <div class="sub">总耗时 {{ fmtMs(selectedJob.metrics.total_ms) }}</div>
            </div>
            <div class="card">
              <h3>内存峰值 / .olean 体积</h3>
              <div class="mono">{{ (selectedJob.metrics.peak_mem_mb / 1024).toFixed(2) }} GiB / {{ selectedJob.metrics.olean_total_mb }} MiB</div>
              <div class="sub">文件数 {{ selectedJob.metrics.file_count }}</div>
            </div>
            <div class="card">
              <h3>外部依赖缓存</h3>
              <div class="mono">Hit {{ selectedJob.metrics.cache_hits }} / Miss {{ selectedJob.metrics.cache_misses }}</div>
              <div class="sub">冷补编回填 {{ selectedJob.metrics.dep_rebuilt_count }}</div>
            </div>
            <div class="card">
              <h3>状态 / 阶段 / 错误码</h3>
              <div class="mono">{{ selectedJob.verdict || selectedJob.status }} · {{ selectedJob.phase }}</div>
              <div class="sub">{{ selectedJob.error_code || selectedJob.phase_detail || "-" }}</div>
            </div>
          </div>

          <div v-if="selectedJob.frozen_statement">
            <div class="sub" style="margin-bottom: 4px">冻结命题 (frozen_statement)</div>
            <pre class="stmt-box">{{ selectedJob.frozen_statement }}</pre>
          </div>

          <div v-if="selectedJob.diagnostic" class="error-banner mono">{{ selectedJob.diagnostic }}</div>

          <!-- Effective Timeout Budget & Live Admin Boost Panel -->
          <div
            v-if="selectedJob.effective_compile_timeout_s != null || (authed && ['queued', 'running'].includes(selectedJob.status) && ['verify_proof', 'refute'].includes(selectedJob.kind))"
            class="card"
            style="margin-bottom: 14px; padding: 12px 14px"
          >
            <div class="row-between" style="flex-wrap: wrap; gap: 8px">
              <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
                <span style="font-weight: 600; display: inline-flex; align-items: center; gap: 5px">
                  <Zap :size="14" style="color: var(--info)" />超时预算
                </span>
                <span class="mono sub" style="margin: 0">
                  编译 {{ fmtDurationSec(selectedJob.effective_compile_timeout_s) }}
                  <span v-if="(selectedJob.extra_compile_timeout_s || 0) > 0" style="color: var(--info)">
                    (+{{ fmtDurationSec(selectedJob.extra_compile_timeout_s) }})
                  </span>
                  · 重放 {{ fmtDurationSec(selectedJob.effective_replay_timeout_s) }}
                  <span v-if="(selectedJob.extra_replay_timeout_s || 0) > 0" style="color: var(--info)">
                    (+{{ fmtDurationSec(selectedJob.extra_replay_timeout_s) }})
                  </span>
                  · 整单 {{ fmtDurationSec(selectedJob.effective_job_timeout_s) }}
                </span>
                <span v-if="selectedJob.timeout_boost_reason" class="badge b-muted">{{ selectedJob.timeout_boost_reason }}</span>
              </div>
              <div
                v-if="authed && ['queued', 'running'].includes(selectedJob.status) && ['verify_proof', 'refute'].includes(selectedJob.kind)"
                style="display: flex; gap: 6px; flex-wrap: wrap"
              >
                <button
                  class="btn secondary sm"
                  :disabled="jobBoostBusy || (selectedJob.status === 'running' && ['compiled', 'replaying'].includes(selectedJob.phase))"
                  :title="selectedJob.status === 'running' && ['compiled', 'replaying'].includes(selectedJob.phase) ? '已过编译阶段' : '给当前任务追加 1 小时编译时长'"
                  @click="applyJobBoost(selectedJob.job_id, 3600, 0, 'admin quick +1h compile')"
                >
                  +1h 编译
                </button>
                <button
                  class="btn secondary sm"
                  :disabled="jobBoostBusy"
                  @click="applyJobBoost(selectedJob.job_id, 0, 3600, 'admin quick +1h replay')"
                >
                  +1h 重放
                </button>
                <button
                  class="btn secondary sm"
                  :disabled="jobBoostBusy"
                  @click="applyJobBoost(selectedJob.job_id, 0, 7200, 'admin quick +2h replay')"
                >
                  +2h 重放
                </button>
              </div>
            </div>

            <div
              v-if="authed && ['queued', 'running'].includes(selectedJob.status) && ['verify_proof', 'refute'].includes(selectedJob.kind)"
              class="form-row"
              style="margin-top: 10px; gap: 8px; align-items: flex-end"
            >
              <div class="field">
                <label>自定义 +编译 (小时)</label>
                <input
                  v-model.number="jobBoostForm.add_compile_hours"
                  type="number"
                  min="0"
                  max="8"
                  step="0.5"
                  class="input mono"
                  style="width: 110px; padding: 5px 8px"
                  :disabled="selectedJob.status === 'running' && ['compiled', 'replaying'].includes(selectedJob.phase)"
                />
              </div>
              <div class="field">
                <label>自定义 +重放 (小时)</label>
                <input
                  v-model.number="jobBoostForm.add_replay_hours"
                  type="number"
                  min="0"
                  max="8"
                  step="0.5"
                  class="input mono"
                  style="width: 110px; padding: 5px 8px"
                />
              </div>
              <div class="field" style="flex: 1; min-width: 160px">
                <label>备注原因</label>
                <input v-model="jobBoostForm.reason" class="input" style="padding: 5px 8px" placeholder="admin manual boost" />
              </div>
              <button
                class="btn sm"
                :disabled="jobBoostBusy"
                @click="
                  applyJobBoost(
                    selectedJob.job_id,
                    Math.round((Number(jobBoostForm.add_compile_hours) || 0) * 3600),
                    Math.round((Number(jobBoostForm.add_replay_hours) || 0) * 3600),
                  )
                "
              >
                {{ jobBoostBusy ? "应用中..." : "应用加时" }}
              </button>
            </div>

            <div
              v-if="jobBoostMsg"
              :class="jobBoostMsg.kind === 'err' ? 'error-banner' : 'badge b-ok'"
              style="margin-top: 8px; display: block; padding: 6px 10px; font-size: 12px"
            >
              {{ jobBoostMsg.text }}
            </div>

            <div v-if="selectedJob.timeout_boost_history?.length" style="margin-top: 10px">
              <div class="sub" style="margin-bottom: 4px">加时审计记录 ({{ selectedJob.timeout_boost_history.length }})</div>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>时间</th>
                      <th>来源 / 操作人</th>
                      <th>编译增量</th>
                      <th>重放增量</th>
                      <th>原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="bh in selectedJob.timeout_boost_history" :key="bh.id">
                      <td class="mono sub">{{ fmtTime(bh.created_at) }}</td>
                      <td class="mono">{{ bh.source }} · {{ bh.actor || "-" }}</td>
                      <td class="mono">{{ bh.delta_compile_timeout_s ? `+${fmtDurationSec(bh.delta_compile_timeout_s)}` : "-" }}</td>
                      <td class="mono">{{ bh.delta_replay_timeout_s ? `+${fmtDurationSec(bh.delta_replay_timeout_s)}` : "-" }}</td>
                      <td class="sub">{{ bh.reason || "-" }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>

          <div class="log-toolbar">
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <span class="sub" style="margin: 0">
                实时控制台日志 ({{ selectedJob.job_id }}.log · {{ logOffset }} bytes)
              </span>
              <span class="badge" :class="logFinished ? 'b-muted' : 'b-info'">
                {{ logFinished ? "已结束" : "实时拉取中" }}
              </span>
            </div>
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
              <input
                v-model="logSearch"
                class="input mono"
                style="padding: 4px 8px; width: 170px; font-size: 12px"
                placeholder="筛选日志关键字..."
              />
              <button
                class="btn secondary sm"
                :class="{ 'active-toggle': logErrorsOnly }"
                @click="logErrorsOnly = !logErrorsOnly"
              >
                <AlertTriangle :size="13" />仅看错误/告警
              </button>
              <button
                class="btn secondary sm"
                :class="{ 'active-toggle': logAutoScroll }"
                @click="logAutoScroll = !logAutoScroll"
              >
                <ArrowDownToLine :size="13" />自动滚底
              </button>
              <button class="btn secondary sm" @click="copyText(logContent, 'log')">
                <Check v-if="copiedKey === 'log'" :size="13" style="color: var(--ok)" />
                <Copy v-else :size="13" />{{ copiedKey === 'log' ? '已复制' : '复制' }}
              </button>
              <button class="btn secondary sm" @click="downloadLog">
                <Download :size="13" />下载
              </button>
            </div>
          </div>

          <div ref="logBoxEl" class="logbox">
            <div v-if="!logContent" class="sub">(等待日志输出...)</div>
            <div v-else-if="!parsedLogLines.length" class="sub">(无匹配日志行)</div>
            <div v-for="ln in parsedLogLines" :key="ln.no" class="log-line" :class="ln.cls">{{ ln.text || " " }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- Admin Login Modal -->
    <div v-if="showLoginModal" class="modal-backdrop" @click.self="closeLoginModal">
      <div class="modal-dialog" style="max-width: 460px; max-height: auto" role="dialog" aria-modal="true">
        <div class="modal-header">
          <h3 style="margin: 0; display: inline-flex; align-items: center; gap: 6px; color: var(--text)">
            <Lock :size="15" />管理员登录
          </h3>
          <button class="btn secondary sm" @click="closeLoginModal"><X :size="14" /></button>
        </div>
        <div class="modal-body">
          <p class="sub" style="margin-top: 0; margin-bottom: 12px">
            请输入 Master 配置的 <span class="mono">CI_ADMIN_TOKEN</span> 以解锁节点操作、实时日志、取消任务与 JWT 签发。
          </p>
          <div v-if="loginError" class="error-banner" style="margin-bottom: 10px">{{ loginError }}</div>
          <div style="display: flex; gap: 8px">
            <input
              v-model="tokenInput"
              type="password"
              class="input"
              style="flex: 1"
              placeholder="CI_ADMIN_TOKEN"
              autofocus
              @keyup.enter="loginAdmin"
            />
            <button class="btn" :disabled="loggingIn || !tokenInput.trim()" @click="loginAdmin">
              {{ loggingIn ? "验证中..." : "登录" }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
