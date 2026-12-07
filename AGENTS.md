# Goldbach Elastic CI v2 — Agent 与开发者指南 (`AGENTS.md`)

本文件面向在 `elastic-ci` 仓库（`exp` 分支及后续 CI v2 分支）进行开发、维护、部署或跨仓联调的 AI Agent 与人类开发者。

---

## 1. 系统定位与架构红线

1. **彻底独立于旧版 CI**：CI v2 不向后兼容旧版 Jenkins / Docker / SSH forced-command / `kproof` / `overlay_proofs` / WebSocket 协议。切勿重新引入 Jenkins、Docker、SSH 远端执行或 `lake build`（用户证明编译必须走纯 `lean` 动态 DAG 并发 + `leck match` 内核重放）。
2. **单向出站与最小权限原则**：
   - Worker 永远不监听公网端口、不接触 Git/GitHub、不持有 OSS AK/SK，仅凭无状态 HS256 JWT（`v1` 仅接受 `trust="trusted"`）出站调用 Master。
   - Master 仅在 `accepted` 或冷依赖官方模块补编时向 Worker 签发短期 `PUT` 预签名直传 URL，拒绝缓存未通过核验的用户提交产物。
3. **密钥安全红线**：
   - 任何 Token / JWT Secret / OSS AK/SK / GitHub PAT 绝不可写入 TOML、源码、测试日志、CLI 参数或文档。
   - 所有密钥统一经环境变量（生产使用 `chmod 600` 的 `.env` + systemd `EnvironmentFile=`）注入，且环境变量优先级严格高于 TOML。
4. **档位隔离与不自动升级**：
   - `standard` 作业失败或 OOM 绝不自动升级到 `grh`；档位边界完全由 `master.toml` 中 `[tiers.*]` 配置驱动。
   - 外部依赖在 `standard` 补编发生 OOM / 超时时，必须判 `verdict="error"`（`dep_compile_oom` / `dep_compile_timeout`），**绝不能错误判用户证明 `rejected`**。
5. **预编译静态前端**：
   - 修改 `ui/src/**` 后，**必须**执行 `cd ui && npm run build`（内含 `vue-tsc --noEmit`）并将产出的 `src/goldbach_ci/master/static/` 一并纳入提交，确保生产服务器零 Node.js 依赖。

---

## 2. 仓库目录与模块职责

```text
elastic-ci/
├── pyproject.toml                  # Python 3.14+ 项目元数据、依赖与 Ruff/Pytest 配置
├── uv.lock                         # 锁定的可复现依赖树
├── src/goldbach_ci/
│   ├── cli.py                      # 统一 CLI：`goldbach-ci master|worker ...`
│   ├── shared/
│   │   ├── protocol.py             # 全系统 Pydantic v2 契约（Web/Worker/Admin/Phase/Timeout）
│   │   ├── config.py               # TOML + ENV 配置加载器（MasterConfig / WorkerConfig）
│   │   ├── policy.py               # Policy v4 静态预检（tar.gz、128KiB、DAG、主干依赖闭包<=32）
│   │   └── hashing.py              # SHA-256、MD5-B64、DAG 传递 cache_key、Webhook/LocalStorage HMAC
│   ├── master/
│   │   ├── app.py                  # FastAPI 路由：Web(/ci/v2/*)、Worker(/api/worker/v1/*)、LocalStorage、Admin、SPA
│   │   ├── db.py                   # SQLite WAL（5+1 表）、自动列迁移、租约原子认领与防脑裂校验
│   │   ├── scheduler.py            # 后台协程：长轮询唤醒、租约回收、Outbox 指数退避回调、Git 同步、Merge Train
│   │   ├── git_repo.py             # bare proof-repo.git 扫描、冷依赖源码读取、PR 批量合入与 Co-authored-by
│   │   ├── jwt_auth.py             # 无状态 HS256 JWT 签发与校验（含 trust 闸门）
│   │   ├── storage.py              # StorageBackend 抽象（LocalStorage / OssStorage）
│   │   ├── preflight.py            # Master 启动 Fail-Fast 预检
│   │   └── static/                 # Vue 3 预编译静态产物（由 ui/ 构建生成，随仓提交）
│   └── worker/
│       ├── agent.py                # 出站主循环：心跳、长轮询领单、五段超时控制、阶段上报、增量日志、缓存回传
│       ├── compiler.py             # 纯 `lean` 动态入度 DAG 并发编译器
│       ├── leck_runner.py          # per-job `leck match` 与 `check_statement` 执行器
│       ├── sandbox.py              # Linux `systemd-run --scope` cgroup v2 硬墙 / `subprocess` 本地模式
│       ├── cache.py                # 宿主机多 Worker 共享内容寻址 LRU 本地缓存
│       ├── sysinfo.py              # 宿主机/容器级总遥测采集（CPU/RAM/Disk）
│       └── preflight.py            # Worker 启动预检（Lean/Leck 版本、磁盘、systemd-run、Master 连通）
├── ui/                             # Vue 3 + TypeScript + Vite 管理面板源码
├── deploy/                         # 生产/冒烟 TOML、ENV、Nginx、systemd 模板
├── scripts/                        # bootstrap.sh / update.sh（必须保持 LF 换行）
├── docs/                           # web-api-spec.md / architecture.md / deployment.md
└── tests/                          # 单元测试与端到端异步集成测试
```

