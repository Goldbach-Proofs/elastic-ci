<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import {
  apiFetch,
  type AdminOverview,
  type IssueTokenResp,
  type JobDetail,
  type JobListResp,
  type JobSummary,
  type PublicStatus,
  type WorkerView,
} from "./api";

type Tab = "status" | "workers" | "jobs" | "tokens";

const tab = ref<Tab>(window.location.pathname.startsWith("/admin") ? "workers" : "status");
const adminToken = ref<string>(sessionStorage.getItem("gb_ci_admin_token") || "");
const tokenInput = ref("");
const authed = computed(() => adminToken.value.length > 0);
const errorMsg = ref("");

const pubStatus = ref<PublicStatus | null>(null);
const overview = ref<AdminOverview | null>(null);
const workers = ref<WorkerView[]>([]);
const jobs = ref<JobSummary[]>([]);
const jobsTotal = ref(0);
const jobPage = ref(1);
const jobPageSize = ref(15);
const jobTotalPages = ref(1);
const jobSearch = ref("");
const jobFilterStatus = ref("");
const jobFilterKind = ref("");
const jobFilterTier = ref("");
const tiers = ref<Record<string, { cpus: number; memory_mb: number }>>({});

const selectedJob = ref<JobDetail | null>(null);
const logContent = ref("");
const logOffset = ref(0);
const logFinished = ref(false);

const issueForm = ref({ worker_id: "std-1", tier: "standard", trust: "trusted", days: 180 });
const issuedToken = ref<IssueTokenResp | null>(null);

let pollTimer: number | null = null;
let logTimer: number | null = null;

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
  const d = new Date(iso);
  return `${String(d.getHours()).padStart(2, "0")}:00`;
}

const ERROR_LABELS: Record<string, { label: string; infra: boolean }> = {
  compile_error: { label: "Lean 编译错误", infra: false },
  statement_mismatch: { label: "定理命题不匹配", infra: false },
  axiom_violation: { label: "非法公理 / sorryAx", infra: false },
  static_guard_failed: { label: "静态守卫拦截", infra: false },
  oom_killed: { label: "提交编译 OOM", infra: true },
  dep_compile_oom: { label: "冷依赖编译 OOM", infra: true },
  compile_timeout: { label: "提交编译超时", infra: true },
  dep_compile_timeout: { label: "冷依赖编译超时", infra: true },
  replay_timeout: { label: "Leck 内核重放超时", infra: true },
  cache_fetch_timeout: { label: "缓存/源码下载超时", infra: true },
  job_timeout: { label: "整单硬超时", infra: true },
  worker_exception: { label: "Worker 内部异常", infra: true },
};

