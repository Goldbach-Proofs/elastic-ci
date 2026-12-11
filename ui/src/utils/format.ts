import dayjs from "dayjs";
import relativeTime from "dayjs/plugin/relativeTime";
import "dayjs/locale/zh-cn";

dayjs.extend(relativeTime);
dayjs.locale("zh-cn");

export { dayjs };

export function fmtDurationSec(sec: number | null | undefined): string {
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

export function fmtBoostBadge(extraCompile?: number, extraReplay?: number): string {
  const c = extraCompile || 0;
  const r = extraReplay || 0;
  const parts: string[] = [];
  if (c > 0) parts.push(`+${fmtDurationSec(c)}编`);
  if (r > 0) parts.push(`+${fmtDurationSec(r)}放`);
  return parts.join(" / ");
}

export function badgeClass(status: string | null): string {
  if (!status) return "b-muted";
  if (["online", "accepted", "archived"].includes(status)) return "b-ok";
  if (["running", "queued", "draining", "pending"].includes(status)) return "b-warn";
  if (["rejected", "error", "offline", "conflict"].includes(status)) return "b-err";
  return "b-info";
}

export function fmtMs(ms: number | null | undefined): string {
  if (ms == null) return "-";
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60_000).toFixed(1)}m`;
}

export function fmtPoints(pts: number | null | undefined): string {
  if (pts == null || pts <= 0) return "";
  return `${pts.toLocaleString("en-US")} 分`;
}

export function pointsBadgeClass(pts: number | null | undefined): string {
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

export function taskWebUrl(taskId: string | null | undefined): string | null {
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

export function fmtPct(rate: number | null | undefined): string {
  if (rate == null) return "-";
  return `${(rate * 100).toFixed(1)}%`;
}

export function fmtMemMb(mb: number | null | undefined): string {
  if (mb == null || mb <= 0) return "0M";
  if (mb < 1024) return `${Math.round(mb)}M`;
  return `${(mb / 1024).toFixed(2)}G`;
}

export function fmtBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let v = bytes;
  let idx = 0;
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(v)} B` : `${v >= 100 ? v.toFixed(1) : v.toFixed(2)} ${units[idx]}`;
}

export function fmtQuotaG(mb: number | null | undefined): string {
  if (!mb || mb <= 0) return "-";
  const g = mb / 1024;
  return Number.isInteger(g) ? `${g}G` : `${g.toFixed(1)}G`;
}

export function fmtHourShort(iso: string): string {
  return dayjs(iso).format("HH:mm");
}

export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return dayjs(iso).format("YYYY/MM/DD HH:mm:ss");
}

export function fmtRelative(iso: string | null | undefined, _nowMs?: number): string {
  if (!iso) return "-";
  void _nowMs;
  return dayjs(iso).fromNow();
}

export function fmtElapsed(
  startedAt: string | null | undefined,
  finishedAt?: string | null,
  nowMs: number = Date.now(),
): string {
  if (!startedAt) return "";
  const start = Date.parse(startedAt);
  if (Number.isNaN(start)) return "";
  const end = finishedAt ? Date.parse(finishedAt) : nowMs;
  const sec = Math.max(0, Math.floor((end - start) / 1000));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

export function formatZramPhys(h: {
  zram_used_mb: number;
  zram_phys_mb?: number;
  zram_compr_ratio: number | null;
}): string {
  if (h.zram_phys_mb && h.zram_phys_mb > 0) {
    return `实占 ${(h.zram_phys_mb / 1024).toFixed(1)} GiB`;
  }
  if (h.zram_used_mb > 0 && h.zram_compr_ratio && h.zram_compr_ratio > 0) {
    return `实占 ~${(h.zram_used_mb / h.zram_compr_ratio / 1024).toFixed(1)} GiB`;
  }
  return "";
}

export function localDateTimeToUtcIso(val: string): string | null {
  if (!val || !val.trim()) return null;
  const d = new Date(val);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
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

export function errorMeta(code: string): { label: string; infra: boolean } {
  return (
    ERROR_LABELS[code] || {
      label: code,
      infra: code.includes("timeout") || code.includes("oom") || code.includes("worker"),
    }
  );
}

export interface ParsedLogLine {
  no: number;
  text: string;
  cls: string;
  isHighlight: boolean;
}

export function parseLogLines(content: string, search: string, errorsOnly: boolean): ParsedLogLine[] {
  if (!content) return [];
  const raw = content.split("\n");
  const out: ParsedLogLine[] = [];
  const q = search.trim().toLowerCase();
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
    } else if (
      line.includes("[PASS]") ||
      line.includes("[OK]") ||
      line.includes("ACCEPTED") ||
      line.startsWith("[BOOST]")
    ) {
      cls = "log-ok";
    } else if (line.startsWith("===")) {
      cls = "log-meta";
    }
    if (errorsOnly && !isErrOrWarn) continue;
    if (q && !low.includes(q)) continue;
    out.push({ no: i + 1, text: line, cls, isHighlight: isErrOrWarn });
  }
  return out;
}
