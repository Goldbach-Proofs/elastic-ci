# Goldbach Elastic CI v4 (`4.0.0-beta.1`) — 系统架构设计

本文档描述 `elastic-ci`（CI v4）的内部架构、通信协议、四段独立超时模型 + 总硬限、自适应 OOM 降级并发（`8j4t → 4j4t → 2j4t → 2j2t → 1j2t → 1j1t`）、本地与 OSS 同名并排 `.olean` + `.leck.tar.gz` 缓存、资源隔离与数据持久化设计。

---

## 1. 架构总览

```mermaid
flowchart LR
    Web["goldbach-web\n(研究台控制面)"]
    Admin["运维浏览器\n(/ & /admin Vue 3 SPA)"]
    GH["GitHub 主证明仓\n(GBPF-DepRebuild)"]
    Obj["对象存储\n(Alibaba OSS 或 Master LocalStorage)"]

    subgraph MasterHost["CI Master (单进程 FastAPI + SQLite WAL)"]
        API["REST API & Vue SPA"]
        Guard["Policy v4 毫秒级预检"]
        Sched["调度器 / 租约回收 / Outbox / Merge Train"]
        DB["SQLite WAL (5+1 表)"]
        Git["bare proof-repo.git"]
    end

    subgraph Workers["Zero-Git Worker 集群 (纯出站 HTTPS)"]
        WStd["standard Workers\n(e.g. 4C16G)"]
        WHvy["grh Workers\n(e.g. 12C48G)"]
        LCache["宿主机共享 LRU .olean 缓存\n+ 只读 Base Snapshot"]
    end

    Web -->|"POST /ci/v2/jobs (multipart)\nGET status/log · POST cancel"| API
    Sched -->|"HMAC-SHA256 Outbox\n/events & /archived"| Web
    Admin -->|"HTTP/HTTPS"| API
    Sched <-->|"轮询 main / 提 PR 合入"| GH
    API <-->|"预签名 URL / 元数据"| Obj

    WStd -->|"Bearer JWT (7 REST 端点)"| API
    WHvy -->|"Bearer JWT (7 REST 端点)"| API
    WStd -.->|"短期预签名直传 GET/PUT"| Obj
    WHvy -.->|"短期预签名直传 GET/PUT"| Obj
    WStd --- LCache
    WHvy --- LCache
```

### 核心设计原则

1. **控制面与执行面彻底解耦**：Web 只感知作业提交、阶段、裁决与归档；Worker 仅面向 Master 通信，无 Git/GitHub 凭据、无 OSS 密钥、无公网入站端口。
2. **无状态 Worker 鉴权**：HS256 JWT 内嵌 `sub`（`worker_id`）、`tier`、`trust`、`jti`、`exp`。`v1` 严格拒收 `trust="untrusted"`，Master 校验零查库。
3. **单一真相源（Zero Overlay）**：所有允许被外部引用的社区模块必须已合入主仓 `main`；Master 定时扫描 `proof-repo.git` 内存构建社区模块图与 SHA-256 快照。

---

## 2. Worker ↔ Master 7 个 REST 端点

全部要求 `Authorization: Bearer <Worker JWT>`，除 `/heartbeat` 与 `/jobs/lease` 外均校验 `(worker_id, lease_token)` 防脑裂（失效或已被回收的租约返回 `403`）：

| 端点 | 方法 | 频率 / 时机 | 作用 |
| --- | --- | --- | --- |
| `/api/worker/v1/heartbeat` | `POST` | 每 10–15s | 上报宿主机/容器级总遥测（CPU/RAM/Disk）与当前模块进度，续期 60s 租约，拉取 `cancel_jobs`、`drain`、`target_base_snapshot` |
| `/api/worker/v1/jobs/lease?wait=20` | `POST` | 空闲时循环 | 20s 长轮询（Master `asyncio.Event` 即时唤醒）；有单返回 `200` + DAG/源码哈希/预签名包 URL/资源限额，无单返回 `204` |
| `/api/worker/v1/jobs/{id}/cache-get` | `POST` | 执行前一次 | 批量查询外部依赖 `cache_key`；命中返回短期 `GET` 预签名 URL，未命中返回 Master 签名托管的冷依赖 `.lean` 源码 URL |
| `/api/worker/v1/jobs/{id}/phase` | `POST` | 阶段跃迁时 | 立即上报阶段变更（`fetching_bundle` → `fetching_cache` → `compiling_deps` → `compiling` → **`compiled`** → `replaying`），顺带续期租约；`compiled` 触发 Web 里程碑 Webhook |
| `/api/worker/v1/jobs/{id}/logs` | `POST` | 每 3s + 结束 EOF | 幂等偏移增量追加作业 stdout/stderr 至 `<job_id>.log`（单单上限 `4 MiB`） |
| `/api/worker/v1/jobs/{id}/result` | `POST` | 核验结束 | 上报最终 `verdict`、`manifest`、`metrics` 与候选新产物列表；Master 仅对 `accepted` 产物或官方冷依赖补编产物签发短期 `PUT` 授权 |
| `/api/worker/v1/jobs/{id}/cache-uploaded` | `POST` | 回传完成后 | 通知 Master `HEAD` 校验已上传对象并注册进 `cache_objects` 表 |

---

## 3. 执行管线与五段独立超时预算

Worker 收到 `verify_proof` / `refute` 租约后，按严格隔离的五段预算执行：