function errorMeta(code: string): { label: string; infra: boolean } {
  return ERROR_LABELS[code] || { label: code, infra: code.includes("timeout") || code.includes("oom") || code.includes("worker") };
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

const hourlyScale = computed(() => {
  const max = hourlyMax.value;
  if (max <= 0) return { max: 3, ticks: [3, 2, 1, 0] };
  const rawStep = max / 3;
  const mag = 10 ** Math.floor(Math.log10(rawStep));
  const norm = rawStep / mag;
  const niceNorm = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
  const step = Math.max(1, Math.ceil(niceNorm * mag));
  const top = step * 3;
  return { max: top, ticks: [top, step * 2, step, 0] };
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

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return new Date(iso).toLocaleString();
}

function buildJobsUrl(): string {
  const qs = new URLSearchParams();
  qs.set("page", String(jobPage.value));
  qs.set("page_size", String(jobPageSize.value));
  if (jobFilterStatus.value) qs.set("status", jobFilterStatus.value);
  if (jobFilterKind.value) qs.set("kind", jobFilterKind.value);
  if (jobFilterTier.value) qs.set("tier", jobFilterTier.value);
  if (jobSearch.value.trim()) qs.set("q", jobSearch.value.trim());
  return `/api/admin/v1/jobs?${qs.toString()}`;
}

async function refreshJobsOnly() {
  if (!authed.value) return;
  const jl = await apiFetch<JobListResp>(buildJobsUrl(), adminToken.value);
  jobs.value = jl.items;
  jobsTotal.value = jl.total;
  jobTotalPages.value = jl.total_pages;
  if (jobPage.value > jl.total_pages) {
    jobPage.value = jl.total_pages;
  }
}

async function refreshAll() {
  try {
    errorMsg.value = "";
    pubStatus.value = await apiFetch<PublicStatus>("/api/public/v1/status");
    if (!authed.value) return;
    const [ov, ws, jl, ts] = await Promise.all([
      apiFetch<AdminOverview>("/api/admin/v1/overview", adminToken.value),
      apiFetch<WorkerView[]>("/api/admin/v1/workers", adminToken.value),
      apiFetch<JobListResp>(buildJobsUrl(), adminToken.value),
      apiFetch<Record<string, { cpus: number; memory_mb: number }>>("/api/admin/v1/tiers", adminToken.value),
    ]);
    overview.value = ov;
    workers.value = ws;
    jobs.value = jl.items;
    jobsTotal.value = jl.total;
    jobTotalPages.value = jl.total_pages;
    if (jobPage.value > jl.total_pages) {
      jobPage.value = jl.total_pages;
    }
    tiers.value = ts;
    if (selectedJob.value) {
      selectedJob.value = await apiFetch<JobDetail>(`/api/admin/v1/jobs/${selectedJob.value.job_id}`, adminToken.value);
    }
  } catch (e: any) {
    errorMsg.value = e?.message || String(e);
    if (String(errorMsg.value).includes("HTTP 401")) {
      logout();
    }
  }
}

async function login() {
  const tok = tokenInput.value.trim();
  if (!tok) return;
  try {
    await apiFetch<AdminOverview>("/api/admin/v1/overview", tok);
    adminToken.value = tok;
    sessionStorage.setItem("gb_ci_admin_token", tok);
    tokenInput.value = "";
    await refreshAll();
  } catch (e: any) {
    errorMsg.value = `登录失败: ${e?.message || e}`;
  }
}

function logout() {
  adminToken.value = "";
  sessionStorage.removeItem("gb_ci_admin_token");
  overview.value = null;
  workers.value = [];
  jobs.value = [];
  selectedJob.value = null;
}

async function toggleDrain(w: WorkerView) {
  await apiFetch(`/api/admin/v1/workers/${w.worker_id}/drain`, adminToken.value, {
    method: "POST",
    body: JSON.stringify({ drain: !w.drain_requested }),
  });
  await refreshAll();
}

async function openJob(jobId: string) {
  selectedJob.value = await apiFetch<JobDetail>(`/api/admin/v1/jobs/${jobId}`, adminToken.value);
  logContent.value = "";
  logOffset.value = 0;
  logFinished.value = false;
  await fetchLogChunk();
}

async function fetchLogChunk() {
  if (!selectedJob.value || !authed.value) return;
  try {
    const res = await apiFetch<{
      offset: number;
      next_offset: number;
      total_bytes: number;
      content: string;
      finished: boolean;
    }>(`/api/admin/v1/jobs/${selectedJob.value.job_id}/log?offset=${logOffset.value}`, adminToken.value);
    if (res.content) {
      logContent.value += res.content;
    }
    logOffset.value = res.next_offset;
    logFinished.value = res.finished;
  } catch {
    // ignore transient read errors
  }
}

async function cancelJob(jobId: string) {
  await apiFetch(`/api/admin/v1/jobs/${jobId}/cancel`, adminToken.value, {
    method: "POST",
    body: JSON.stringify({ reason: "cancelled_from_admin_panel" }),
  });
  await refreshAll();
}

async function issueToken() {
  try {
    errorMsg.value = "";
    issuedToken.value = await apiFetch<IssueTokenResp>("/api/admin/v1/tokens/issue", adminToken.value, {
      method: "POST",
      body: JSON.stringify(issueForm.value),
    });
  } catch (e: any) {
    errorMsg.value = e?.message || String(e);
  }
}

async function refreshBaseSnapshot() {
  await apiFetch("/api/admin/v1/base-snapshot/refresh", adminToken.value, {
    method: "POST",
    body: JSON.stringify({ reason: "admin-manual" }),
  });
  await refreshAll();
}

function copyText(text: string) {
  navigator.clipboard?.writeText(text);
}

function closeJobModal() {
  selectedJob.value = null;
}

function onKeyDown(ev: KeyboardEvent) {
  if (ev.key === "Escape" && selectedJob.value) {
    closeJobModal();
  }
}

function goPage(next: number) {
  const clamped = Math.max(1, Math.min(jobTotalPages.value, next));
  if (clamped === jobPage.value) return;
  jobPage.value = clamped;
  refreshJobsOnly();
}

watch([jobFilterStatus, jobFilterKind, jobFilterTier, jobPageSize], () => {
  jobPage.value = 1;
  if (authed.value) refreshJobsOnly();
});

onMounted(() => {
  refreshAll();
  window.addEventListener("keydown", onKeyDown);
  pollTimer = window.setInterval(refreshAll, 5000);
  logTimer = window.setInterval(() => {
    if (selectedJob.value && !logFinished.value) fetchLogChunk();
  }, 2500);
});

onUnmounted(() => {
  window.removeEventListener("keydown", onKeyDown);
  if (pollTimer) clearInterval(pollTimer);
  if (logTimer) clearInterval(logTimer);
});
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-dot"></span>
        <span>Goldbach CI v4</span>
        <span class="badge b-info">{{ pubStatus?.service_version || "4.0.4" }}</span>
      </div>
      <div class="tabs">
        <button class="tab" :class="{ active: tab === 'status' }" @click="tab = 'status'">集群状态</button>
        <button class="tab" :class="{ active: tab === 'workers' }" @click="tab = 'workers'">Workers</button>
        <button class="tab" :class="{ active: tab === 'jobs' }" @click="tab = 'jobs'">作业 &amp; 日志</button>
        <button class="tab" :class="{ active: tab === 'tokens' }" @click="tab = 'tokens'">JWT 签发</button>
        <button v-if="authed" class="btn secondary" @click="logout">退出登录</button>
      </div>
    </header>

    <div v-if="errorMsg" class="error-banner">{{ errorMsg }}</div>

    <!-- Public Status View -->
    <section v-if="tab === 'status' && pubStatus">
      <div class="grid-4">
        <div class="card">
          <h3>24h 处理量 / 通过率</h3>
          <div class="kpi">
            {{ pubStatus.jobs_24h_total }}
            <span v-if="passRate24h != null" class="badge b-ok" style="vertical-align: middle; margin-left: 6px">
              {{ fmtPct(passRate24h) }}
            </span>
          </div>
          <div class="sub">
            通过 {{ pubStatus.jobs_24h_accepted }} · 拒绝 {{ pubStatus.jobs_24h_rejected }} · 异常 {{ pubStatus.jobs_24h_error }}
          </div>
        </div>
        <div class="card">
          <h3>24h 总耗时 (P50 / P95)</h3>
          <div class="kpi" style="font-size: 22px">
            {{ fmtMs(pubStatus.median_total_ms_24h) }}
            <span style="color: var(--muted); font-size: 16px">/ {{ fmtMs(pubStatus.p95_total_ms_24h) }}</span>
          </div>
          <div class="sub">更新于 {{ fmtTime(pubStatus.updated_at) }}</div>
        </div>
        <div class="card">
          <h3>24h 缓存命中率</h3>
          <div class="kpi">
            {{ pubStatus.cache_hit_rate_24h != null ? fmtPct(pubStatus.cache_hit_rate_24h) : "-" }}
          </div>
          <div class="sub">
            命中 {{ pubStatus.cache_hits_24h }} / 未命中 {{ pubStatus.cache_misses_24h }} · 缓存池 {{ pubStatus.cache_pool_objects.toLocaleString() }} 对象 ({{ pubStatus.cache_pool_gb.toFixed(1) }} GiB)
          </div>
        </div>
        <div class="card">
          <h3>主仓 main SHA</h3>
          <div class="kpi mono" style="font-size: 18px">{{ pubStatus.current_main_sha?.slice(0, 12) || "未同步" }}</div>
          <div class="sub">Leck 底座: {{ pubStatus.target_base_snapshot_id?.slice(0, 12) || "本地只读基座" }}</div>
        </div>
      </div>

      <div class="card">
        <h3>资源档位队列与在线算力</h3>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>逻辑档位 (Tier)</th><th>在线 Worker</th><th>忙碌中</th><th>排队作业</th><th>运行中作业</th></tr>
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
          <h3 style="margin: 0">宿主机性能采样 ({{ pubStatus.hosts.length }} 台在线物理机)</h3>
          <span class="sub" style="margin: 0">按物理主机去重聚合 · 来自在线 Worker 心跳</span>
        </div>
        <div v-if="!pubStatus.hosts.length" class="empty-hint">暂无在线宿主机上报采样</div>
        <div v-else class="host-grid">
          <div v-for="h in pubStatus.hosts" :key="h.hostname" class="host-card">
            <div class="row-between" style="margin-bottom: 10px">
              <div class="mono" style="font-weight: 600">
                {{ h.hostname }}
                <span v-for="tr in h.tiers" :key="tr" class="badge b-info" style="margin-left: 6px">{{ tr }}</span>
              </div>
              <div class="sub mono" style="margin: 0">
                {{ h.workers_online }} 在线 / {{ h.workers_busy }} 忙碌 · {{ fmtTime(h.sampled_at) }}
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
                  <span>内存</span>
                  <span class="mono">
                    {{ (h.mem_used_mb / 1024).toFixed(1) }} / {{ (h.mem_total_mb / 1024).toFixed(1) }} GiB
                    ({{ h.mem_total_mb ? ((h.mem_used_mb / h.mem_total_mb) * 100).toFixed(1) : '0.0' }}%)
                  </span>
                </div>
                <div class="bar">
                  <span :style="{ width: Math.min(100, h.mem_total_mb ? (h.mem_used_mb / h.mem_total_mb) * 100 : 0) + '%' }"></span>
                </div>
              </div>
              <div>
                <div class="host-metric-label">
                  <span>工作盘可用空间</span>
                  <span class="mono">{{ h.disk_free_gb.toFixed(1) }} GiB</span>
                </div>
                <div class="sub" style="margin-top: 4px">用于共享 .olean 缓存与临时作业目录</div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="grid-2 mt">
        <div class="card">
          <div class="row-between" style="margin-bottom: 10px">
            <h3 style="margin: 0">24h 按小时吞吐趋势</h3>
            <div class="legend">
              <span><i class="legend-dot" style="background: var(--ok)"></i>通过</span>
              <span><i class="legend-dot" style="background: var(--warn)"></i>拒绝</span>
              <span><i class="legend-dot" style="background: var(--err)"></i>异常</span>
            </div>
          </div>
          <div v-if="hourlyMax === 0" class="empty-hint">近 24 小时暂无终态作业，等待任务接入</div>
          <div v-else class="chart-frame">
            <div class="chart-yaxis" aria-label="每小时作业数纵轴">
              <span v-for="tick in hourlyScale.ticks" :key="tick">{{ tick }}</span>
            </div>
            <div class="chart-plot">
              <svg class="chart-svg" viewBox="0 0 480 140" preserveAspectRatio="none">
                <line x1="0" y1="8" x2="480" y2="8" stroke="#1e2d3d" stroke-dasharray="3 3" />
                <line x1="0" y1="50" x2="480" y2="50" stroke="#1e2d3d" stroke-dasharray="3 3" />
                <line x1="0" y1="92" x2="480" y2="92" stroke="#1e2d3d" stroke-dasharray="3 3" />
                <line x1="0" y1="134" x2="480" y2="134" stroke="#253445" />
                <g v-for="(b, idx) in pubStatus.hourly_24h" :key="b.hour_utc">
                  <title>{{ fmtHourShort(b.hour_utc) }} — 合计 {{ b.accepted + b.rejected + b.error }}（通过 {{ b.accepted }} · 拒绝 {{ b.rejected }} · 异常 {{ b.error }}）</title>
                  <rect
                    v-if="b.accepted > 0"
                    :x="idx * 20 + 3"
                    :y="134 - ((b.accepted / hourlyScale.max) * 126)"
                    width="14"
                    :height="Math.max(2, (b.accepted / hourlyScale.max) * 126)"
                    rx="2"
                    fill="#22c55e"
                  />
                  <rect
                    v-if="b.rejected > 0"
                    :x="idx * 20 + 3"
                    :y="134 - (((b.accepted + b.rejected) / hourlyScale.max) * 126)"
                    width="14"
                    :height="Math.max(2, (b.rejected / hourlyScale.max) * 126)"
                    rx="2"
                    fill="#f59e0b"
                  />
                  <rect
                    v-if="b.error > 0"
                    :x="idx * 20 + 3"
                    :y="134 - (((b.accepted + b.rejected + b.error) / hourlyScale.max) * 126)"
                    width="14"
                    :height="Math.max(2, (b.error / hourlyScale.max) * 126)"
                    rx="2"
                    fill="#ef4444"
                  />
                </g>
              </svg>
              <div class="chart-axis">
                <span>{{ pubStatus.hourly_24h[0] ? fmtHourShort(pubStatus.hourly_24h[0].hour_utc) : "-24h" }}</span>
                <span>{{ pubStatus.hourly_24h[6] ? fmtHourShort(pubStatus.hourly_24h[6].hour_utc) : "-18h" }}</span>
                <span>{{ pubStatus.hourly_24h[12] ? fmtHourShort(pubStatus.hourly_24h[12].hour_utc) : "-12h" }}</span>
                <span>{{ pubStatus.hourly_24h[18] ? fmtHourShort(pubStatus.hourly_24h[18].hour_utc) : "-6h" }}</span>
                <span>峰值 {{ hourlyMax }}/h · 现在</span>
              </div>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="row-between" style="margin-bottom: 10px">
            <h3 style="margin: 0">24h 失败归因分布 (Top 6)</h3>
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
        <div class="row-between" style="margin-bottom: 12px">
          <h3 style="margin: 0">四段执行耗时分布 (24h P50 / P95)</h3>
          <span class="badge b-info" v-if="pubStatus.stage_latency_24h.peak_mem_p95_mb != null">
            峰值内存 P95: {{ (pubStatus.stage_latency_24h.peak_mem_p95_mb / 1024).toFixed(2) }} GiB
          </span>
        </div>
        <div class="stage-grid">
          <div v-for="st in stageCards" :key="st.name" class="stage-cell">
            <div class="stage-title">{{ st.name }}</div>
            <div class="stage-val">
              {{ fmtMs(st.p50) }}
              <span style="color: var(--muted); font-size: 13px; font-weight: 500">/ {{ fmtMs(st.p95) }}</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Admin Login Gate -->
    <section v-else-if="!authed" class="card" style="max-width: 460px; margin: 40px auto">
      <h3>管理员鉴权</h3>
      <p class="sub" style="margin-bottom: 14px">请输入 Master 配置的 <span class="mono">CI_ADMIN_TOKEN</span> 以管理 Worker、查看实时日志和签发 JWT。</p>
      <div class="form-row">
        <input
          v-model="tokenInput"
          type="password"
          class="input"
          style="flex: 1"
          placeholder="CI_ADMIN_TOKEN"
          @keyup.enter="login"
        />
        <button class="btn" @click="login">登录</button>
      </div>
    </section>

    <!-- Admin: Workers -->
    <section v-else-if="tab === 'workers'">
      <div class="grid-4" v-if="overview">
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
          <h3 style="margin: 0">Worker 节点列表 ({{ workers.length }})</h3>
          <button class="btn secondary" @click="refreshAll">立即刷新</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Worker ID</th><th>档位 / 信任</th><th>状态</th><th>当前任务与阶段</th>
                <th>单 Worker 用量 / 配额</th><th>完成 / 失败</th><th>最近心跳</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="w in workers" :key="w.worker_id">
                <td class="mono">
                  <div>{{ w.worker_id }}</div>
                  <div v-if="w.hostname" class="sub" style="margin-top: 2px">@{{ w.hostname }}</div>
                </td>
                <td>
                  <span class="badge b-info">{{ w.tier }}</span>
                  <span class="badge b-muted" style="margin-left: 4px">{{ w.trust }}</span>
                </td>
                <td><span class="badge" :class="badgeClass(w.status)">{{ w.status }}</span></td>
                <td class="mono">
                  <template v-if="w.active_job_id">
                    <button class="link-btn" @click="openJob(w.active_job_id)">{{ w.active_job_id }}</button>
                    <div class="sub">{{ w.active_stage }} {{ w.active_progress }}</div>
                  </template>
                  <span v-else class="sub">空闲</span>
                </td>
                <td class="mono">
                  <div>
                    CPU {{ w.worker_cpu_cores.toFixed(2) }} / {{ w.worker_cpu_limit ? w.worker_cpu_limit + 'C' : '-' }}
                    <span v-if="w.active_sandboxes > 0" class="badge b-warn" style="margin-left: 6px">
                      沙箱 ×{{ w.active_sandboxes }}
                    </span>
                    <span v-else class="badge b-muted" style="margin-left: 6px">待机</span>
                  </div>
                  <div>
                    RAM {{ fmtMemMb(w.worker_mem_mb) }} / {{ fmtQuotaG(w.worker_mem_limit_mb) }}
                    <span v-if="w.active_job_id && w.worker_peak_mem_mb > w.worker_mem_mb + 16" style="color: var(--muted)">
                      · 峰值 {{ fmtMemMb(w.worker_peak_mem_mb) }}
                    </span>
                  </div>
                  <div class="bar">
                    <span :style="{ width: Math.min(100, w.worker_mem_limit_mb ? (w.worker_mem_mb / w.worker_mem_limit_mb) * 100 : 0) + '%' }"></span>
                  </div>
                </td>
                <td class="mono">{{ w.jobs_completed }} / {{ w.jobs_failed }}</td>
                <td class="sub">{{ fmtTime(w.last_heartbeat_at) }}</td>
                <td>
                  <button class="btn secondary" @click="toggleDrain(w)">
                    {{ w.drain_requested ? "恢复接单" : "排空维护" }}
                  </button>
                </td>
              </tr>
              <tr v-if="!workers.length">
                <td colspan="8" class="sub" style="text-align: center; padding: 24px">暂无 Worker 上报心跳</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Admin: Jobs & Live Logs -->
    <section v-else-if="tab === 'jobs'">
      <div class="card" style="margin-bottom: 16px">
        <div class="row-between" style="margin-bottom: 12px">
          <h3 style="margin: 0">作业队列与历史 ({{ jobsTotal }})</h3>
          <div class="form-row" style="margin: 0">
            <input
              v-model="jobSearch"
              class="input mono"
              style="width: 220px"
              placeholder="搜索 Job / 题目 / 模块 / 提交人"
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
            <button class="btn secondary" @click="jobPage = 1; refreshJobsOnly()">查询</button>
            <button class="btn secondary" @click="refreshJobsOnly">立即刷新</button>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Job ID</th><th>题目 / 模块</th><th>类型</th><th>提交人</th>
                <th>状态 / 裁决</th><th>Worker / 档位</th><th>归档</th><th>创建时间</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="j in jobs" :key="j.job_id" class="clickable" @click="openJob(j.job_id)">
                <td class="mono">{{ j.job_id }}</td>
                <td>
                  <div class="mono">{{ j.task_id }}</div>
                  <div class="sub mono">{{ j.module }} ({{ j.file_count }} files)</div>
                </td>
                <td>
                  <span class="badge b-info">{{ j.kind }}</span>
                </td>
                <td class="mono">@{{ j.submitter }}</td>
                <td>
                  <span class="badge" :class="badgeClass(j.status)">{{ j.status }}</span>
                  <div class="sub mono" style="margin-top: 2px">{{ j.phase }}<span v-if="j.phase_detail"> · {{ j.phase_detail }}</span></div>
                </td>
                <td class="mono">
                  <div>{{ j.worker_id || "-" }}</div>
                  <div style="margin-top: 2px"><span class="badge b-muted">{{ j.tier }}</span></div>
                </td>
                <td>
                  <a v-if="j.archive_pr_url" :href="j.archive_pr_url" target="_blank" class="badge b-ok" @click.stop>PR</a>
                  <span v-else class="badge" :class="badgeClass(j.archive_status)">{{ j.archive_status }}</span>
                </td>
                <td class="sub">{{ fmtTime(j.created_at) }}</td>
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
            <button class="btn secondary" :disabled="jobPage <= 1" @click="goPage(1)">首页</button>
            <button class="btn secondary" :disabled="jobPage <= 1" @click="goPage(jobPage - 1)">上一页</button>
            <button class="btn secondary" :disabled="jobPage >= jobTotalPages" @click="goPage(jobPage + 1)">下一页</button>
            <button class="btn secondary" :disabled="jobPage >= jobTotalPages" @click="goPage(jobTotalPages)">末页</button>
          </div>
        </div>
      </div>
    </section>

    <!-- Admin: Stateless JWT Issuer -->
    <section v-else-if="tab === 'tokens'" class="card" style="max-width: 720px">
      <h3>签发无状态 Worker JWT</h3>
      <p class="sub" style="margin-bottom: 14px">
        v1 鉴权 100% 无状态（零查库），JWT 内置 worker_id / tier / trust / jti。将生成的两行内容写入节点
        <span class="mono">/etc/goldbach-ci/workers/&lt;id&gt;.env</span>（chmod 600）即可启动。
      </p>
      <div class="form-row">
        <div class="field">
          <label>Worker ID</label>
          <input v-model="issueForm.worker_id" class="input mono" placeholder="std-1" />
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
            <option value="untrusted" disabled>untrusted (v2 预留)</option>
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
          <button class="btn secondary" @click="copyText(issuedToken.env_snippet)">复制 .env 片段</button>
        </div>
        <pre class="logbox">{{ issuedToken.env_snippet }}</pre>
      </div>
    </section>

    <!-- Job Detail Modal (works from both Jobs and Workers tabs) -->
    <div v-if="selectedJob" class="modal-backdrop" @click.self="closeJobModal">
      <div class="modal-dialog" role="dialog" aria-modal="true">
        <div class="modal-header">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 style="margin: 0; font-size: 16px; color: var(--text)">
                作业详情：<span class="mono">{{ selectedJob.job_id }}</span>
              </h3>
              <span class="badge" :class="badgeClass(selectedJob.status)">{{ selectedJob.status }}</span>
              <span class="badge b-info">{{ selectedJob.kind }}</span>
              <span class="badge b-muted">{{ selectedJob.tier }}</span>
              <a v-if="selectedJob.archive_pr_url" :href="selectedJob.archive_pr_url" target="_blank" class="badge b-ok">查看归档 PR</a>
            </div>
            <div class="sub mono" style="margin-top: 6px">
              {{ selectedJob.task_id }} · {{ selectedJob.module }} · @{{ selectedJob.submitter }}
              <span v-if="selectedJob.worker_id"> · worker={{ selectedJob.worker_id }}</span>
              <span v-if="selectedJob.model"> · model={{ selectedJob.model }}</span>
              <span v-if="selectedJob.harness"> · harness={{ selectedJob.harness }}</span>
            </div>
            <div class="sub" style="margin-top: 4px">
              创建 {{ fmtTime(selectedJob.created_at) }}
              <span v-if="selectedJob.started_at"> · 开始 {{ fmtTime(selectedJob.started_at) }}</span>
              <span v-if="selectedJob.finished_at"> · 完成 {{ fmtTime(selectedJob.finished_at) }}</span>
            </div>
          </div>
          <div style="display: flex; gap: 8px; align-items: center">
            <button
              v-if="['queued', 'running'].includes(selectedJob.status)"
              class="btn danger"
              @click="cancelJob(selectedJob.job_id)"
            >
              取消作业
            </button>
            <button class="btn secondary" @click="fetchLogChunk">刷新日志</button>
            <button class="btn secondary" @click="closeJobModal">关闭 (Esc)</button>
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

          <div class="row-between" style="margin-bottom: 6px">
            <span class="sub">实时控制台日志 ({{ selectedJob.job_id }}.log · {{ logOffset }} bytes)</span>
            <span class="badge" :class="logFinished ? 'b-muted' : 'b-info'">{{ logFinished ? "已结束" : "实时拉取中" }}</span>
          </div>
          <pre class="logbox">{{ logContent || "(等待日志输出...)" }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>