---

## 3. 核心契约与状态模型速查

### 3.1 作业主状态（`status`）与细分阶段（`phase`）

- **主状态 `JobStatus`**：`queued` → `running` → 终态（`accepted` / `rejected` / `error` / `cancelled`）。
- **细分阶段 `JobPhase`**：
  `queued` → `fetching_bundle` → `fetching_cache` → (`compiling_deps`) → `compiling` → **`compiled`** → `replaying` → `completed`（或 `checking_statement` / `building_base` / `cancelled`）。
- **上报与回调原则**：
  - Worker 在每个主要阶段跃迁时立即 `POST /api/worker/v1/jobs/{job_id}/phase`（同步更新 `jobs.phase` 与 `workers.active_stage` 并续期租约）；编译中单模块进度（如 `3/8 (M03)`）随 10s 心跳附带，不刷屏接口。
  - Master 仅在以下状态/里程碑写入 `web_outbox` 发送 Webhook（心跳绝不触发 Webhook）：
    1. `event_type = "running"`（Worker 认领开始执行）
    2. `event_type = "phase"`（仅在 `phase == "compiled"` 里程碑，代表 Lean 编译全部通过、即将进入 Leck 重放，同时记录 `compiled_at`）
    3. `event_type = "completed"`（终态裁决：`accepted` / `rejected` / `error`）
    4. `event_type = "cancelled"`（取消）
    5. `/archived`（Merge Train 归档完成或冲突）

### 3.2 五段独立超时预算（`ResourceLimits`）

| 配置项 | 覆盖阶段 | 超时错误码 | 裁决 `verdict` |
| --- | --- | --- | --- |
| `cache_fetch_timeout_s` | 下载 `.tar.gz`、`cache-get`、拉取 `.olean` 缓存与冷依赖源码 | `cache_fetch_timeout` | `error` |
| `dep_compile_timeout_s` | Cache Miss 时冷补编官方主干 `external_dag` | `dep_compile_timeout` | `error` |
| `compile_timeout_s` | 编译用户提交 `submission_dag` | `compile_timeout` | `rejected` |
| `replay_timeout_s` | `leck match` 独立内核重放 | `replay_timeout` | `rejected` |
| `job_timeout_s` | 整单总墙钟硬上限（`0` 表示前四段之和 `+ 60s`） | `job_timeout` | `error` |

> `JobMetrics` 将 `dep_compile_ms`（冷依赖补编耗时）与 `compile_ms`（提交模块编译耗时）严格分开统计。

---

## 4. 开发与变更必跑检查清单

每次修改代码后，必须在 `elastic-ci/` 目录下验证以下全部检查均退出码 `0`：

```bash
# 1. 如修改了 ui/ 源码，先重建静态产物
cd ui && npm run build && cd ..

# 2. Python 静态检查
uv run ruff check src tests

# 3. 运行全量测试
uv run pytest -v

# 4. 如修改了 scripts/*.sh，确认文件为 LF 换行（无 CRLF）
```

---

## 5. 跨仓联调同步清单

修改以下内容时，必须同步核对文档与上下游仓库：

- **改动 `/ci/v2/*` 或 Webhook 字段**：同步更新 [docs/web-api-spec.md](docs/web-api-spec.md) 并通知 `goldbach-web` 对接方。
- **改动 `Policy v4` 限制或 `.tar.gz` 目录规范**：同步核对 `goldbach-proofs-cli` 静态预检与 `goldbach-web` 提交入口。
- **改动 `leck` 调用参数或工具链版本（当前锁定 `leanprover/lean4:v4.36.0`）**：同步核对 `leck/` 与 `GBPF-DepRebuild/lean/lean-toolchain`。
- **改动 `master.toml` / `worker.toml` 字段**：同步更新 `deploy/*.example`、[docs/deployment.md](docs/deployment.md) 与 [README.md](README.md)。
