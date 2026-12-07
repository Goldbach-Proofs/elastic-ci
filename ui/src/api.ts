export interface TierSummary {
  tier: string;
  workers_online: number;
  workers_busy: number;
  jobs_queued: number;
  jobs_running: number;
}

export interface PublicStatus {
  service_version: string;
  current_main_sha: string | null;
  target_base_snapshot_id: string | null;
  tiers: TierSummary[];
  jobs_24h_total: number;
  jobs_24h_accepted: number;
  jobs_24h_rejected: number;
  jobs_24h_error: number;
  median_total_ms_24h: number | null;
  updated_at: string;
}

export interface AdminOverview extends PublicStatus {
  p95_total_ms_24h: number | null;
  outbox_pending: number;
  archive_pending: number;
}

export interface WorkerView {
  worker_id: string;
  trust: "trusted" | "untrusted";
  tier: string;
  jti: string;
  status: "online" | "offline" | "draining";
  drain_requested: boolean;
  lean_version: string;
  leck_version: string;
  base_snapshot_id: string | null;
  cpu_cores: number;
  cpu_pct: number;
  mem_used_mb: number;
  mem_total_mb: number;
  disk_free_gb: number;
  active_job_id: string | null;
  active_stage: string;
  active_progress: string;
  jobs_completed: number;
  jobs_failed: number;
  last_heartbeat_at: string;
}

export interface JobSummary {
  job_id: string;
  task_id: string;
  kind: string;
  tier: string;
  module: string;
  submitter: string;
  status: string;
  phase: string;
  phase_detail: string;
  phase_updated_at: string | null;
  compiled_at: string | null;
  verdict: string | null;
  error_code: string | null;
  worker_id: string | null;
  attempt: number;
  file_count: number;
  archive_status: string;
  archive_pr_url: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface JobMetrics {
  queue_wait_ms: number;
  guard_ms: number;
  cache_fetch_ms: number;
  dep_compile_ms: number;
  compile_ms: number;
  leck_replay_ms: number;
  total_ms: number;
  file_count: number;
  olean_total_mb: number;
  peak_mem_mb: number;
  cache_hits: number;
  cache_misses: number;
  dep_rebuilt_count: number;
}

export interface JobDetail extends JobSummary {
  entry_file: string | null;
  frozen_statement: string;
  model: string;
  harness: string;
  harness_version: string;
  diagnostic: string;
  log_bytes: number;
  metrics: JobMetrics | null;
  archive_commit_sha: string | null;
  archive_error: string | null;
  submission_dag: Record<string, string[]>;
  external_dag: Record<string, string[]>;
}

export interface JobListResp {
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  limit: number;
  offset: number;
  items: JobSummary[];
}

export interface IssueTokenResp {
  worker_id: string;
  tier: string;
  trust: string;
  jti: string;
  expires_at: string;
  jwt: string;
  env_snippet: string;
}

export async function apiFetch<T>(path: string, token?: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (init?.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(path, { ...init, headers });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text.slice(0, 240)}`);
  }
  return (await resp.json()) as T;
}