```text
[1] fetching_bundle + fetching_cache   <= cache_fetch_timeout_s   -> 超时判 error (cache_fetch_timeout)
[2] compiling_deps (仅 cache miss)      <= dep_compile_timeout_s   -> 超时判 error (dep_compile_timeout)
[3] compiling (用户提交 submission_dag) <= compile_timeout_s       -> 超时判 rejected (compile_timeout)
    └─ 编译全部通过 -> 立刻 POST /phase (phase="compiled") -> Master 推送 Web 里程碑 Webhook
[4] replaying (leck match 独立内核重放) <= replay_timeout_s        -> 超时判 rejected (replay_timeout)
[5] 整单总墙钟硬上限                    <= effective_job_timeout_s -> 超时判 error (job_timeout)
```

### 为什么冷依赖补编必须与提交编译分开计时？

1. **公平性**：第一个触发主干冷模块补编的提交不应承担官方依赖编译时间，否则会误杀合规证明。
2. **归责准确**：下载超时（`cache_fetch_timeout`）与冷依赖补编失败/OOM/超时（`dep_compile_*`）统一记为 `verdict="error"`；只有用户自身提交导致的编译失败/超时/OOM 或 Leck 核验失败才判 `verdict="rejected"`。
3. **局部自愈**：即使冷依赖补编中途超时/失败，或后续用户提交本身被 `rejected`，冷依赖阶段已成功编出的官方模块 `.olean` 仍会写入宿主机共享缓存并获准上传远端缓存，加速后续作业。

### 推荐档位配额对比

| 参数 | 生产 `standard` | 生产 `grh` | 小机冒烟 `standard` | 小机冒烟 `grh` |
| --- | --- | --- | --- | --- |
| `cpus` | `4` | `12` | `1` | `2` |
| `memory_mb` | `16384` (16 GiB) | `49152` (48 GiB) | `4096` (4 GiB) | `8192` (8 GiB) |
| `cache_fetch_timeout_s` | `120s` | `300s` | `60s` | `120s` |
| `dep_compile_timeout_s` | `900s` | `1800s` | `300s` | `600s` |
| `compile_timeout_s` | `900s` | `3600s` | `300s` | `600s` |
| `replay_timeout_s` | `600s` | `4500s` | `300s` | `600s` |
| `job_timeout_s` | `2700s` | `10800s` | `1020s` | `2040s` |

---

## 4. 编译引擎、缓存键与资源硬隔离

### 4.1 内容寻址缓存键（`cache_key`）

每个模块按拓扑序计算传递确定性哈希：

```text
cache_key = sha256(
    "v2|" + base_snapshot_id + "|" + lean_version + "|" + module + "|"
    + source_sha256 + "|" + ",".join(sorted(direct_import_cache_keys))
)
```

- **同机共享**：同宿主机上多个 `goldbach-ci-worker@<id>` 共享同一个 `cache_dir`（原子写 + 硬链接/复制 + LRU 清理），冷编一次全机受益。
- **跨机同步**：开启 `cache.remote_sync = true` 时，Master 统一索引 `cache_objects` 并签发 OSS 或 LocalStorage 预签名直传 URL。

### 4.2 纯 `lean` DAG 并发编译 + `leck match` 重放

- **编译阶段（`DagCompiler`）**：不启动 `lake`，直接根据 Master 预检产出的 `submission_dag` / `external_dag` 动态维护入度表，并发度 `min(max_parallel_modules, floor(limits.cpus))`，调用 `lean --threads=1 -DautoImplicit=false -DrelaxedAutoImplicit=false -o <out.olean> <src.lean>`。
- **核验阶段（`LeckRunner`）**：调用 `leck match +<module> --no-build --theorem <module> --expect <stmt> --artifact-dir <store> --json`（存在 `ResearchSupport.Defs` 时自动追加 `--context +ResearchSupport.Defs`），共享只读 Mathlib/Base 快照，峰值内存远低于传统 CheckLemma。

### 4.3 Linux `systemd-run --scope` 沙箱隔离

生产环境（`sandbox = "systemd"`）每次调用 `lean` 或 `leck` 均在瞬态 cgroup v2 scope 中执行：
- 非特权用户 `goldbach-sandbox`（无网络权限 `PrivateNetwork=yes`、只读挂载底座快照）。
- 硬限制：`CPUQuota`、`MemoryMax`、`MemorySwapMax=0`（禁 Swap 防抖动）、`TasksMax=256`、`LimitFSIZE`。
- 触发 cgroup OOM（exit code `137` / `MemoryEvents`）时精确识别并标记 `oom_killed`。

---

## 5. SQLite WAL 持久化（5 + 1 表）

Master 使用单文件 SQLite（`WAL` + `synchronous=NORMAL` + `busy_timeout=5000`），启动时自动执行幂等列迁移：

1. `jobs`：作业元数据、DAG、状态、细分 `phase` / `phase_detail` / `compiled_at`、租约与归档状态。
2. `job_metrics`：每次终态 attempt 的分阶段耗时（`queue_wait_ms`、`guard_ms`、`cache_fetch_ms`、`dep_compile_ms`、`compile_ms`、`leck_replay_ms`、`total_ms`）、峰值内存与缓存命中统计。
3. `workers`：节点配置、在线/排空/离线状态、宿主机总遥测与当前运行阶段。
4. `cache_objects`：远端对象存储 `.olean` / `leck` 缓存索引与命中计数。
5. `web_outbox`：待投递与已投递的 Web 回调事件队列（指数退避重试）。
6. `kv_state`：轻量键值状态（`current_main_sha`、`target_base_snapshot_id` 等）。
